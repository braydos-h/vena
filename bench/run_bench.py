#!/usr/bin/env python3
"""Reproducible benchmark suite for the Blood SOCKS5 proxy.

Measures (all against controlled endpoints on 127.0.0.1):
  * sustained single-stream upload/download throughput separate from CONNECT time
  * direct TCP throughput baseline (no proxy)
  * parallel transfers on a shared wall-clock window with a start barrier
  * SOCKS5 CONNECT setup breakdown (TCP connect, greeting, request/upstream dial) and echo RTT
  * proxy CPU time, CPU % of one core, ns/byte, estimated cycles/byte, RSS/HWM, context switches
  * end-to-end transfer integrity via deterministic chunk verification
  * concurrent tunnel capacity, per-tunnel memory, file descriptors and cleanup
  * mixed-traffic soak stability
  * run-to-run statistics (mean, median, stdev, CV, min/max) and full environment metadata

Uses only the Python standard library plus the explicitly selected Blood `socks5`
proxy binary and `bench/loadgen/loadgen` binary. Run with `--build` to rebuild both.
"""
import argparse
import errno
import hashlib
import json
import os
import platform
import re
import selectors
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOADGEN_DIR = os.path.join(ROOT, "bench", "loadgen")
BINARY = os.path.join(ROOT, "socks5")
LOADGEN = os.path.join(LOADGEN_DIR, "loadgen")


def read_proc_status(pid):
    out = {}
    try:
        with open(f"/proc/{pid}/status", "r") as f:
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def read_rss_kb(pid):
    v = read_proc_status(pid).get("VmRSS", "0 kB").split()[0]
    try:
        return int(v)
    except ValueError:
        return 0


def read_hwm_kb(pid):
    v = read_proc_status(pid).get("VmHWM", "0 kB").split()[0]
    try:
        return int(v)
    except ValueError:
        return 0


def read_status_int(pid, key):
    text = read_proc_status(pid).get(key, "0").split()[0]
    try:
        return int(text)
    except ValueError:
        return 0


def read_cpu_times(pid):
    """Return (user_seconds, system_seconds) for pid from /proc/<pid>/stat."""
    try:
        with open(f"/proc/{pid}/stat", "r") as f:
            data = f.read()
        # comm may contain spaces/parens; split after the final ')'
        rest = data.rsplit(")", 1)[1].split()
        utime = int(rest[11])
        stime = int(rest[12])
        hz = os.sysconf("SC_CLK_TCK")
        return utime / hz, stime / hz
    except (OSError, ValueError, IndexError):
        return 0.0, 0.0


def read_cpu_seconds(pid):
    u, s = read_cpu_times(pid)
    return u + s


def read_sched_runtime_ns(pid):
    """Nanosecond-resolution CPU time summed over all threads via schedstat (0 if unavailable)."""
    total = 0
    try:
        tid_dir = f"/proc/{pid}/task"
        tids = os.listdir(tid_dir)
    except OSError:
        return 0
    for tid in tids:
        try:
            with open(f"{tid_dir}/{tid}/schedstat", "r") as f:
                total += int(f.read().split()[0])
        except (OSError, ValueError, IndexError):
            pass
    return total


def read_cpu_snapshot(pid):
    u, sv = read_cpu_times(pid)
    return {"user": u, "sys": sv, "ticks": u + sv, "sched": read_sched_runtime_ns(pid) / 1e9}


def proxy_cpu_from_snapshots(before, after):
    """Prefer nanosecond schedstat when it captured the work; fall back to process CPU ticks
    (important for thread-per-connection proxies whose worker threads exit mid-measurement)."""
    ticks = max(0.0, after["ticks"] - before["ticks"])
    sched = max(0.0, after["sched"] - before["sched"])
    cpu = sched if sched >= ticks * 0.75 else ticks
    return cpu, ticks, sched


def fd_count(pid):
    try:
        return len(os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        return 0


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError(f"short read {len(buf)}/{n}")
        buf += chunk
    return bytes(buf)


class Proxy:
    """Explicitly selected proxy binary (never relies on a module-global path)."""

    def __init__(self, binary, *args, listen="127.0.0.1"):
        self.binary = os.path.abspath(binary)
        self.args = list(args)
        self.listen = listen
        self.proc = None
        self.port = None
        self.ready_line = ""

    def __enter__(self):
        cmd = [self.binary, "--listen", self.listen, "--port", "0"] + self.args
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
        self.ready_line = line.strip()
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


def start_loadgen(loadgen, args):
    p = subprocess.Popen([loadgen] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = p.stderr.readline()
    m = re.search(r"ready (\d+)", line)
    if not m:
        # target may have failed before printing ready
        try:
            err = p.stderr.read()
        except Exception:
            err = ""
        p.kill()
        raise RuntimeError(f"loadgen failed to start: {line!r} {err!r}")
    return p, int(m.group(1))


def _close_streams(p):
    if p is None:
        return
    for stream in (p.stdin, p.stdout, p.stderr):
        if stream:
            try:
                stream.close()
            except Exception:
                pass


def wait_status(pid, timeout):
    deadline = time.monotonic() + timeout
    while True:
        wpid, status, ru = os.wait4(pid, os.WNOHANG)
        if wpid == pid:
            return status, ru
        if time.monotonic() > deadline:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _, status, ru = os.wait4(pid, 0)
            raise TimeoutError(f"pid {pid} timed out after {timeout}s")
        time.sleep(0.001)


def finish_proc(p, grace=1.0):
    """Let a target process exit naturally, then return its rusage (or terminate it)."""
    if p is None:
        return None
    if p.returncode is not None:
        _close_streams(p)
        return None
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        wpid, status, ru = os.wait4(p.pid, os.WNOHANG)
        if wpid == p.pid:
            p.returncode = os.waitstatus_to_exitcode(status)
            _close_streams(p)
            return ru
        time.sleep(0.002)
    try:
        p.terminate()
    except ProcessLookupError:
        pass
    try:
        status, ru = wait_status(p.pid, 2.0)
    except TimeoutError:
        status, ru = 0, None
    p.returncode = os.waitstatus_to_exitcode(status)
    _close_streams(p)
    return ru


def stop_proc(p):
    if p is None:
        return
    if p.returncode is None:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=2)
    _close_streams(p)


def run_capture(cmd, timeout=180):
    """Run a child, returning (stdout, stderr, exit_code, rusage) without losing wait4 data."""
    out = tempfile.TemporaryFile(mode="w+")
    err = tempfile.TemporaryFile(mode="w+")
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
    try:
        status, ru = wait_status(p.pid, timeout)
    finally:
        p.returncode = 0
    code = os.waitstatus_to_exitcode(status)
    p.returncode = code
    out.seek(0)
    err.seek(0)
    stdout = out.read()
    stderr = err.read()
    out.close()
    err.close()
    return stdout, stderr, code, ru


def ru_cpu_seconds(ru):
    if ru is None:
        return 0.0
    return ru.ru_utime + ru.ru_stime


OK_RE = re.compile(
    r"mode=(\S+) bytes=(\d+) connect_ns=(\d+) transfer_ns=(\d+) "
    r"start_ns=(\d+) end_ns=(\d+) verified=(\d+)"
)


def parse_client_line(text):
    lines = [ln for ln in text.splitlines() if ln.strip()]
    for line in reversed(lines):
        m = OK_RE.search(line)
        if m:
            return {
                "mode": m.group(1),
                "bytes": int(m.group(2)),
                "connect_ns": int(m.group(3)),
                "transfer_ns": int(m.group(4)),
                "start_ns": int(m.group(5)),
                "end_ns": int(m.group(6)),
                "verified": m.group(7) == "1",
            }
    raise RuntimeError(f"unexpected loadgen output: {text!r}")


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(round((len(sorted_vals) - 1) * p)))
    return sorted_vals[idx]


def dist_stats(vals):
    sv = sorted(float(v) for v in vals)
    if not sv:
        return {}
    mean = statistics.mean(sv)
    stdev = statistics.stdev(sv) if len(sv) > 1 else 0.0
    return {
        "count": len(sv),
        "mean": round(mean, 3),
        "median": round(statistics.median(sv), 3),
        "stdev": round(stdev, 3),
        "cv_pct": round(stdev / mean * 100.0, 2) if mean else 0.0,
        "min": round(sv[0], 3),
        "max": round(sv[-1], 3),
        "p90": round(percentile(sv, 0.90), 3),
        "p95": round(percentile(sv, 0.95), 3),
        "p99": round(percentile(sv, 0.99), 3),
        "p999": round(percentile(sv, 0.999), 3),
    }


def hardware_info():
    cpu_model = ""
    cpu_vendor = ""
    cpu_mhz = 0.0
    flags = ""
    try:
        with open("/proc/cpuinfo", "r") as f:
            for line in f:
                if not cpu_model and line.startswith("model name"):
                    cpu_model = line.split(":", 1)[1].strip()
                elif not cpu_vendor and line.startswith("vendor_id"):
                    cpu_vendor = line.split(":", 1)[1].strip()
                elif not cpu_mhz and line.startswith("cpu MHz"):
                    cpu_mhz = float(line.split(":", 1)[1].strip())
                elif not flags and line.startswith("flags"):
                    flags = line.split(":", 1)[1].strip()
    except OSError:
        pass
    mem_total_kb = 0
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    mem_total_kb = int(line.split()[1])
                    break
    except OSError:
        pass
    affinity = []
    try:
        affinity = sorted(os.sched_getaffinity(0))
    except Exception:
        pass
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "system": platform.system(),
        "kernel_release": platform.release(),
        "kernel_version": platform.version(),
        "libc": list(platform.libc_ver()),
        "logical_cpus": os.cpu_count(),
        "cpu_affinity": affinity,
        "cpu_model": cpu_model,
        "cpu_vendor": cpu_vendor,
        "cpu_mhz_reported": cpu_mhz,
        "cpu_flags": flags,
        "mem_total_kb": mem_total_kb,
        "python": platform.python_version(),
    }


def run_version(cmd):
    try:
        return subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True).strip().splitlines()[0]
    except Exception:
        return ""


def git_info():
    def git(*args):
        try:
            return subprocess.check_output(["git"] + list(args), cwd=ROOT, text=True).strip()
        except Exception:
            return ""
    return {
        "commit": git("rev-parse", "HEAD"),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "subject": git("log", "-1", "--pretty=%s"),
        "dirty": bool(git("status", "--porcelain")),
    }


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def source_tree_hash():
    h = hashlib.sha256()
    files = sorted(f for f in os.listdir(ROOT) if f.endswith(".blood") or f == "package.blood")
    for name in files:
        h.update(name.encode())
        h.update(b"\0")
        with open(os.path.join(ROOT, name), "rb") as f:
            h.update(f.read())
    return {"sha256": h.hexdigest(), "files": files}


def collect_environment(proxy_path, loadgen_path, build_info):
    info = hardware_info()
    info["blood"] = run_version(["blood", "--version"])
    info["clang"] = run_version(["clang", "--version"])
    info["git"] = git_info()
    info["loadavg"] = open("/proc/loadavg").read().strip() if os.path.exists("/proc/loadavg") else ""
    info["build"] = build_info
    info["source"] = source_tree_hash()
    info["binaries"] = {
        "proxy": {
            "path": os.path.relpath(os.path.abspath(proxy_path), ROOT),
            "size_bytes": os.path.getsize(proxy_path),
            "sha256": sha256_file(proxy_path),
        },
        "loadgen": {
            "path": os.path.relpath(os.path.abspath(loadgen_path), ROOT),
            "size_bytes": os.path.getsize(loadgen_path),
            "sha256": sha256_file(loadgen_path),
        },
    }
    return info


def cpu_hz_from_env(env):
    mhz = env.get("cpu_mhz_reported") or 0.0
    return mhz * 1e6 if mhz > 0 else 0.0


def measure_transfer(proxy_bin, loadgen_bin, mode, total_bytes, cpu_hz):
    """One sustained transfer over a fresh proxy; establishment is reported separately."""
    lg_mode = "upload-fixed" if mode == "upload" else "download"
    with Proxy(proxy_bin, "--idle-timeout", "0") as px:
        if mode == "upload":
            target, tport = start_loadgen(loadgen_bin, ["sink", "127.0.0.1", "0", str(total_bytes)])
        else:
            target, tport = start_loadgen(loadgen_bin, ["source", "127.0.0.1", "0", str(total_bytes)])
        try:
            cpu0 = read_cpu_snapshot(px.proc.pid)
            ctxt0_v = read_status_int(px.proc.pid, "voluntary_ctxt_switches")
            ctxt0_nv = read_status_int(px.proc.pid, "nonvoluntary_ctxt_switches")
            out, err, code, ru = run_capture(
                [loadgen_bin, "client", "127.0.0.1", str(px.port), "127.0.0.1", str(tport),
                 lg_mode, str(total_bytes)],
                timeout=180,
            )
            cpu1 = read_cpu_snapshot(px.proc.pid)
            ctxt1_v = read_status_int(px.proc.pid, "voluntary_ctxt_switches")
            ctxt1_nv = read_status_int(px.proc.pid, "nonvoluntary_ctxt_switches")
            target_ru = finish_proc(target, grace=1.0)
            if code != 0:
                raise RuntimeError(f"loadgen client failed for {mode}: rc={code} stdout={out!r} stderr={err!r}")
            if target.returncode not in (0, None):
                raise RuntimeError(f"target failed after {mode}: rc={target.returncode}")
            info = parse_client_line(out)
            if info["bytes"] != total_bytes or not info["verified"]:
                raise RuntimeError(f"transfer integrity failure: {info}")
            transfer_ns = info["transfer_ns"]
            if transfer_ns <= 0:
                raise RuntimeError("non-positive transfer time")
            proxy_cpu, proxy_cpu_ticks, proxy_cpu_sched = proxy_cpu_from_snapshots(cpu0, cpu1)
            proxy_u = max(0.0, cpu1["user"] - cpu0["user"])
            proxy_s = max(0.0, cpu1["sys"] - cpu0["sys"])
            gbps = total_bytes * 8.0 / transfer_ns
            cpu_pct = proxy_cpu / (transfer_ns / 1e9) * 100.0
            cpu_ms_per_gib = proxy_cpu * 1000.0 / (total_bytes / (1024 ** 3))
            ns_per_byte = proxy_cpu * 1e9 / total_bytes
            cycles_per_byte = proxy_cpu * cpu_hz / total_bytes if cpu_hz else 0.0
            client_cpu = ru_cpu_seconds(ru)
            target_cpu = ru_cpu_seconds(target_ru)
            return {
                "mode": mode,
                "loadgen_mode": lg_mode,
                "bytes": total_bytes,
                "integrity_verified": bool(info["verified"]),
                "connect_ms": round(info["connect_ns"] / 1e6, 3),
                "connect_us": round(info["connect_ns"] / 1e3, 1),
                "transfer_ms": round(transfer_ns / 1e6, 3),
                "total_ms": round((info["connect_ns"] + transfer_ns) / 1e6, 3),
                "gbps": round(gbps, 3),
                "proxy_cpu_ms": round(proxy_cpu * 1000.0, 3),
                "proxy_cpu_ticks_ms": round(proxy_cpu_ticks * 1000.0, 2),
                "proxy_cpu_sched_runtime_ms": round(proxy_cpu_sched * 1000.0, 3),
                "proxy_cpu_user_ms": round(proxy_u * 1000.0, 2),
                "proxy_cpu_system_ms": round(proxy_s * 1000.0, 2),
                "proxy_cpu_pct_one_core": round(cpu_pct, 2),
                "proxy_cpu_ms_per_gib": round(cpu_ms_per_gib, 2),
                "proxy_cpu_ns_per_byte": round(ns_per_byte, 4),
                "proxy_cycles_per_byte_est": round(cycles_per_byte, 4),
                "client_cpu_ms": round(client_cpu * 1000.0, 2),
                "target_cpu_ms": round(target_cpu * 1000.0, 2),
                "proxy_rss_peak_kb": read_hwm_kb(px.proc.pid),
                "proxy_rss_after_kb": read_rss_kb(px.proc.pid),
                "proxy_voluntary_ctxt_switches": max(0, ctxt1_v - ctxt0_v),
                "proxy_nonvoluntary_ctxt_switches": max(0, ctxt1_nv - ctxt0_nv),
            }
        finally:
            finish_proc(target, grace=1.0)


def measure_direct_transfer(loadgen_bin, mode, total_bytes):
    """Direct TCP client->target baseline on the same local endpoints and payload checks."""
    lg_mode = "upload-fixed" if mode == "upload" else "download"
    if mode == "upload":
        target, tport = start_loadgen(loadgen_bin, ["sink", "127.0.0.1", "0", str(total_bytes)])
    else:
        target, tport = start_loadgen(loadgen_bin, ["source", "127.0.0.1", "0", str(total_bytes)])
    try:
        out, err, code, ru = run_capture(
            [loadgen_bin, "direct-client", "127.0.0.1", str(tport), lg_mode, str(total_bytes)],
            timeout=180,
        )
        target_ru = finish_proc(target, grace=1.0)
        if code != 0:
            raise RuntimeError(f"direct client failed for {mode}: rc={code} stdout={out!r} stderr={err!r}")
        info = parse_client_line(out)
        if info["bytes"] != total_bytes or not info["verified"]:
            raise RuntimeError(f"direct integrity failure: {info}")
        transfer_ns = info["transfer_ns"]
        client_cpu = ru_cpu_seconds(ru)
        target_cpu = ru_cpu_seconds(target_ru)
        return {
            "mode": mode,
            "loadgen_mode": lg_mode,
            "bytes": total_bytes,
            "integrity_verified": bool(info["verified"]),
            "connect_us": round(info["connect_ns"] / 1e3, 2),
            "transfer_ms": round(transfer_ns / 1e6, 3),
            "total_ms": round((info["connect_ns"] + transfer_ns) / 1e6, 3),
            "gbps": round(total_bytes * 8.0 / transfer_ns, 3),
            "client_cpu_ms": round(client_cpu * 1000.0, 2),
            "target_cpu_ms": round(target_cpu * 1000.0, 2),
            "total_cpu_ms": round((client_cpu + target_cpu) * 1000.0, 2),
            "total_cpu_pct_one_core": round((client_cpu + target_cpu) / (transfer_ns / 1e9) * 100.0, 2),
        }
    finally:
        finish_proc(target, grace=1.0)


def summarize_transfer_runs(runs, mode):
    gbps_vals = [r["gbps"] for r in runs]
    total_bytes = sum(r["bytes"] for r in runs)
    total_transfer_ns = sum(r["transfer_ms"] for r in runs) * 1e6
    total_proxy_cpu = sum(r["proxy_cpu_ms"] for r in runs) / 1000.0
    gs = dist_stats(gbps_vals)
    return {
        "mode": mode,
        "runs": runs,
        "summary": {
            "mean_gbps": round(statistics.mean(gbps_vals), 3),
            "median_gbps": round(statistics.median(gbps_vals), 3),
            "stdev_gbps": gs["stdev"],
            "cv_pct": gs["cv_pct"],
            "max_gbps": round(max(gbps_vals), 3),
            "min_gbps": round(min(gbps_vals), 3),
            "aggregate_gbps": round(total_bytes * 8.0 / total_transfer_ns, 3),
            "proxy_cpu_pct_one_core": round(total_proxy_cpu / (total_transfer_ns / 1e9) * 100.0, 2),
            "proxy_cpu_ms_per_gib": round(total_proxy_cpu * 1000.0 / (total_bytes / (1024 ** 3)), 2),
            "mean_proxy_cycles_per_byte_est": round(statistics.mean(r["proxy_cycles_per_byte_est"] for r in runs), 4),
            "mean_connect_us": round(statistics.mean(r["connect_us"] for r in runs), 1),
            "peak_rss_kb": max(r["proxy_rss_peak_kb"] for r in runs),
            "integrity_verified": all(r["integrity_verified"] for r in runs),
        },
    }


def summarize_direct_runs(runs, mode, cpu_hz):
    gbps_vals = [r["gbps"] for r in runs]
    gs = dist_stats(gbps_vals)
    total_bytes = sum(r["bytes"] for r in runs)
    total_ns = sum(r["transfer_ms"] for r in runs) * 1e6
    total_cpu = sum(r["total_cpu_ms"] for r in runs) / 1000.0
    total_cpu_s = total_cpu
    return {
        "mode": mode,
        "runs": runs,
        "summary": {
            "mean_gbps": round(statistics.mean(gbps_vals), 3),
            "median_gbps": round(statistics.median(gbps_vals), 3),
            "stdev_gbps": gs["stdev"],
            "cv_pct": gs["cv_pct"],
            "max_gbps": round(max(gbps_vals), 3),
            "min_gbps": round(min(gbps_vals), 3),
            "aggregate_gbps": round(total_bytes * 8.0 / total_ns, 3),
            "total_cpu_pct_one_core": round(total_cpu / (total_ns / 1e9) * 100.0, 2),
            "total_cpu_ms_per_gib": round(total_cpu * 1000.0 / (total_bytes / (1024 ** 3)), 2),
            "total_cpu_ns_per_byte": round(total_cpu_s * 1e9 / total_bytes, 4),
            "total_cycles_per_byte_est": round(total_cpu_s * cpu_hz / total_bytes, 4) if cpu_hz else 0.0,
            "mean_connect_us": round(statistics.mean(r["connect_us"] for r in runs), 2),
            "integrity_verified": all(r["integrity_verified"] for r in runs),
        },
    }


def measure_parallel(proxy_bin, loadgen_bin, mode, streams, bytes_per_stream, cpu_hz, direct=False):
    """Parallel streams on a shared wall-clock window with a synchronized start deadline."""
    lg_mode = "upload-fixed" if mode == "upload" else "download"
    total_bytes = streams * bytes_per_stream
    proxy_ctx = Proxy(proxy_bin, "--idle-timeout", "0", "--max-conns", str(max(2048, streams + 128)))
    px = proxy_ctx.__enter__() if not direct else None
    targets = []
    clients = []
    try:
        ports = []
        for _ in range(streams):
            if mode == "upload":
                t, port = start_loadgen(loadgen_bin, ["sink", "127.0.0.1", "0", str(bytes_per_stream)])
            else:
                t, port = start_loadgen(loadgen_bin, ["source", "127.0.0.1", "0", str(bytes_per_stream)])
            targets.append(t)
            ports.append(port)
        for i in range(streams):
            if direct:
                cmd = [loadgen_bin, "direct-client", "127.0.0.1", str(ports[i]), lg_mode,
                       str(bytes_per_stream), "sync"]
            else:
                cmd = [loadgen_bin, "client", "127.0.0.1", str(px.port), "127.0.0.1", str(ports[i]),
                       lg_mode, str(bytes_per_stream), "sync"]
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, bufsize=1)
            clients.append(p)
        for i, c in enumerate(clients):
            line = c.stdout.readline()
            if line.strip() != "ready":
                err = c.stderr.read()
                raise RuntimeError(f"parallel client {i} failed before barrier: {line!r} {err!r}")

        if not direct:
            cpu0 = read_cpu_snapshot(px.proc.pid)
            ctxt0_v = read_status_int(px.proc.pid, "voluntary_ctxt_switches")
        lead_ns = 250_000_000
        deadline = time.monotonic_ns() + lead_ns
        for c in clients:
            c.stdin.write(f"{deadline}\n")
            c.stdin.flush()

        # Reap every client while preserving per-process rusage.
        rusages = [None] * len(clients)
        statuses = [None] * len(clients)
        remaining = set(range(len(clients)))
        wait_deadline = time.monotonic() + 180.0
        while remaining:
            for i in list(remaining):
                pid, status, ru = os.wait4(clients[i].pid, os.WNOHANG)
                if pid == clients[i].pid:
                    statuses[i] = status
                    rusages[i] = ru
                    clients[i].returncode = os.waitstatus_to_exitcode(status)
                    remaining.remove(i)
            if remaining and time.monotonic() > wait_deadline:
                for i in remaining:
                    try:
                        clients[i].kill()
                    except ProcessLookupError:
                        pass
                raise RuntimeError("parallel clients timed out")
            if remaining:
                time.sleep(0.001)

        if not direct:
            cpu1 = read_cpu_snapshot(px.proc.pid)
            ctxt1_v = read_status_int(px.proc.pid, "voluntary_ctxt_switches")
            proxy_cpu, proxy_cpu_ticks, proxy_cpu_sched = proxy_cpu_from_snapshots(cpu0, cpu1)

        results = []
        for i, c in enumerate(clients):
            out = c.stdout.read()
            err = c.stderr.read()
            c.stdin.close()
            c.stdout.close()
            c.stderr.close()
            if clients[i].returncode != 0:
                raise RuntimeError(f"parallel client {i} failed rc={clients[i].returncode}: {out!r} {err!r}")
            info = parse_client_line(out)
            if info["bytes"] != bytes_per_stream or not info["verified"]:
                raise RuntimeError(f"parallel integrity failure stream {i}: {info}")
            results.append({
                "stream": i,
                "bytes": bytes_per_stream,
                "connect_us": round(info["connect_ns"] / 1e3, 1),
                "transfer_ms": round(info["transfer_ns"] / 1e6, 3),
                "gbps": round(bytes_per_stream * 8.0 / info["transfer_ns"], 3),
                "start_ns": info["start_ns"],
                "end_ns": info["end_ns"],
                "verified": bool(info["verified"]),
                "client_cpu_ms": round(ru_cpu_seconds(rusages[i]) * 1000.0, 2),
            })

        target_cpu = sum(ru_cpu_seconds(finish_proc(t, grace=1.0)) for t in targets)
        starts = [r["start_ns"] for r in results]
        ends = [r["end_ns"] for r in results]
        window_start = min(starts)
        window_end = max(ends)
        shared_ns = window_end - window_start
        if shared_ns <= 0:
            raise RuntimeError("invalid shared window")
        result = {
            "mode": mode,
            "direct": direct,
            "streams": streams,
            "bytes_per_stream": bytes_per_stream,
            "total_bytes": total_bytes,
            "shared_window_ms": round(shared_ns / 1e6, 3),
            "window_start_spread_us": round((max(starts) - min(starts)) / 1e3, 1),
            "max_stream_transfer_ms": round(max(r["transfer_ms"] for r in results), 3),
            "aggregate_gbps": round(total_bytes * 8.0 / shared_ns, 3),
            "max_stream_gbps": round(max(r["gbps"] for r in results), 3),
            "mean_stream_gbps": round(statistics.mean(r["gbps"] for r in results), 3),
            "integrity_verified": all(r["verified"] for r in results),
            "streams_detail": results,
            "client_cpu_ms_total": round(sum(r["client_cpu_ms"] for r in results), 2),
            "target_cpu_ms_total": round(target_cpu * 1000.0, 2),
        }
        if not direct:
            result["proxy_cpu_ms"] = round(proxy_cpu * 1000.0, 3)
            result["proxy_cpu_ticks_ms"] = round(proxy_cpu_ticks * 1000.0, 2)
            result["proxy_cpu_sched_runtime_ms"] = round(proxy_cpu_sched * 1000.0, 3)
            result["proxy_cpu_pct_one_core"] = round(proxy_cpu / (shared_ns / 1e9) * 100.0, 2)
            result["proxy_cpu_ms_per_gib"] = round(proxy_cpu * 1000.0 / (total_bytes / (1024 ** 3)), 2)
            result["proxy_cpu_ns_per_byte"] = round(proxy_cpu * 1e9 / total_bytes, 4)
            result["proxy_cycles_per_byte_est"] = round(proxy_cpu * cpu_hz / total_bytes, 4) if cpu_hz else 0.0
            result["proxy_rss_peak_kb"] = read_hwm_kb(px.proc.pid)
            result["proxy_voluntary_ctxt_switches"] = max(0, ctxt1_v - ctxt0_v)
        return result
    finally:
        for c in clients:
            if c.returncode is None:
                try:
                    c.kill()
                except ProcessLookupError:
                    pass
                try:
                    os.wait4(c.pid, 0)
                    c.returncode = -9
                except ChildProcessError:
                    pass
            _close_streams(c)
        for t in targets:
            finish_proc(t, grace=0.2)
        if not direct:
            proxy_ctx.__exit__(None, None, None)


def socks_request_ipv4(port):
    return b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1") + port.to_bytes(2, "big")


def measure_latency(proxy_port, echo_port, iterations):
    # Warm up lazy runtime paths.
    for _ in range(25):
        s = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
        s.sendall(b"\x05\x01\x00")
        recv_exact(s, 2)
        s.sendall(socks_request_ipv4(echo_port))
        recv_exact(s, 10)
        s.close()
    samples = []
    tcp_connect = []
    greeting = []
    setup_request = []
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        s = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
        t1 = time.perf_counter_ns()
        s.sendall(b"\x05\x01\x00")
        m = recv_exact(s, 2)
        if m != b"\x05\x00":
            raise RuntimeError(f"bad method reply {m!r}")
        t2 = time.perf_counter_ns()
        s.sendall(socks_request_ipv4(echo_port))
        rep = recv_exact(s, 10)
        t3 = time.perf_counter_ns()
        if rep[1] != 0:
            raise RuntimeError(f"connect failed {rep!r}")
        s.close()
        samples.append((t3 - t0) / 1000.0)
        tcp_connect.append((t1 - t0) / 1000.0)
        greeting.append((t2 - t1) / 1000.0)
        setup_request.append((t3 - t2) / 1000.0)
    # Direct TCP connect baseline to the same echo target.
    baseline = []
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        s = socket.create_connection(("127.0.0.1", echo_port), timeout=5)
        t1 = time.perf_counter_ns()
        s.close()
        baseline.append((t1 - t0) / 1000.0)
    # Echo round-trip on one established tunnel.
    s = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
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

    def stats(vals, digits=2):
        sv = sorted(vals)
        d = dist_stats(sv)
        d["mean_us"] = round(statistics.mean(sv), digits)
        d["median_us"] = round(statistics.median(sv), digits)
        d["min_us"] = round(sv[0], digits)
        d["p95_us"] = round(percentile(sv, 0.95), digits)
        d["p99_us"] = round(percentile(sv, 0.99), digits)
        d["max_us"] = round(sv[-1], digits)
        return d

    conn = stats(samples)
    conn["direct_tcp_mean_us"] = round(statistics.mean(baseline), 2)
    conn["proxy_added_mean_us"] = round(statistics.mean(samples) - statistics.mean(baseline), 2)
    conn["tcp_connect_to_proxy"] = stats(tcp_connect)
    conn["greeting_rtt"] = stats(greeting)
    conn["request_connect_rtt"] = stats(setup_request)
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


def measure_capacity(proxy_bin, echo_port, n_conns, proxy_factory=None):
    factory = proxy_factory if proxy_factory is not None else Proxy
    with factory(proxy_bin, "--max-conns", str(max(2048, n_conns + 128)), "--idle-timeout", "0") as px:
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


def summarize_capacity_runs(runs):
    if not runs:
        return {}
    return {
        "runs": runs,
        "summary": {
            "established": min(r["established"] for r in runs),
            "failed_total": sum(r["failed"] for r in runs),
            "mean_elapsed_ms": round(statistics.mean(r["elapsed_ms"] for r in runs), 2),
            "mean_conns_per_second": round(statistics.mean(r["conns_per_second"] for r in runs), 1),
            "min_conns_per_second": min(r["conns_per_second"] for r in runs),
            "max_conns_per_second": max(r["conns_per_second"] for r in runs),
            "mean_memory_per_conn_kib": round(statistics.mean(r["memory_per_conn_kib"] for r in runs), 2),
            "cleanup_leak": any(r["cleanup_leak"] for r in runs),
        },
    }


def soak(proxy_bin, echo_port, duration_s, workers):
    with Proxy(proxy_bin, "--idle-timeout", "30") as px:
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
                s = None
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
                    if s is not None:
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


def measure_idle(proxy_bin, repeats=3):
    runs = []
    for _ in range(repeats):
        with Proxy(proxy_bin) as px:
            time.sleep(0.05)
            runs.append({"rss_kb": read_rss_kb(px.proc.pid), "fds": fd_count(px.proc.pid)})
    return {
        "runs": runs,
        "rss_kb": int(statistics.median(r["rss_kb"] for r in runs)),
        "fds": runs[0]["fds"],
    }


def build_all(proxy_path, opt, lto, loadgen_path):
    proxy_cmd = ["blood", "build", "--opt", opt, "--lto", lto, "-o", os.path.abspath(proxy_path)]
    loadgen_cmd = ["blood", "build", "--opt", "3", "--lto", "full", "-o", os.path.abspath(loadgen_path)]
    print(f"building proxy: {' '.join(proxy_cmd)}", flush=True)
    subprocess.check_call(proxy_cmd, cwd=ROOT)
    print(f"building loadgen: {' '.join(loadgen_cmd)}", flush=True)
    subprocess.check_call(loadgen_cmd, cwd=LOADGEN_DIR)
    return {"proxy_command": proxy_cmd, "loadgen_command": loadgen_cmd}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--proxy", default=BINARY, help="proxy binary to benchmark (default: ./socks5)")
    ap.add_argument("--loadgen", default=LOADGEN, help="loadgen binary (default: bench/loadgen/loadgen)")
    ap.add_argument("--build", action="store_true", help="rebuild selected proxy and loadgen first")
    ap.add_argument("--opt", default="s", help="Blood --opt for proxy build (default s)")
    ap.add_argument("--lto", default="full", help="Blood --lto for proxy build (default full)")
    ap.add_argument("--size-mb", type=int, default=256, help="transfer size per throughput run (default 256)")
    ap.add_argument("--runs", type=int, default=5, help="throughput repetitions per direction (default 5)")
    ap.add_argument("--direct-runs", type=int, default=0, help="direct TCP baseline repetitions (default: --runs)")
    ap.add_argument("--latency-iters", type=int, default=500, help="latency samples per mode (default 500)")
    ap.add_argument("--conns", type=int, default=1000, help="concurrent connections for capacity test")
    ap.add_argument("--capacity-runs", type=int, default=3, help="capacity test repetitions (default 3)")
    ap.add_argument("--parallel-streams", type=int, default=4)
    ap.add_argument("--parallel-runs", type=int, default=3)
    ap.add_argument("--skip-parallel", action="store_true")
    ap.add_argument("--skip-direct", action="store_true")
    ap.add_argument("--soak-seconds", type=float, default=5.0, help="soak duration in seconds")
    ap.add_argument("--soak-workers", type=int, default=4)
    ap.add_argument("--skip-soak", action="store_true")
    ap.add_argument("--skip-capacity", action="store_true")
    ap.add_argument("--json", default=os.path.join(ROOT, "bench", "results.json"))
    ap.add_argument("--label", default="unlabeled")
    args = ap.parse_args()

    proxy_path = os.path.abspath(args.proxy)
    loadgen_path = os.path.abspath(args.loadgen)
    build_info = {"opt": args.opt, "lto": args.lto, "blood_cpu": os.environ.get("BLOOD_CPU", "default")}
    if args.build:
        build_info.update(build_all(proxy_path, args.opt, args.lto, loadgen_path))
    if not os.path.exists(proxy_path):
        raise SystemExit(f"missing proxy binary {proxy_path}; pass --proxy or --build")
    if not os.path.exists(loadgen_path):
        raise SystemExit(f"missing loadgen binary {loadgen_path}; pass --loadgen or --build")

    total_bytes = args.size_mb * 1024 * 1024
    direct_runs = args.direct_runs if args.direct_runs > 0 else args.runs
    env = collect_environment(proxy_path, loadgen_path, build_info)
    cpu_hz = cpu_hz_from_env(env)

    results = {
        "harness": "run_bench.py v2",
        "label": args.label,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "command": sys.argv,
        "environment": env,
        "parameters": {
            "size_bytes": total_bytes,
            "runs": args.runs,
            "direct_runs": direct_runs,
            "latency_iterations": args.latency_iters,
            "capacity_conns": args.conns,
            "capacity_runs": args.capacity_runs,
            "parallel_streams": args.parallel_streams,
            "parallel_runs": args.parallel_runs,
            "soak_seconds": args.soak_seconds,
        },
    }

    print("proxy binary:", proxy_path, env["binaries"]["proxy"])
    print("idle...", flush=True)
    results["idle"] = measure_idle(proxy_path, 3)
    print("  idle:", results["idle"], flush=True)

    print("throughput (proxy + direct baseline)...", flush=True)
    proxy_runs = {"upload": [], "download": []}
    direct_runs_data = {"upload": [], "download": []}
    for i in range(args.runs):
        for mode in ("upload", "download"):
            r = measure_transfer(proxy_path, loadgen_path, mode, total_bytes, cpu_hz)
            proxy_runs[mode].append(r)
            print(f"  proxy run {i+1} {mode}: {r['gbps']:.2f} Gbps "
                  f"(transfer {r['transfer_ms']} ms, connect {r['connect_us']} us, "
                  f"proxy cpu {r['proxy_cpu_ms']} ms, verified={r['integrity_verified']})", flush=True)
            if not args.skip_direct and i < direct_runs:
                d = measure_direct_transfer(loadgen_path, mode, total_bytes)
                direct_runs_data[mode].append(d)
                print(f"  direct run {i+1} {mode}: {d['gbps']:.2f} Gbps "
                      f"(transfer {d['transfer_ms']} ms, verified={d['integrity_verified']})", flush=True)
    results["throughput"] = {
        "mode": "sustained transfer (connect establishment excluded from Gbps)",
        "upload": summarize_transfer_runs(proxy_runs["upload"], "upload"),
        "download": summarize_transfer_runs(proxy_runs["download"], "download"),
    }
    for mode in ("upload", "download"):
        summary = results["throughput"][mode]["summary"]
        print(f"  {mode}: mean {summary['mean_gbps']} Gbps (cv {summary['cv_pct']}%), "
              f"cpu {summary['proxy_cpu_pct_one_core']}% of one core, "
              f"{summary['proxy_cpu_ms_per_gib']} cpu-ms/GiB", flush=True)
    if not args.skip_direct:
        results["direct_tcp"] = {
            "mode": "direct client->target TCP baseline (no proxy)",
            "upload": summarize_direct_runs(direct_runs_data["upload"], "upload", cpu_hz),
            "download": summarize_direct_runs(direct_runs_data["download"], "download", cpu_hz),
        }
        for mode in ("upload", "download"):
            s = results["direct_tcp"][mode]["summary"]
            print(f"  direct {mode}: mean {s['mean_gbps']} Gbps (cv {s['cv_pct']}%)", flush=True)

    if not args.skip_parallel:
        print("parallel transfers (shared barrier window)...", flush=True)
        per_stream = max(1, total_bytes // args.parallel_streams)
        results["parallel"] = {}
        for direct in (False, True):
            for mode in ("upload", "download"):
                key = f"{'direct_' if direct else ''}{mode}"
                pruns = []
                for j in range(args.parallel_runs):
                    p = measure_parallel(proxy_path, loadgen_path, mode, args.parallel_streams,
                                         per_stream, cpu_hz, direct=direct)
                    pruns.append(p)
                    print(f"  parallel {key} run {j+1} x{args.parallel_streams}: "
                          f"{p['aggregate_gbps']:.2f} Gbps over {p['shared_window_ms']} ms, "
                          f"start spread {p['window_start_spread_us']} us", flush=True)
                gs = dist_stats([r["aggregate_gbps"] for r in pruns])
                summary = {
                    "mean_aggregate_gbps": round(statistics.mean(r["aggregate_gbps"] for r in pruns), 3),
                    "stdev_gbps": gs["stdev"],
                    "cv_pct": gs["cv_pct"],
                    "min_gbps": round(min(r["aggregate_gbps"] for r in pruns), 3),
                    "max_gbps": round(max(r["aggregate_gbps"] for r in pruns), 3),
                    "mean_shared_window_ms": round(statistics.mean(r["shared_window_ms"] for r in pruns), 3),
                    "integrity_verified": all(r["integrity_verified"] for r in pruns),
                }
                if not direct:
                    summary["mean_proxy_cpu_ms"] = round(statistics.mean(r["proxy_cpu_ms"] for r in pruns), 2)
                    summary["mean_proxy_cpu_pct_one_core"] = round(
                        statistics.mean(r["proxy_cpu_pct_one_core"] for r in pruns), 2)
                    summary["mean_proxy_cpu_ms_per_gib"] = round(
                        statistics.mean(r["proxy_cpu_ms_per_gib"] for r in pruns), 2)
                    summary["mean_proxy_cycles_per_byte_est"] = round(
                        statistics.mean(r["proxy_cycles_per_byte_est"] for r in pruns), 4)
                results["parallel"][key] = {"runs": pruns, "summary": summary}
                print(f"  parallel {key} summary: mean {summary['mean_aggregate_gbps']} Gbps "
                      f"(cv {summary['cv_pct']}%)", flush=True)

    echo = EchoServer()
    try:
        print("latency...", flush=True)
        with Proxy(proxy_path) as px:
            results["latency"] = measure_latency(px.port, echo.port, args.latency_iters)
        sc = results["latency"]["socks_connect"]
        print(f"  connect: mean {sc['mean_us']:.1f} us, median {sc['median_us']:.1f} us, "
              f"p99 {sc['p99_us']:.1f} us (direct tcp {sc['direct_tcp_mean_us']:.1f} us)", flush=True)
        print(f"  echo rtt: mean {results['latency']['tunnel_echo_rtt']['mean_us']:.1f} us, "
              f"median {results['latency']['tunnel_echo_rtt']['median_us']:.1f} us", flush=True)

        if not args.skip_capacity:
            print("capacity...", flush=True)
            caps = [measure_capacity(proxy_path, echo.port, args.conns) for _ in range(args.capacity_runs)]
            results["capacity"] = summarize_capacity_runs(caps)
            print(f"  capacity: {results['capacity']['summary']}", flush=True)

        if not args.skip_soak:
            print("soak...", flush=True)
            results["soak"] = soak(proxy_path, echo.port, args.soak_seconds, args.soak_workers)
            print(f"  soak: ops={results['soak']['operations']} errors={results['soak']['errors']} "
                  f"fd_leak={results['soak']['fd_leak']}", flush=True)
    finally:
        echo.close()

    os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
    with open(args.json, "w") as f:
        json.dump(results, f, indent=2)
        f.write("\n")
    print("wrote", args.json)


if __name__ == "__main__":
    main()
