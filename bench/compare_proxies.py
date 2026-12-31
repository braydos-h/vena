#!/usr/bin/env python3
"""Head-to-head comparison of this Blood SOCKS5 proxy against microsocks.

Both proxies are driven by the same native Blood loadgen, the same local echo
target, and the same client scripts. Upload uses fixed-length sink acknowledgements
(so proxies that do not forward TCP half-close can still be compared fairly) and
download uses a fixed-length source.

Prepare microsocks separately, for example:

    git clone --depth 1 https://github.com/rofl0r/microsocks /tmp/microsocks
    (cd /tmp/microsocks && cc -O2 -pthread -std=c99 sockssrv.c server.c sblist.c sblist_delete.c -lpthread -o microsocks && strip microsocks)
    python3 bench/compare_proxies.py --build --microsocks /tmp/microsocks/microsocks
"""
import argparse
import json
import os
import re
import socket
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_bench as rb


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class BloodProxy:
    def __init__(self, *args, **kwargs):
        self.px = rb.Proxy(*args, **kwargs)

    def __enter__(self):
        self.px.__enter__()
        self.proc = self.px.proc
        self.port = self.px.port
        return self

    def __exit__(self, *args):
        self.px.__exit__(*args)


class MicrosocksProxy:
    def __init__(self, *args, **kwargs):
        self.args = args

    def __enter__(self):
        self.port = free_port()
        self.proc = subprocess.Popen(
            [MICROSOCKS, "-q", "-i", "127.0.0.1", "-p", str(self.port)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"microsocks exited rc={self.proc.returncode}")
            try:
                s = socket.create_connection(("127.0.0.1", self.port), timeout=0.2)
                s.close()
                return self
            except OSError:
                time.sleep(0.02)
        self.proc.kill()
        raise RuntimeError("microsocks did not start listening")

    def __exit__(self, *args):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)
        if self.proc.stderr:
            self.proc.stderr.close()


def transfer(cls, mode, total):
    with cls() as px:
        if mode == "upload-fixed":
            target, tport = rb.start_loadgen(["sink", "127.0.0.1", "0", str(total)])
        else:
            target, tport = rb.start_loadgen(["source", "127.0.0.1", "0", str(total)])
        try:
            cpu0 = rb.read_cpu_seconds(px.proc.pid)
            r = subprocess.run(
                [rb.LOADGEN, "client", "127.0.0.1", str(px.port), "127.0.0.1", str(tport), mode, str(total)],
                capture_output=True, text=True, timeout=120,
            )
            cpu1 = rb.read_cpu_seconds(px.proc.pid)
            if r.returncode != 0:
                raise RuntimeError(f"{mode} failed: {r.stdout} {r.stderr}")
            ns = int(re.search(r"ns=(\d+)", r.stdout).group(1))
            proxy_cpu = max(0.0, cpu1 - cpu0)
            return {
                "mode": mode,
                "bytes": total,
                "elapsed_ms": round(ns / 1e6, 3),
                "gbps": round(total * 8 / ns, 3),
                "proxy_cpu_ms": round(proxy_cpu * 1000.0, 1),
                "proxy_cpu_pct_one_core": round(proxy_cpu / (ns / 1e9) * 100.0, 2),
                "rss_peak_kb": rb.read_hwm_kb(px.proc.pid),
            }
        finally:
            rb.stop_proc(target)


def measure_proxy(name, cls, binary_path, echo_port, args):
    total = args.size_mb * 1024 * 1024
    result = {"name": name, "binary_size_bytes": os.path.getsize(binary_path)}

    with cls() as px:
        time.sleep(0.1)
        result["idle"] = {"rss_kb": rb.read_rss_kb(px.proc.pid), "fds": rb.fd_count(px.proc.pid)}

    throughput = {}
    for mode in ("upload-fixed", "download"):
        runs = []
        for _ in range(args.runs):
            run = transfer(cls, mode, total)
            runs.append(run)
            print(f"  {name} {mode}: {run['gbps']:.2f} Gbps ({run['elapsed_ms']} ms)", flush=True)
        throughput[mode] = {
            "runs": runs,
            "mean_gbps": round(statistics.mean(r["gbps"] for r in runs), 3),
            "min_gbps": min(r["gbps"] for r in runs),
            "max_gbps": max(r["gbps"] for r in runs),
            "proxy_cpu_pct_one_core": round(
                sum(r["proxy_cpu_ms"] for r in runs) / sum(r["elapsed_ms"] for r in runs) * 100.0, 2
            ),
        }
    result["throughput"] = throughput

    with cls() as px:
        result["latency"] = rb.measure_latency((binary_path, px.port), echo_port, args.latency_iters)
    if cls is MicrosocksProxy:
        original_proxy = rb.Proxy
        rb.Proxy = MicrosocksProxy
        try:
            result["capacity"] = rb.measure_capacity(binary_path, echo_port, args.conns)
        finally:
            rb.Proxy = original_proxy
    else:
        result["capacity"] = rb.measure_capacity(binary_path, echo_port, args.conns)
    return result


def main():
    global MICROSOCKS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--build", action="store_true", help="rebuild socks5 and loadgen first")
    ap.add_argument("--microsocks", default="", help="path to a built microsocks binary")
    ap.add_argument("--size-mb", type=int, default=256)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--latency-iters", type=int, default=200)
    ap.add_argument("--conns", type=int, default=1000)
    ap.add_argument("--json", default=os.path.join(ROOT, "bench", "comparison.json"))
    args = ap.parse_args()

    if args.build:
        rb.build_all()
    if not args.microsocks or not os.path.exists(args.microsocks):
        raise SystemExit("--microsocks PATH must point to a built microsocks binary")
    MICROSOCKS = os.path.abspath(args.microsocks)

    results = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "transfer_bytes": args.size_mb * 1024 * 1024,
        "runs": args.runs,
        "proxies": {},
    }
    echo = rb.EchoServer()
    try:
        results["proxies"]["blood_socks5"] = measure_proxy(
            "blood_socks5", BloodProxy, rb.BINARY, echo.port, args
        )
        results["proxies"]["microsocks"] = measure_proxy(
            "microsocks", MicrosocksProxy, MICROSOCKS, echo.port, args
        )
    finally:
        echo.close()

    with open(args.json, "w") as f:
        json.dump(results, f, indent=2)
        f.write("\n")
    print("wrote", args.json)


if __name__ == "__main__":
    main()
