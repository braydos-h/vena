# Vena Performance Engineering Report

This document records the measurement methodology, profiling evidence, accepted
optimizations, rejected experiments, and remaining bottlenecks for Vena (Blood package
and executable `socks5`). All results in this document are reproducible from this
repository; raw data is in `bench/results-before.json`, `bench/results-after.json`,
`bench/results.json`, `bench/server_benchmarks.json`, and `bench/comparison.json`.

## 1. Test environment and build

| Item | Value |
|---|---|
| Host | Linux 7.0.0-14-generic, x86-64 KVM guest, 1 logical vCPU |
| CPU | Intel Server Processor, reported 3408 MHz, AVX2 (Blood default `x86-64-v3`) |
| Memory | 1.9 GiB (MemTotal 2,009,980 kB) |
| libc / compiler | glibc 2.43, Clang 21.1.8, Blood 0.0.28 (`#de7e0ab5`, store vintage `#b6a0044a`) |
| Python | 3.14.4 (harness only; not in the data path) |
| Baseline binary | `socks5`, 444,832 B, built from commit `71a909787bceb7f604b3475b159ab86175a6f830` with `blood build --opt s --lto full` |
| Optimized binary | `socks5`, 448,928 B, built from merged commit `e303a2a` with `blood build --opt s --lto full`, SHA-256 `1eafaeecf98a11a49f01d7ba5b5843275b6e6f21a66f43741d28938f414c0674`, source SHA-256 `ac689cb8887280f57cc9104c8e6202b8cd529a5143c8a504e4834e8e88b218c5` |
| Load generator | `bench/loadgen/loadgen`, `blood build --opt 3 --lto full` |

The host has **one** logical CPU, so the proxy, load generator client, and target service
share that core in every end-to-end throughput run. This is why the direct TCP baseline
(no proxy) is reported alongside every proxy result. Multicore scaling could not be
measured on this machine and is not claimed.

## 2. Reproducible benchmark harness (`bench/run_bench.py` + `bench/loadgen`)

The harness was rebuilt before changing production code so that baseline and optimized
builds are compared under identical, trustworthy conditions:

- **Explicit binary selection:** `--proxy PATH`, `--loadgen PATH`; no global-state proxy
  selection. The measured binary path, size, and SHA-256 are recorded in JSON.
- **Separate establishment and sustained transfer:** the load generator reports
  `connect_ns` (TCP connect + SOCKS greeting/auth/CONNECT handshake) separately from
  `transfer_ns` (after the CONNECT reply through the final acknowledged/verified byte).
  Throughput is computed only from `transfer_ns`.
- **End-to-end integrity:** upload sends a deterministic per-chunk pattern (0x5a payload
  with chunk-index tags at both ends, plus a complete SIMD scan of the received buffer);
  sink returns a byte-count acknowledgement and fails on any mismatch. Download verifies
  the same pattern at the client. Every reported transfer in the JSON has
  `integrity_verified: true`; the harness aborts on mismatch.
- **Direct TCP baseline:** `loadgen direct-client` connects directly to the same local
  sink/source with the same payload verification, excluding the proxy.
- **Shared measurement window for parallel transfers:** N sync clients establish their
  tunnels, print `ready`, and wait on a common monotonic start deadline. The aggregate
  rate uses the shared window `max(end_ns) - min(start_ns)`, not the maximum of
  independently timed transfers. Direct and proxied parallel upload/download are both
  measured (default 4 streams, 256 MiB total, 5 repetitions).
- **CPU, memory, and system metrics:** proxy CPU is summed per-thread nanosecond runtime
  from `/proc/<pid>/task/*/schedstat` with a `/proc/<pid>/stat` tick fallback for proxies whose
  short-lived worker threads exit mid-measurement (the same method is used for every proxy in
  `bench/server_benchmarks.json`, including the download CPU-cost column in `README.md`),
  reported as CPU ms, % of one core, ms/GiB, ns/byte, and estimated cycles/byte using the
  reported CPU MHz. RSS/HWM, voluntary/nonvoluntary context switches, file descriptors,
  and client/target CPU via `wait4` rusage are recorded.
- **Latency percentiles:** 1,000 sequential CONNECT handshakes and 2,000 64-byte echo RTT
  samples, warmed up, with min/median/mean/p90/p95/p99/p99.9/max and breakdown into TCP
  connect to proxy, greeting RTT, and request/upstream-connect RTT; direct TCP connect
  baseline included.
- **Repetition and variation:** 7 single-stream runs per direction, 7 direct-baseline
  runs, 5 parallel runs per mode, 3 capacity runs of 1,000 tunnels, 5-second mixed soak.
  Mean, median, stdev, coefficient of variation, min, and max are written to JSON.
- **Environment metadata:** CPU model/MHz/flags, kernel, libc, compiler/Blood versions,
  affinity, Python version, git commit/branch/dirty status, source tree SHA-256, build
  commands/flags, binary hashes, and load generator hash are embedded in every JSON.
- **Controlled endpoints:** proxy listeners, targets, and direct baselines all bind and
  connect on `127.0.0.1` with ephemeral ports; auth is disabled for relay measurements.

## 3. Before/after results

**Headline result:** Vena's download relay now costs **145.3 proxy CPU-ms per GiB** (down from
**479.5 ms/GiB**, a **-69.7%** reduction) while reaching **16.45 Gbps** mean download throughput
on the 1-vCPU test host.

Same 256 MiB transfers, same single vCPU, same harness/loadgen (`bench/results-before.json`
vs `bench/results-after.json`). `opt s` size build retained for both; only the relay
implementation changed.

| Metric | Baseline | Optimized | Change |
|---|---:|---:|---:|
| Upload throughput, mean (median) | 12.121 (12.144) Gbps | **16.439 (16.402) Gbps** | **+35.6%** |
| Upload range (7 runs) | 10.629–13.314 Gbps | 15.841–16.837 Gbps | CV 7.89% → 2.08% |
| Download throughput, mean (median) | 11.841 (11.846) Gbps | **16.452 (16.599) Gbps** | **+38.9%** |
| Download range (7 runs) | 10.795–12.984 Gbps | 16.034–16.782 Gbps | CV 5.58% → 1.77% |
| Aggregate upload / download | 12.055 / 11.810 Gbps | **16.433 / 16.447 Gbps** | +36.3% / +39.3% |
| **Download proxy CPU cost** | 479.5 CPU-ms/GiB | **145.3 CPU-ms/GiB** | **-69.7%** |
| **Download proxy CPU during transfer** | 65.92% of one core | **27.81% of one core** | ~2.4× lower |
| Upload proxy CPU cost | 472.8 CPU-ms/GiB | **147.1 CPU-ms/GiB** | -68.9% |
| Upload proxy CPU during transfer | 66.35% of one core | **28.13% of one core** | ~2.4× lower |
| Proxy estimated cycles/byte, upload / download | 1.501 / 1.522 | **0.467 / 0.461** | ~3.2–3.3× lower |
| Direct TCP baseline, upload | 37.236 Gbps (CV 9.4%) | 33.176 Gbps (CV 11.3%) | unchanged binary/harness; host variance |
| Direct TCP baseline, download | 32.215 Gbps (CV 6.7%) | 30.969 Gbps (CV 7.6%) | unchanged |
| Parallel 4×64 MiB upload (shared window) | 9.370 Gbps | **13.578 Gbps** | **+44.9%** |
| Parallel 4×64 MiB download (shared window) | 9.800 Gbps | **13.913 Gbps** | **+42.0%** |
| Parallel proxy CPU-ms/GiB, upload / download | 522.5 / 511.3 | **254.9 / 246.6** | ~2× lower |
| CONNECT latency, mean / median / p95 / p99 | 242.8 / 237.6 / 292.2 / 344.5 µs | 254.8 / 246.4 / 313.5 / 343.3 µs | unchanged within host noise |
| Tunnel echo RTT 64 B, mean / median / p95 / p99 | 49.46 / 48.65 / 58.74 / 76.62 µs | 48.99 / 48.57 / 60.79 / 68.19 µs | unchanged |
| 1,000 concurrent tunnels, mean elapsed | 174.8 ms (5,736/s) | 180.0 ms (5,561/s) | 0 failed in all runs |
| RSS per idle tunnel over idle | 1.94 KiB | **1.95 KiB** | unchanged |
| Idle RSS / idle fds | 2,208 KiB / 6 | 2,228 KiB / 8 | +20 KiB, +2 pipe fds |
| Peak RSS during 256 MiB transfer | 2,352 KiB | 2,744 KiB | bounded pool; +0.4 MiB |
| Peak RSS at 1,000 tunnels | 4,168 KiB | 4,168 KiB | unchanged |
| fds after closing 1,000 tunnels | 6 (no leak) | 8 (no leak) | returns to new idle baseline |
| Binary size | 444,832 B | 448,928 B | +4,096 B (+0.9%) |
| 5 s mixed soak | 32,517 ops, 0 errors, no fd leak | 31,287 ops, 0 errors, no fd leak | RSS 2,228 → 2,312 KiB |
| Integrity | 100% verified | 100% verified | all transfers |
Latency did not materially improve: CONNECT handshake latency is dominated by process
wakeups/context switches on the single vCPU, not by the relay path (one ~1 ms outlier
inflated the optimized mean; the median p99 values are within noise). The optimized build
preserves small-flow latency/echo behaviour by keeping short tunnels on the buffered path
(see hybrid promotion below). Differences are within the run-to-run noise visible in the raw
JSON.

### Direct TCP baseline and parallel-window interpretation

The direct no-proxy baseline (~31–37 Gbps single stream) is the hardware/OS ceiling with
this load generator and verification on one shared vCPU. Four parallel direct streams peak
around 18–21 Gbps aggregate because all four loadgen clients, four targets, and the kernel
stack contend for the same core. Vena's optimized proxy consumes only ~29% of one core for
~16.4–16.5 Gbps single-stream relay; the remaining CPU is the loadgen client/target and
kernel copies. On a multicore host where client/target live on other cores, proxy-only CPU
capacity would be substantially higher, but that configuration is not testable here.

## 4. Profiling evidence and optimization hypotheses

### 4.1 Baseline hot path

- Baseline `proxy.blood` used stop-and-wait 64 KiB userspace relay buffers per direction:
  `recv` into `in_data`/`out_data`, then `send_from` until drained or `EAGAIN`.
- `strace -c` on a 1 MiB baseline upload showed ~25 `recvfrom`, ~23 `sendto`, ~25
  `epoll_wait`, 3 `epoll_pwait2`, and 7 `epoll_ctl` calls. `epoll_ctl` was already low
  because steady-state full flushes leave interests unchanged; the cost was per-chunk
  user/kernel copies and event-loop iterations.
- Compiler inspection with `blood profile socks5.main --release --fn ... --asm`:
  - `flush_to_client` is a tight loop with no hidden allocations or bounds checks besides
    overflow trap instrumentation.
  - `recv_raw` is ~1.4 KiB of code because `std.sys.Net.Live.recv_upto` includes
    runtime watched-scope/cancellation/blocking probes (`net_wait_is_watched`,
    `cancel_scope_state`, `pool_host_wait_slice_ns`) around the syscall. `send_raw` is
    smaller (~312 B). The compiler generated good code; the cost was the kernel copy and
    syscall/event volume, not a Blood-level accidental allocation.
  - `take_conn`/`put_conn` move the `Conn` struct per event; `update_interests` only
    issues `epoll_ctl` on state transitions. `Clock.now()` is called only on bytes moved
    and lazy relay-idle checks; it was not a measurable bottleneck.
- System CPU dominated application time: proxy CPU was ~66% of the single core for
  12 Gbps, almost entirely system time (kernel copies/syscalls), with ~1.5 estimated
  cycles/byte.

### 4.2 Relay buffer size sweep (buffered implementation)

Before adding kernel zero-copy, alternative fixed relay buffers were built and measured
(same 256 MiB workload, 2 runs per size, old verification loadgen):

| Buffer | Upload / Download mean Gbps | Proxy CPU-ms (up / down) | Peak RSS during transfer |
|---|---|---:|---:|
| 32 KiB | 11.14 / 10.88 | 118 / 130 | ~2.32 MiB |
| 64 KiB (baseline) | 13.07 / 11.61 | 106 / 119 | ~2.34 MiB |
| 128 KiB | 12.91 / 13.31 | 107 / 103 | ~2.42 MiB |
| 256 KiB | 14.97 / 14.89 | 90 / 91 | ~2.54 MiB |
| 512 KiB | 15.47 / 15.79 | 76 / 78 | ~2.80 MiB |

Larger buffers clearly reduce syscall/event overhead, but per-active-tunnel worst-case
memory grows linearly (`2 × max-conns × buffer`): 512 KiB buffers give up to 1 GiB for
1,024 simultaneously transferring tunnels, and pooled retention grows too. This was
rejected as the sole optimization; the portable fallback stays at 64 KiB.

### 4.3 Linux splice(2) zero-copy relay

Profiling showed the proxy's own CPU was mostly kernel data movement. Linux `splice(2)`
moves socket pages through a pipe without user-space copies. Design decisions from
measurements:

- **One shared pipe pair, not per-connection pipes.** The event loop is single-threaded;
  each relay step completes or drains its pipe before returning. A shared non-blocking
  pipe (2 fds) avoids 4 extra fds and pipe metadata per idle tunnel, preserving the
  ~1.9 KiB per-idle-tunnel footprint. Per-connection pipes were rejected.
- **Pipe size sweep** (all-loop splice variant, 256 MiB, 2 runs per size):

  | Pipe capacity | Upload / Download mean Gbps | Proxy CPU-ms (up / down) |
  |---|---:|---:|
  | 16 KiB | 8.64 / 7.27 | 144 / 194 |
  | 32 KiB | 13.84 / 13.46 | 57 / 69 |
  | 64 KiB | 14.67 / 14.53 | 48 / 51 |
  | 128 KiB | 14.88 / 15.42 | 47 / 43 |
  | **256 KiB** | **15.35 / 15.63** | **41 / 40** |
  | 512 KiB | 14.94 / 15.08 | 47 / 45 |
  | 1024 KiB | 14.24 / 14.49 | 51 / 49 |

  256 KiB was selected. `splice_once` fills the pipe from the source socket in a loop
  (multiple kernel SKB chunks per call), then drains the pipe to the destination socket in
  a loop. On `EAGAIN` from the destination, the unaccepted tail is drained into the
  connection's bounded `in_data`/`out_data` fallback buffer, which reuses pooled relay
  buffers; `recycle` enforces an 8 MiB retained-capacity cap. The shared pipe is always
  empty before returning; normal backpressure, partial-write handling, and half-close
  semantics are unchanged. If `pipe2`/`splice` probe fails (non-Linux or seccomp), or a
  `splice` call reports `ENOSYS`/`EINVAL`, the code falls back to the original buffered
  path automatically. `splice(2)` has no `MSG_NOSIGNAL`, so when the Linux splice path is
  initialized the process ignores `SIGPIPE`; a closed peer then yields `EPIPE` and normal
  per-connection cleanup.
- **Hybrid promotion for small/interactive flows.** Using splice for every 8-byte echo
  added a few microseconds and slightly slowed the 1,000-tunnel echo capacity test. Tunnels
  now use the original buffered path until they have relayed 1 MiB, then switch to splice.
  This restored echo RTT (~49 µs) and kept capacity in the same range as baseline while
  bulk transfers get the zero-copy path after a negligible 1 MiB prologue.
- **Observed effect:** final 256 MiB upload/download proxy CPU fell from ~473/479 to
  ~147/145 CPU-ms/GiB (~3× lower), throughput rose ~36–39%, and the final 16 MiB trace
  used 161 `splice`, 69 `epoll_wait`, and only 2 `recvfrom`/`sendto` calls (handshake)
  instead of ~400 recv/send pairs and ~400 event-loop iterations at 64 KiB per chunk.
  During development, allocating a fresh fallback buffer on every splice `EAGAIN` raised
  transfer HWM to ~13 MiB; switching backpressure drains to pooled buffers plus the 8 MiB
  retained-byte cap cut peak HWM back to ~2.7 MiB.

### 4.4 Load generator verification cost

The first improved harness compared each received chunk against a prepared expected
buffer with `std.bytes.eq`, reading two 256 KiB buffers per chunk. That added significant
receiver CPU (~20–30 ms per 256 MiB) and compressed proxy throughput measurements. The
load generator now verifies the received buffer in one pass: it checks the two chunk tags
and SIMD-scans the single received buffer against 0x5a, cutting verification memory reads
roughly in half while still checking every byte. This change affects both baseline and
optimized measurements equally and is part of the benchmark harness, not the proxy.

### 4.5 Compiler optimization sweep

Final source built with every supported best-effort optimization combination, 256 MiB ×
3 runs per direction, interleaved (measurements before the hybrid threshold, same splice
relay); binary sizes are exact bytes:

| Build | Size | Upload / Download mean Gbps | Proxy CPU-ms (up / down) |
|---|---:|---:|---:|
| `--opt 0 --lto full` | 1,169,824 | 14.36 / 14.83 | 55.5 / 53.8 |
| `--opt 1 --lto full` | 657,824 | 16.35 / 16.45 | 40.2 / 38.8 |
| `--opt 2 --lto full` | 653,728 | 16.39 / 16.61 | 39.0 / 38.8 |
| `--opt 3 --lto full` | 686,496 | 16.43 / 16.57 | 39.5 / 38.3 |
| **`--opt s --lto full`** | **448,928** | **16.49 / 16.35** | **38.4 / 39.2** |
| `--opt z --lto full` | 420,256 | 16.04 / 15.93 | 39.9 / 40.2 |
| `--opt 3 --lto off` | 682,400 | 16.48 / 16.43 | 38.2 / 38.5 |
| `--opt 3 --lto thin` | 686,496 | 16.43 / 16.53 | 39.1 / 38.2 |
| `--opt s --lto thin` | 448,928 | 16.57 / 16.40 | 37.4 / 39.3 |
| `--opt 3 --lto full`, `BLOOD_CPU=native` | 616,864 | 16.53 / 15.97 | 38.3 / 38.2 |

Within run-to-run noise (~2–5%), `--opt s --lto full` matches `--opt 3 --lto full` while
being ~35% smaller; `--opt 0` and `--opt z` were slower/higher variance. `--opt s --lto
full` is retained. No hot-path copies, allocations, or bounds-check fixes in Blood source
produced a measurable gain beyond the relay redesign, so none were retained solely for
theoretical cleanliness.

## 5. Rejected experiments

| Experiment | Result | Why rejected |
|---|---|---|
| Raise buffered relay buffer from 64 KiB to 256–512 KiB | Portable path reached ~15–16 Gbps and cut CPU ~30–40% | Worst-case active-tunnel memory rises 4–8× and pool retention grows; Linux splice achieves lower proxy CPU with one shared pipe and low idle memory |
| Per-connection splice pipes | Not pursued | +4 fds and pipe metadata per tunnel; destroys low idle-tunnel memory/fd profile |
| `--opt 3`, thin/no LTO, `BLOOD_CPU=native` | No reproducible throughput win over `opt s full` | Larger binary / non-portable CPU target without measurable gain |
| `Box<Conn>` / state-move refactor | Not implemented | Event count and state movement are small next to kernel copies; adds indirection without evidence |
| Timer/clock redesign | Not implemented | Clock reads and lazy idle checks did not show up as a bottleneck; preserve accurate timeouts and existing event model |
| Event notification model change (`io_uring`, edge-triggered poll) | Not implemented | No profiling evidence that `Poll.wait_timers` was the bottleneck; requirement to preserve verified level-triggered semantics; io_uring not universally available |
| Multi-reactor / thread-per-core relay | Not implemented | Host has 1 vCPU and proxy uses only ~30% of one core at 16.5 Gbps; no evidence of single-thread limitation on this hardware; would add shared-state/config complexity |

## 6. Remaining bottlenecks and limitations

1. **Single-vCPU test platform.** All throughput numbers include client + target + proxy
   on one core. The direct baseline (32–37 Gbps) shows the kernel/loadgen ceiling; the
   proxy at ~16.5–17 Gbps leaves roughly half the core to the load generator and kernel
   copies. Multicore scaling is expected from the proxy's much lower CPU usage but is
   untested here.
2. **Splice receiver-side page-frag cost.** With splice, the receiving loadgen process
   spends more kernel CPU copying from fragmented socket pages than from the buffered
   path's coalesced chunks; this is a Linux kernel/TCP loopback effect. Proxy CPU itself
   dropped ~3×, and total single-core throughput still improved ~36–39%.
3. **Latency wakeups.** Sequential CONNECT and echo latency are dominated by process
   wakeups/context switches on one vCPU; the proxy's parsing/dial path is not the limiting
   cost. No CONNECT latency improvement is claimed; measurements are preserved within
   run-to-run noise on this host.
4. **Portable fallback path.** Non-Linux builds and systems where the splice probe fails
   use the unchanged 64 KiB buffered relay (historically ~12–13 Gbps on 1 vCPU under the
   lighter old harness; lower under the stricter verification harness). macOS and Windows
   were not built/tested in this environment, though the Linux-specific FFI methods are
   target-gated and the fallback path is compile-time portable.
5. **Process-wide `SIGPIPE` disposition on Linux.** When splice initializes it calls
   `signal(SIGPIPE, SIG_IGN)` because splice has no per-call `MSG_NOSIGNAL`. This is
   appropriate for the standalone proxy process; the buffered path still uses
   `MSG_NOSIGNAL`/`SO_NOSIGPIPE`.
6. **FFI dependency surface.** The package manifest now grants `ffi: Ffi` for
   `pipe2`, `splice`, `fcntl`, `read`, `write`, and `signal` (libc symbols, called only on
   Linux). No third-party libraries were added.

## 7. Correctness and regression coverage

Final validation on the optimized tree:

```sh
blood check                          # pass
blood lint                           # 0 findings
blood test --all-reaching            # 26/26 passed
blood build --opt s --lto full -o socks5
python3 tests/test_proxy.py          # 37/37 passed
```

The integration suite now includes all prior RFC 1928/1929, allowlist, auth, timeout,
connection-limit, IPv4/IPv6/domain, pipelining, half-close, and cleanup tests plus new
regressions for:

- slow client receiver backpressure over 4 MiB with full payload verification;
- slow upstream receiver backpressure over 4 MiB with full payload verification;
- simultaneous bidirectional 2 MiB streams in both directions on one tunnel;
- abrupt interrupted upload/download transfers (RST/linger) and fd cleanup afterwards;
- byte-at-a-time fragmented IPv6 handshake;
- repeated DNS failures with reply validation, fd cleanup, and healthy follow-up relay;
- existing fragmented domain/auth handshakes, DNS failure, concurrent tunnels, and fd
  cleanup tests remain in place.

The automatic portable fallback was also verified by building a temporary variant with
`splice_pipe_init` forced to `SplicePipe.disabled()` and running all 37 integration tests
successfully. The normal build was restored and its SHA-256 rechecked.

## 8. Reproducing baseline and optimized results

```sh
# Baseline binary from the original commit (original project tree)
git worktree add /tmp/vena-baseline 71a909787bceb7f604b3475b159ab86175a6f830
(cd /tmp/vena-baseline && blood build --opt s --lto full -o /tmp/socks5-baseline)

# Optimized binary and load generator
blood build --opt s --lto full -o socks5
(cd bench/loadgen && blood build --opt 3 --lto full -o loadgen)

# Before and after (same harness, same parameters)
python3 bench/run_bench.py --label baseline --proxy /tmp/socks5-baseline \
  --size-mb 256 --runs 7 --direct-runs 7 --latency-iters 1000 \
  --conns 1000 --capacity-runs 3 --parallel-streams 4 --parallel-runs 5 \
  --soak-seconds 5 --json bench/results-before.json

python3 bench/run_bench.py --label optimized --proxy socks5 \
  --size-mb 256 --runs 7 --direct-runs 7 --latency-iters 1000 \
  --conns 1000 --capacity-runs 3 --parallel-streams 4 --parallel-runs 5 \
  --soak-seconds 5 --json bench/results-after.json
```

Cross-server comparison can be reproduced with `bench/compare_proxies.py` (Vena vs
microsocks) and the methodology recorded in `bench/server_benchmarks.json` for the other
servers (upstream sources/releases built in `/tmp/sockscmp` during this study).
