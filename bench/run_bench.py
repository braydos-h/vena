#!/usr/bin/env python3
"""Reproducible benchmark suite for the Blood SOCKS5 proxy.

Measures:
  * single-stream upload/download throughput (Gbps) and proxy CPU time
  * SOCKS5 connection-setup latency and tunnel echo RTT (us)
  * concurrent established tunnel capacity, file descriptors and memory per connection
  * idle/peak RSS and binary size
  * short-connection soak/cleanup stability

Uses only the Python standard library plus the compiled Blood `socks5` and
`bench/loadgen/loadgen` binaries. Run with `--build` to rebuild both first.
"""
import argparse
import errno
import json
import os
import platform
import re
import resource
import selectors
import socket
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BINARY = os.path.join(ROOT, "socks5")
LOADGEN_DIR = os.path.join(ROOT, "bench", "loadgen")
LOADGEN = os.path.join(LOADGEN_DIR, "loadgen")


def read_rss_kb(pid):
    try:
        with open(f"/proc/{pid}/status", "r") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
        return 0
    except OSError:
        return 0


def read_hwm_kb(pid):
    try:
        with open(f"/proc/{pid}/status", "r") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
        return 0
    except OSError:
        return 0


def read_cpu_seconds(pid):
    with open(f"/proc/{pid}/stat", "r") as f:
        parts = f.read().split()
    ticks = int(parts[13]) + int(parts[14])
    return ticks / os.sysconf("SC_CLK_TCK")


def fd_count(pid):
    return len(os.listdir(f"/proc/{pid}/fd"))


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError(f"short read {len(buf)}/{n}")
        buf += chunk
    return bytes(buf)


class Proxy:
    def __init__(self, *args, listen="127.0.0.1"):
        self.args = list(args)
        self.listen = listen
        self.proc = None
        self.port = None

    def __enter__(self):
        cmd = [BINARY, "--listen", self.listen, "--port", "0"] + self.args
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, bufsize=1
        )
        line = self.proc.stderr.readline()
        if not line:
            rc = self.proc.wait(timeout=3)
            raise RuntimeError(f"proxy exited early rc={rc}")
        m = re.search(r"listening on .*:(\d+)\s*$", line.strip())
        if not m:
            self.proc.kill()
            raise RuntimeError(f"bad ready line: {line!r}")
        self.port = int(m.group(1))
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)
        if self.proc and self.proc.stderr:
            self.proc.stderr.close()


class EchoServer:
    """Selector-driven echo target, supports many concurrent tunnels cheaply."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4096)
        self.sock.setblocking(False)
        self.port = self.sock.getsockname()[1]
        self.sel = selectors.DefaultSelector()
        self.sel.register(self.sock, selectors.EVENT_READ, data=None)
        self.conns = {}  # sock -> [inbuf, outbuf]
        self.stop = False
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _set_events(self, conn, events):
        try:
            self.sel.modify(conn, events, data=conn)
        except KeyError:
            self.sel.register(conn, events, data=conn)

    def _close(self, conn):
        self.conns.pop(conn, None)
        try:
            self.sel.unregister(conn)
        except Exception:
            pass
        try:
            conn.close()
        except OSError:
            pass

    def _loop(self):
        while not self.stop:
            try:
                events = self.sel.select(timeout=0.05)
            except OSError:
                break
            for key, mask in events:
                if key.data is None:
                    while True:
                        try:
                            conn, _ = self.sock.accept()
                        except BlockingIOError:
                            break
                        except OSError:
                            break
                        conn.setblocking(False)
                        self.conns[conn] = [bytearray(), bytearray()]
                        self._set_events(conn, selectors.EVENT_READ)
                else:
                    conn = key.data
                    if conn not in self.conns:
                        continue
                    inbuf, outbuf = self.conns[conn]
                    if mask & selectors.EVENT_READ:
                        try:
                            data = conn.recv(65536)
                        except BlockingIOError:
                            data = None
                        except OSError:
                            self._close(conn)
                            continue
                        if data == b"":
                            self._close(conn)
                            continue
                        if data:
                            inbuf += data
                    while inbuf:
                        try:
                            sent = conn.send(inbuf)
                        except BlockingIOError:
                            break
                        except OSError:
                            self._close(conn)
                            break
                        del inbuf[:sent]
                    if conn in self.conns:
                        events_wanted = selectors.EVENT_READ | (selectors.EVENT_WRITE if inbuf else 0)
                        self._set_events(conn, events_wanted)

    def close(self):
        self.stop = True
        self.thread.join(timeout=2)
        for conn in list(self.conns):
            self._close(conn)
        try:
            self.sel.unregister(self.sock)
        except Exception:
            pass
        try:
            self.sel.close()
        except Exception:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def start_loadgen(args, expect_ready=True):
    p = subprocess.Popen([LOADGEN] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if expect_ready:
        line = p.stderr.readline()
        m = re.search(r"ready (\d+)", line)
        if not m:
            err = p.stderr.read()
            p.kill()
            raise RuntimeError(f"loadgen failed to start: {line!r} {err!r}")
        return p, int(m.group(1))
    return p, None


def stop_proc(p):
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=2)
    if p:
        for stream in (p.stdout, p.stderr):
            if stream:
                try:
                    stream.close()
                except Exception:
                    pass


def measure_transfer(proxy_bin, mode, total_bytes):
    with Proxy("--idle-timeout", "0") as px:
        if mode == "upload":
            target, tport = start_loadgen(["sink", "127.0.0.1", "0"])
        else:
            target, tport = start_loadgen(["source", "127.0.0.1", "0", str(total_bytes)])
        try:
            cpu0 = read_cpu_seconds(px.proc.pid)
            r = subprocess.run(
                [LOADGEN, "client", "127.0.0.1", str(px.port), "127.0.0.1", str(tport), mode, str(total_bytes)],
                capture_output=True, text=True, timeout=120,
            )
            cpu1 = read_cpu_seconds(px.proc.pid)
            if r.returncode != 0:
                raise RuntimeError(f"loadgen client failed for {mode}: {r.stdout} {r.stderr}")
            m = re.search(r"bytes=(\d+) ns=(\d+)", r.stdout)
            if not m:
                raise RuntimeError(f"unexpected loadgen output: {r.stdout!r}")
            sent = int(m.group(1))
            ns = int(m.group(2))
            if sent != total_bytes:
                raise RuntimeError(f"byte mismatch: {sent} != {total_bytes}")
            gbps = total_bytes * 8 / ns
            proxy_cpu = max(0.0, cpu1 - cpu0)
            cpu_pct_of_one_core = proxy_cpu / (ns / 1e9) * 100.0
            cpu_ms_per_gb = proxy_cpu * 1000.0 / (total_bytes / (1024 ** 3))
            rss_peak = read_hwm_kb(px.proc.pid)
            return {
                "mode": mode,
                "bytes": total_bytes,
                "elapsed_ms": round(ns / 1e6, 3),
                "gbps": round(gbps, 3),
                "proxy_cpu_ms": round(proxy_cpu * 1000.0, 1),
                "proxy_cpu_pct_one_core": round(cpu_pct_of_one_core, 2),
                "proxy_cpu_ms_per_gib": round(cpu_ms_per_gb, 2),
                "proxy_hwm_kb": rss_peak,
            }
        finally:
            stop_proc(target)


def measure_parallel_upload_real(proxy_bin, streams, bytes_per_stream):
    with Proxy("--idle-timeout", "0") as px:
        targets = []
        ports = []
        procs = []
        try:
            for _ in range(streams):
                p, port = start_loadgen(["sink", "127.0.0.1", "0"])
                targets.append(p)
                ports.append(port)
            cpu0 = read_cpu_seconds(px.proc.pid)
            wall0 = time.monotonic()
            for port in ports:
                p = subprocess.Popen(
                    [LOADGEN, "client", "127.0.0.1", str(px.port), "127.0.0.1", str(port), "upload", str(bytes_per_stream)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                procs.append(p)
            elapsed_ns = []
            for p in procs:
                out, err = p.communicate(timeout=120)
                if p.returncode != 0:
                    raise RuntimeError(f"parallel client failed: {out} {err}")
                elapsed_ns.append(int(re.search(r"ns=(\d+)", out).group(1)))
            cpu1 = read_cpu_seconds(px.proc.pid)
            wall = time.monotonic() - wall0
            total = streams * bytes_per_stream
            gbps = total * 8 / max(elapsed_ns)
            proxy_cpu = max(0.0, cpu1 - cpu0)
            return {
                "streams": streams,
                "bytes_per_stream": bytes_per_stream,
                "total_bytes": total,
                "wall_ms": round(wall * 1000.0, 3),
                "aggregate_gbps": round(gbps, 3),
                "proxy_cpu_pct_one_core": round(proxy_cpu / (max(elapsed_ns) / 1e9) * 100.0, 2),
            }
        finally:
            for p in procs:
                stop_proc(p)
            for p in targets:
                stop_proc(p)


def socks_request_ipv4(port):
    return b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1") + port.to_bytes(2, "big")


def measure_latency(proxy_bin, echo_port, iterations):
    # Warm up lazy runtime paths.
    for _ in range(10):
        s = socket.create_connection(("127.0.0.1", proxy_bin[1]), timeout=5)
        s.sendall(b"\x05\x01\x00")
        recv_exact(s, 2)
        s.sendall(socks_request_ipv4(echo_port))
        recv_exact(s, 10)
        s.close()
    samples = []
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        s = socket.create_connection(("127.0.0.1", proxy_bin[1]), timeout=5)
        s.sendall(b"\x05\x01\x00")
        m = recv_exact(s, 2)
        if m != b"\x05\x00":
            raise RuntimeError(f"bad method reply {m!r}")
        s.sendall(socks_request_ipv4(echo_port))
        rep = recv_exact(s, 10)
        t1 = time.perf_counter_ns()
        if rep[1] != 0:
            raise RuntimeError(f"connect failed {rep!r}")
        s.close()
        samples.append((t1 - t0) / 1000.0)
    # Direct TCP connect baseline to the same echo target.
    baseline = []
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        s = socket.create_connection(("127.0.0.1", echo_port), timeout=5)
        t1 = time.perf_counter_ns()
        s.close()
        baseline.append((t1 - t0) / 1000.0)
    # Echo round-trip on one established tunnel.
    s = socket.create_connection(("127.0.0.1", proxy_bin[1]), timeout=5)
    s.sendall(b"\x05\x01\x00")
    recv_exact(s, 2)
    s.sendall(socks_request_ipv4(echo_port))
    recv_exact(s, 10)
    rtts = []
    token = b"0123456789abcdef" * 4
    for _ in range(iterations * 2):
        t0 = time.perf_counter_ns()
        s.sendall(token)
        got = recv_exact(s, len(token))
        t1 = time.perf_counter_ns()
        if got != token:
            raise RuntimeError("echo mismatch")
        rtts.append((t1 - t0) / 1000.0)
    s.close()

    def stats(vals):
        sv = sorted(vals)
        def pct(p):
            idx = min(len(sv) - 1, int(round((len(sv) - 1) * p)))
            return sv[idx]
        return {
            "mean_us": round(statistics.mean(sv), 2),
            "median_us": round(statistics.median(sv), 2),
            "p95_us": round(pct(0.95), 2),
            "p99_us": round(pct(0.99), 2),
            "min_us": round(sv[0], 2),
        }

    conn = stats(samples)
    conn["direct_tcp_mean_us"] = round(statistics.mean(baseline), 2)
    conn["proxy_added_mean_us"] = round(statistics.mean(samples) - statistics.mean(baseline), 2)
    conn["iterations"] = iterations
    echo = stats(rtts)
    echo["payload_bytes"] = len(token)
    echo["iterations"] = len(rtts)
    return {"socks_connect": conn, "tunnel_echo_rtt": echo}


class CapConn:
    __slots__ = ("sock", "state", "inbuf", "outbuf", "token", "fd")

    def __init__(self, sock, token):
        self.sock = sock
        self.state = 0
        self.inbuf = bytearray()
        self.outbuf = bytearray()
        self.token = token
        self.fd = sock.fileno()


def measure_capacity(proxy_bin, echo_port, n_conns):
    with Proxy("--max-conns", str(max(2048, n_conns + 128)), "--idle-timeout", "0") as px:
        base_fds = fd_count(px.proc.pid)
        idle_rss = read_rss_kb(px.proc.pid)
        sel = selectors.DefaultSelector()
        conns = {}
        completed = []
        failures = []
        target = "127.0.0.1"
        t0 = time.monotonic()
        for i in range(n_conns):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setblocking(False)
            token = i.to_bytes(8, "big")
            c = CapConn(s, token)
            conns[s.fileno()] = c
            err = s.connect_ex((target, px.port))
            if err == 0:
                c.state = 1
                c.outbuf += b"\x05\x01\x00"
                sel.register(s, selectors.EVENT_WRITE, data=c)
            elif err in (errno.EINPROGRESS, errno.EALREADY, errno.EWOULDBLOCK):
                c.state = 0
                sel.register(s, selectors.EVENT_WRITE, data=c)
            else:
                failures.append(err)
                conns.pop(s.fileno(), None)
                s.close()
        deadline = time.monotonic() + 30.0
        while conns and time.monotonic() < deadline:
            events = sel.select(timeout=0.25)
            if not events and time.monotonic() > deadline:
                break
            for key, mask in events:
                c = key.data
                s = c.sock
                try:
                    if c.state == 0:
                        err = s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        if err != 0:
                            raise OSError(err, os.strerror(err))
                        c.state = 1
                        c.outbuf += b"\x05\x01\x00"
                        sel.modify(s, selectors.EVENT_WRITE, data=c)
                        continue
                    if mask & selectors.EVENT_WRITE:
                        if c.outbuf:
                            sent = s.send(c.outbuf)
                            del c.outbuf[:sent]
                        if not c.outbuf:
                            if c.state == 1:
                                c.state = 2
                                c.inbuf.clear()
                                sel.modify(s, selectors.EVENT_READ, data=c)
                            elif c.state == 3:
                                c.state = 4
                                c.inbuf.clear()
                                sel.modify(s, selectors.EVENT_READ, data=c)
                            elif c.state == 5:
                                c.state = 6
                                c.inbuf.clear()
                                sel.modify(s, selectors.EVENT_READ, data=c)
                    if mask & selectors.EVENT_READ:
                        chunk = s.recv(4096)
                        if not chunk:
                            raise EOFError("closed early")
                        c.inbuf += chunk
                        if c.state == 2 and len(c.inbuf) >= 2:
                            if bytes(c.inbuf[:2]) != b"\x05\x00":
                                raise RuntimeError("auth failed")
                            c.state = 3
                            c.outbuf += socks_request_ipv4(echo_port)
                            sel.modify(s, selectors.EVENT_WRITE, data=c)
                        elif c.state == 4 and len(c.inbuf) >= 10:
                            if c.inbuf[1] != 0:
                                raise RuntimeError(f"connect rep {c.inbuf[1]}")
                            c.state = 5
                            c.outbuf += c.token
                            sel.modify(s, selectors.EVENT_WRITE, data=c)
                        elif c.state == 6 and len(c.inbuf) >= 8:
                            if bytes(c.inbuf[:8]) != c.token:
                                raise RuntimeError("echo mismatch")
                            c.state = 7
                            sel.unregister(s)
                            s.setblocking(True)
                            completed.append(s)
                            conns.pop(s.fileno(), None)
                except Exception as e:
                    failures.append(repr(e))
                    try:
                        sel.unregister(s)
                    except Exception:
                        pass
                    conns.pop(c.fd, None)
                    try:
                        s.close()
                    except OSError:
                        pass
        elapsed = time.monotonic() - t0
        for c in list(conns.values()):
            try:
                sel.unregister(c.sock)
            except Exception:
                pass
            try:
                c.sock.close()
            except OSError:
                pass
        sel.close()
        peak_rss = read_rss_kb(px.proc.pid)
        peak_hwm = read_hwm_kb(px.proc.pid)
        peak_fds = fd_count(px.proc.pid)
        for s in completed:
            s.close()
        # Wait for the proxy to reap every closed tunnel.
        cleanup_deadline = time.monotonic() + 5.0
        while time.monotonic() < cleanup_deadline and fd_count(px.proc.pid) > base_fds + 1:
            time.sleep(0.05)
        after_fds = fd_count(px.proc.pid)
        after_rss = read_rss_kb(px.proc.pid)
        return {
            "requested": n_conns,
            "established": len(completed),
            "failed": len(failures) + len(conns),
            "elapsed_ms": round(elapsed * 1000.0, 1),
            "conns_per_second": round(len(completed) / elapsed, 1) if elapsed > 0 else 0.0,
            "peak_rss_kb": peak_rss,
            "peak_hwm_kb": peak_hwm,
            "idle_rss_kb": idle_rss,
            "memory_per_conn_kib": round((peak_rss - idle_rss) / max(1, len(completed)), 2),
            "fds_idle": base_fds,
            "fds_peak": peak_fds,
            "fds_after_close": after_fds,
            "rss_after_close_kb": after_rss,
            "cleanup_leak": after_fds > base_fds + 1,
        }


def soak(proxy_bin, echo_port, duration_s, workers):
    with Proxy("--idle-timeout", "30") as px:
        time.sleep(0.05)
        base_fds = fd_count(px.proc.pid)
        idle_rss = read_rss_kb(px.proc.pid)
        stop_at = time.monotonic() + duration_s
        counts = [0] * workers
        errors = [0] * workers
        kinds = ["echo", "malformed", "reject", "refused"]

        def worker(idx):
            k = idx
            while time.monotonic() < stop_at:
                kind = kinds[k % len(kinds)]
                k += 1
                try:
                    if kind == "refused":
                        dead = socket.socket()
                        dead.settimeout(2)
                        dead.bind(("127.0.0.1", 0))
                        dead_port = dead.getsockname()[1]
                        dead.close()
                        s = socket.create_connection(("127.0.0.1", px.port), timeout=3)
                        s.settimeout(3)
                        s.sendall(b"\x05\x01\x00")
                        recv_exact(s, 2)
                        s.sendall(socks_request_ipv4(dead_port))
                        rep = recv_exact(s, 10)
                        if rep[1] != 5:
                            raise RuntimeError(f"wanted refusal, got {rep[1]}")
                        recv_exact(s, 0)
                        s.close()
                    elif kind == "malformed":
                        s = socket.create_connection(("127.0.0.1", px.port), timeout=3)
                        s.settimeout(3)
                        s.sendall(b"\x05\x01\x00\x05\x01\x00\x09")
                        try:
                            s.recv(64)
                        except OSError:
                            pass
                        s.close()
                    elif kind == "reject":
                        s = socket.create_connection(("127.0.0.1", px.port), timeout=3)
                        s.settimeout(3)
                        s.sendall(b"\x05\x01\x02")
                        if recv_exact(s, 2) != b"\x05\xff":
                            raise RuntimeError("bad reject")
                        s.close()
                    else:
                        s = socket.create_connection(("127.0.0.1", px.port), timeout=3)
                        s.settimeout(3)
                        s.sendall(b"\x05\x01\x00")
                        if recv_exact(s, 2) != b"\x05\x00":
                            raise RuntimeError("bad method")
                        s.sendall(socks_request_ipv4(echo_port))
                        rep = recv_exact(s, 10)
                        if rep[1] != 0:
                            raise RuntimeError(f"connect rep {rep[1]}")
                        token = os.urandom(16)
                        s.sendall(token)
                        if recv_exact(s, 16) != token:
                            raise RuntimeError("echo mismatch")
                        s.close()
                    counts[idx] += 1
                except Exception:
                    errors[idx] += 1
                    try:
                        s.close()
                    except Exception:
                        pass
        threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(workers)]
        t0 = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        elapsed = time.monotonic() - t0
        cleanup_deadline = time.monotonic() + 5.0
        while time.monotonic() < cleanup_deadline and fd_count(px.proc.pid) > base_fds + 1:
            time.sleep(0.05)
        time.sleep(0.1)
        after_fds = fd_count(px.proc.pid)
        after_rss = read_rss_kb(px.proc.pid)
        alive = px.proc.poll() is None
        return {
            "workers": workers,
            "duration_s": round(elapsed, 2),
            "operations": sum(counts),
            "operations_per_second": round(sum(counts) / elapsed, 1) if elapsed > 0 else 0.0,
            "errors": sum(errors),
            "alive": alive,
            "fds_before": base_fds,
            "fds_after": after_fds,
            "fd_leak": after_fds > base_fds + 1,
            "idle_rss_kb": idle_rss,
            "rss_after_kb": after_rss,
        }


def build_all():
    print("building socks5 (Blood, --opt s --lto full)...", flush=True)
    subprocess.check_call(["blood", "build", "--opt", "s", "--lto", "full", "-o", BINARY], cwd=ROOT)
    print("building bench/loadgen/loadgen (Blood, --opt 3 --lto full)...", flush=True)
    subprocess.check_call(["blood", "build", "--opt", "3", "--lto", "full", "-o", LOADGEN], cwd=LOADGEN_DIR)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--build", action="store_true", help="rebuild socks5 and loadgen first")
    ap.add_argument("--size-mb", type=int, default=256, help="transfer size per throughput run (default 256)")
    ap.add_argument("--runs", type=int, default=3, help="throughput repetitions per direction (default 3)")
    ap.add_argument("--latency-iters", type=int, default=200, help="latency samples per mode (default 200)")
    ap.add_argument("--conns", type=int, default=1000, help="concurrent connections for capacity test")
    ap.add_argument("--soak-seconds", type=float, default=5.0, help="soak duration in seconds")
    ap.add_argument("--soak-workers", type=int, default=4)
    ap.add_argument("--skip-soak", action="store_true")
    ap.add_argument("--skip-capacity", action="store_true")
    ap.add_argument("--json", default=os.path.join(ROOT, "bench", "results.json"))
    args = ap.parse_args()

    if args.build:
        build_all()
    if not os.path.exists(BINARY):
        raise SystemExit(f"missing binary {BINARY}; run with --build")
    if not os.path.exists(LOADGEN):
        raise SystemExit(f"missing loadgen {LOADGEN}; run with --build")

    total_bytes = args.size_mb * 1024 * 1024
    results = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "system": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "logical_cpus": os.cpu_count(),
            "python": platform.python_version(),
        },
        "binary": {
            "path": os.path.relpath(BINARY, ROOT),
            "size_bytes": os.path.getsize(BINARY),
        },
    }
    try:
        blood_ver = subprocess.check_output(["blood", "--version"], text=True).strip()
        results["system"]["blood"] = blood_ver
    except Exception:
        pass

    print("binary size:", results["binary"]["size_bytes"], "bytes")

    # Idle memory footprint.
    with Proxy() as px:
        time.sleep(0.1)
        results["idle"] = {
            "rss_kb": read_rss_kb(px.proc.pid),
            "fds": fd_count(px.proc.pid),
        }
    print("idle:", results["idle"])

    print("throughput...", flush=True)
    throughput = {"upload": [], "download": []}
    for i in range(args.runs):
        for mode in ("upload", "download"):
            r = measure_transfer(BINARY, mode, total_bytes)
            throughput[mode].append(r)
            print(f"  run {i+1} {mode}: {r['gbps']:.2f} Gbps ({r['elapsed_ms']} ms, proxy cpu {r['proxy_cpu_ms']} ms)", flush=True)
    summary = {}
    for mode in ("upload", "download"):
        runs = throughput[mode]
        total_bits = sum(r["bytes"] * 8 for r in runs)
        total_ns = sum(r["elapsed_ms"] * 1e6 for r in runs)
        total_cpu = sum(r["proxy_cpu_ms"] for r in runs) / 1000.0
        summary[mode] = {
            "mean_gbps": round(statistics.mean(r["gbps"] for r in runs), 3),
            "max_gbps": round(max(r["gbps"] for r in runs), 3),
            "min_gbps": round(min(r["gbps"] for r in runs), 3),
            "aggregate_gbps": round(total_bits / total_ns, 3),
            "proxy_cpu_pct_one_core": round(total_cpu / (total_ns / 1e9) * 100.0, 2),
            "proxy_cpu_ms_per_gib": round(total_cpu * 1000.0 / (sum(r["bytes"] for r in runs) / (1024 ** 3)), 2),
            "peak_rss_kb": max(r["proxy_hwm_kb"] for r in runs),
        }
        print(f"  {mode}: mean {summary[mode]['mean_gbps']} Gbps, cpu {summary[mode]['proxy_cpu_pct_one_core']}% of one core", flush=True)
    results["throughput"] = {"size_bytes": total_bytes, "runs": throughput, "summary": summary}
    results["parallel_upload_4"] = measure_parallel_upload_real(BINARY, 4, max(16, args.size_mb // 4) * 1024 * 1024)
    print("parallel upload x4:", results["parallel_upload_4"], flush=True)

    echo = EchoServer()
    try:
        print("latency...", flush=True)
        with Proxy() as px:
            results["latency"] = measure_latency((BINARY, px.port), echo.port, args.latency_iters)
        print("  connect:", results["latency"]["socks_connect"], flush=True)
        print("  echo rtt:", results["latency"]["tunnel_echo_rtt"], flush=True)

        if not args.skip_capacity:
            print("capacity...", flush=True)
            results["capacity"] = measure_capacity(BINARY, echo.port, args.conns)
            print("  capacity:", results["capacity"], flush=True)

        if not args.skip_soak:
            print("soak...", flush=True)
            results["soak"] = soak(BINARY, echo.port, args.soak_seconds, args.soak_workers)
            print("  soak:", results["soak"], flush=True)
    finally:
        echo.close()

    os.makedirs(os.path.dirname(args.json), exist_ok=True)
    with open(args.json, "w") as f:
        json.dump(results, f, indent=2)
        f.write("\n")
    print("wrote", args.json)


if __name__ == "__main__":
    main()
