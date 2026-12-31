# Vena — a native Blood SOCKS5 CONNECT proxy

**Vena** (Blood package and executable name `socks5`) is a lightweight, event-driven SOCKS5 proxy
written from scratch in **Blood** (RFC 1928). The entire proxy, DNS worker pool, tests, and native
benchmark client are Blood code over `std.sys` (`Net`, `Poll`, `Clock`, `Dns`, `Threads`,
`sync.Channel`, `Waker`); no FFI, C library, or third-party package is used by the proxy.

Pinned compiler: **Blood 0.0.28** (`#de7e0ab5`, store vintage `#b6a0044a`). Build requires
Clang 16+ (as required by Blood) and a working `blood` in `PATH`.

## Public Report

**Project:** Vena — a Blood-native SOCKS5 CONNECT proxy  
**Version:** 0.1.0 (report date: 2026-12-31)  
**License:** MIT  
**Repository:** [github.com/braydos-h/vena](https://github.com/braydos-h/vena) (public, `main` branch)  
**Pinned toolchain:** Blood 0.0.28 (`#de7e0ab5`, store vintage `#b6a0044a`)

### Executive summary

Vena is a single-purpose SOCKS5 proxy written natively in Blood. It implements RFC 1928 no-auth
`CONNECT` for IPv4, IPv6, and domain names, with a non-blocking `std.sys.Poll` event loop, two
dedicated DNS worker threads, bounded reusable buffers, configurable connection limits and
timeouts, and an approved-destination rule language (host, wildcard subdomain, IPv4/IPv6 CIDR,
optional port). It passes all 21 Blood unit tests and all 27 Python integration/compliance tests,
with a clean `blood check` and `blood lint`.

Measured on a single-CPU Linux x86-64 loopback environment, the release build (`440,736` bytes)
reaches **12.46 Gbps mean upload** and **13.11 Gbps mean download** with a 256 MiB transfer,
**245.8 µs mean SOCKS5 CONNECT latency**, **49.8 µs mean 64-byte echo RTT**, and **1,000
concurrent established tunnels** at **1.43 KiB RSS per idle tunnel**. A 5-second mixed soak
completed **32,007 operations with zero errors and zero leaked file descriptors**.

### Scope and protocol compliance

- **Supported:** RFC 1928 greeting with no-auth method selection, `CONNECT` (`CMD=1`), `ATYP=1`
  IPv4, `ATYP=3` domain (resolved asynchronously through the OS resolver), `ATYP=4` IPv6, partial
  reads/writes, pipelined greeting/request/payload, TCP half-close propagation, destination
  allowlists, max-connection limit, handshake/connect/idle timeouts, IPv4 and IPv6 listeners.
- **Rejected cleanly:** unsupported commands (`BIND`, `UDP ASSOCIATE`) reply `0x07`; unsupported
  address types reply `0x08`; destinations outside `--allow` reply `0x02`; DNS failure replies
  `0x04`; refused dials reply `0x05`; connect/DNS timeouts reply `0x06`; malformed greetings and
  requests close or return the appropriate general-failure reply.
- **Deliberately unsupported in 0.1.0:** authentication beyond no-auth, UDP relay, `BIND`,
  encryption/TLS, graceful shutdown drain, logging/metrics endpoints, and runtime configuration
  reload.

### Verification

| Check | Result |
|---|---|
| `blood check` | clean |
| `blood lint` | 0 findings |
| `blood test --all-reaching` | 21/21 Blood tests passed |
| `python3 tests/test_proxy.py` | 27/27 integration tests passed |
| Soak + fd cleanup | 0 errors, fds returned to idle baseline |

The Blood tests cover wire parsing at every truncation boundary, malformed request variants,
reply encodings and errno-to-reply mapping, CLI validation, and allowlist parsing/matching
(exact/suffix domains, IPv4/IPv6 CIDR, ports). The Python tests exercise real sockets against the
compiled binary: IPv4/IPv6/domain tunnels, fragmented and pipelined handshakes, auth rejection,
unsupported commands/address types, malformed inputs, mid-handshake disconnects, upstream
refusal/DNS failure, allowlist enforcement including resolved-IP filtering, concurrent
full-duplex relays, half-close, connection limits, all timeout modes, default loopback binding,
IPv6 listener, and descriptor cleanup.

### Measured performance and efficiency

Environment: Linux 7.0.0 x86-64 (glibc 2.43), 1 logical CPU, loopback networking; raw data in
`bench/results.json`.

| Metric | Measured result |
|---|---|
| Release binary size (`--opt s --lto full`) | 440,736 bytes (430.4 KiB) |
| Idle RSS / open fds | 2,220 KiB / 6 fds |
| Upload throughput (256 MiB × 3) | 12.46 Gbps mean (range 11.53–13.80), ~63% of one core |
| Download throughput (256 MiB × 3) | 13.11 Gbps mean (range 12.78–13.50), ~61% of one core |
| SOCKS5 CONNECT latency (200 sequential) | 245.8 µs mean / 240.8 µs median / 288.0 µs p95 |
| Tunnel echo RTT, 64 B (400 samples) | 49.8 µs mean / 49.2 µs median / 59.5 µs p95 |
| 1,000 concurrent tunnels | 178.5 ms (5,603 tunnels/s), 0 failed, peak RSS 3,644 KiB |
| Memory over idle per established tunnel | 1.43 KiB (lazy relay buffer acquisition) |
| FDs at 1,000 tunnels / after close | 2,006 / 6 (idle baseline) |
| 5 s soak, 4 workers, mixed valid/malformed/refused | 32,007 ops (~6,401 ops/s), 0 errors, fds 6 → 6 |

All figures are single-core end-to-end numbers: the proxy, load generator, and target share the
same core, so absolute throughput and run-to-run variance reflect that environment.

### Comparison position

Against **microsocks** (MIT, C, thread-per-client), measured on the same machine with the same
load generator and target (`bench/comparison.json`): Vena delivered **12.79 Gbps versus
7.87 Gbps mean upload** and **12.29 Gbps versus 9.90 Gbps mean download**, used **3,648 KiB
versus 19,228 KiB peak RSS at 1,000 tunnels**, and kept **1.43 KiB versus 17.28 KiB per tunnel**.
Microsocks wins on binary size (23,040 B vs 440,736 B), idle memory (2,028 KiB vs 2,220 KiB), and
median echo RTT (42.1 µs vs 50.1 µs), and it offers user/password authentication that Vena does
not. Vena adds destination allowlisting, async DNS, configurable handshake/connect/idle timeouts,
half-close propagation, and a smaller steady-state per-tunnel footprint. The wider comparison
table (HevSocks5Server, 3proxy, armon/go-socks5, things-go/go-socks5, fast-socks5, GOST) is in
[Comparison with other SOCKS5 repositories](#comparison-with-other-socks5-repositories).

### Risks, limitations, and public-interest notes

- Vena has **no authentication and no transport encryption**. It defaults to `127.0.0.1:1080`;
  exposing it on a non-loopback address should be protected by host firewall/network policy and
  a restrictive `--allow` list.
- `CONNECT` over TCP only: `BIND` and UDP (`UDP ASSOCIATE`) are not implemented.
- Relay I/O uses one event-loop thread; a process uses one CPU core. DNS uses two fixed worker
  threads running blocking `getaddrinfo`; in-flight lookups cannot be cancelled, though the
  client-visible wait is bounded by `--connect-timeout` and late answers are discarded.
- Timeouts are whole seconds (`0` disables); successful `CONNECT` replies advertise
  `BND.ADDR=0.0.0.0`, `BND.PORT=0`; there is no graceful drain on signal and only the startup line
  is logged.
- Built and measured only on Linux x86-64 with pinned Blood 0.0.28; the code uses Blood's
  portable `std.sys` APIs but macOS/Windows were not tested. See
  [Known limitations](#known-limitations) for the full list.

### Reproducibility

```sh
blood check && blood lint && blood test
python3 tests/test_proxy.py
python3 bench/run_bench.py --build
# optional cross-project benchmark (see Comparison section for microsocks build):
python3 bench/compare_proxies.py --build --microsocks /tmp/microsocks/microsocks
```

Release status: **0.1.0 — implementation, tests, benchmarks, and comparisons complete**;
source is published on `main` at [github.com/braydos-h/vena](https://github.com/braydos-h/vena),
with compiled `socks5` and `bench/loadgen/loadgen` binaries present in the local working tree.

## Features

- SOCKS5 `CONNECT` over TCP with IPv4 (`ATYP=1`), domain (`ATYP=3`), and IPv6 (`ATYP=4`)
- Default listener `127.0.0.1:1080` (IPv4/IPv6 literal or `--listen`)
- Configurable concurrent connection limit, handshake timeout, DNS+connect timeout, idle timeout
- Configurable approved destinations: `*`, host, `*.suffix` domain, IPv4 CIDR, IPv6 CIDR, optional port
- Correct partial-read/partial-write handling, pipelined greeting/request/payload, TCP half-close,
  and malformed-request rejection with RFC reply codes
- Async DNS through two dedicated Blood threads (`Channel` + `Waker`) so blocking `getaddrinfo`
  never stalls the event loop
- Bounded, lazily acquired, recycled relay buffers (`64 KiB` per direction while data is in flight;
  idle established tunnels hold only 512-byte handshake buffers)
- Single-threaded readiness loop over `std.sys.Poll` (epoll on Linux, kqueue on macOS, WSAPoll on Windows)
- No runtime heap allocation in the steady-state relay loop (buffers are pooled; timers are O(log n)
  and only rearmed lazily on idle expiry)

## Project layout

```
main.blood            CLI entry, --help/--version
config.blood          argument parsing, approved-destination rule parser and matcher
protocol.blood        RFC 1928 greeting/request parser and reply encoders (pure, unit-tested)
proxy.blood           epoll/poll event loop, connection state machine, relay, timers, buffer pools
dns.blood             DNS worker pool protocol (threads + Channel + Waker)
*_tests.blood         Blood unit tests (protocol + config)
tests/test_proxy.py   automated Python integration/compliance/failure/cleanup tests
bench/run_bench.py    reproducible throughput/latency/capacity/memory/soak benchmark suite
bench/compare_proxies.py  head-to-head harness for another SOCKS5 binary (microsocks)
bench/loadgen/        small Blood blocking TCP load generator / sink / source helpers
bench/results.json    latest measured results for Vena
bench/comparison.json latest Vena vs microsocks results
README.md             usage, architecture, public report, benchmarks, comparisons, limitations
LICENSE               MIT
```

## Build

```sh
blood check
blood lint
blood test
blood build --opt s --lto full -o socks5
```

The release executable `socks5` is built with `--opt s --lto full` (size-optimized but measured
at the same throughput as `--opt 3`; see the size/speed note below). A plain `blood build` also
works and produces a working optimized binary.

## Usage

```sh
./socks5                                   # 127.0.0.1:1080, defaults
./socks5 --port 1080
./socks5 --listen ::1 --port 1080          # IPv6 listener (IPV6_V6ONLY=true)
./socks5 --port 0                          # ephemeral port; startup line reports the actual port
./socks5 --max-conns 4096 --handshake-timeout 5 --connect-timeout 5 --idle-timeout 60
./socks5 --allow '*.example.com:443,10.0.0.0/8,127.0.0.1:1080'
```

The server prints one startup line to stderr, e.g. `socks5: listening on 127.0.0.1:1080`.
Example use:

```sh
curl --socks5-hostname 127.0.0.1:1080 https://example.com/
# or with curl's built-in SOCKS5 support:
curl --socks5 127.0.0.1:1080 http://127.0.0.1:8080/
```

### Options

| Option | Default | Meaning |
|---|---|---|
| `-l, --listen ADDR` | `127.0.0.1` | Bind address: IPv4 or IPv6 literal (`localhost` accepted) |
| `-p, --port PORT` | `1080` | Bind port (`0` picks an ephemeral port) |
| `--max-conns N` | `1024` | Maximum accepted connections (`1..1,000,000`) |
| `--handshake-timeout S` | `10` | Seconds from accept to completed request; `0` disables |
| `--connect-timeout S` | `10` | Seconds covering DNS wait plus all upstream dial attempts; `0` disables |
| `--idle-timeout S` | `300` | Seconds without transferred bytes on an established tunnel; `0` disables |
| `--allow RULE` | unrestricted | Approved destination rule; repeatable or comma-separated |

`--flag=value` and `--flag value` are both accepted. Invalid arguments exit with status 2.

### Approved destinations (`--allow`)

With no `--allow`, every destination is permitted. With one or more rules, a target is allowed
only if some rule matches (and, for a rule with a port, the target port matches):

- `*` — any host/address; `*:443` — any host on port 443
- `example.com` — exact hostname, ASCII case-insensitive; `example.com:443`
- `*.example.com` — subdomains of `example.com` (does **not** match apex `example.com`);
  `*.example.com:443`
- `10.0.0.0/8` or `10.1.2.3` — IPv4 CIDR/literal, optional `:port` (`10.0.0.0/8:443`)
- `[::1]`, `[2001:db8::]/32`, `[::1]:1080` — bracketed IPv6 CIDR/literal with optional `:port`

Semantics: for a numeric-address request, only `*`/IPv4/IPv6 rules can match. For a domain
request, exact/suffix host rules match the requested name; if the name is not matched but the
list contains IP rules, the proxy resolves the name and connects only to resolved addresses
matching over an IP rule (denying with reply `0x02` if none match). A hostname rule explicitly
trusts DNS for that name. Host rules are ASCII case-insensitive; no IDNA conversion is done
(use punycode in rules and requests); a trailing dot is not stripped for matching.

## SOCKS5 behavior

- Greeting: requires `VER=5`, `NMETHODS>=1`; selects no-auth (`0x00`) if offered, otherwise replies
  `05 FF` and closes. Bad version/malformed greeting closes without a reply.
- Request: requires `VER=5`, `RSV=0`, `CMD=1` (`CONNECT`). Replies:
  - `0x00` success, with fixed `BND.ADDR=0.0.0.0`, `BND.PORT=0`
  - `0x01` general failure / malformed (`RSV!=0`, zero-length or invalid UTF-8 domain)
  - `0x02` not allowed by destination rules
  - `0x03` network unreachable, `0x04` host unreachable (DNS failure / no usable address),
    `0x05` connection refused, `0x06` connect/DNS timeout
  - `0x07` unsupported command (`BIND`/`UDP ASSOCIATE`), `0x08` unsupported address type
- Once a tunnel is established, payload bytes can flow in both directions simultaneously; TCP
  half-close is forwarded with `shutdown(SHUT_WR)` and the opposite direction stays open until
  both sides have finished. Bytes pipelined after the request are forwarded after the reply.
- Excess connections over `--max-conns` are accepted and immediately closed.
- On persistent accept errors (e.g. `EMFILE`), the listener is deregistered and retried after
  100 ms instead of spinning.

## Architecture notes

- Every accepted client and upstream socket is tagged with a 64-bit token containing slot index,
  30-bit generation, and side bit; reused slots increment the generation so stale readiness events
  cannot affect a new connection. Timer events use Blood's `TimerHeap` + `Poll.wait_timers`, with
  one timer slot per connection plus one reserved listener-retry slot.
- Each direction is stop-and-wait with one buffer: read only when the buffer is empty, write until
  drained or `EAGAIN`, and disable source readability while pending data exists. A 64 KiB relay
  buffer is taken from a pool on demand, moved into the direction when a read happens, and returned
  to the pool (capped at 128 buffers / 8 MiB retained) once drained. Established idle tunnels keep
  only two 512-byte handshake buffers. Small and relay pools are bounded; idle startup uses 6 fds
  and ~2.2 MiB RSS.
- Upstream dials use non-blocking `connect_start`/`connect_finish`; when DNS returns several
  addresses they are tried sequentially with the remaining connect-timeout budget.
- Idle timeout is lazy: activity only updates a nanosecond timestamp; on timer expiry the deadline
  is checked/extended or the tunnel is closed, avoiding any timer-heap write per packet.
- DNS requests carry the connection token as their id, so late replies after timeout/reuse are
  dropped without a lookup table. Two worker threads run the blocking resolver; the main loop is
  awakened via `Poller.waker`.
- `getaddrinfo` cannot be cancelled; abandoned lookups occupy a DNS worker until the OS resolver
  returns. The request queue is bounded (up to 1024); a full queue answers `0x01`.

## Tests

```sh
blood test                               # 21 Blood tests (protocol + config/rules)
python3 tests/test_proxy.py              # 27 integration/compliance tests
```

Blood tests cover greeting/request parsing at every truncation boundary, malformed variants,
reply encoding, option parsing, CIDR/domain/port rule parsing and matching, and IPv6.

Python tests start the compiled binary on ephemeral ports and exercise IPv4/IPv6/domain CONNECT,
fragmented and pipelined handshakes, no-auth negotiation and rejection, unsupported commands/ATYP,
malformed requests, mid-handshake disconnects, connection refused, DNS failure, allow-list
host/CIDR/suffix/IPv6/port rules (including resolved-address filtering), TCP half-close,
target-sends-then-closes, connection limits, handshake/idle/connect timeouts and `0` disabling,
concurrent full-duplex tunnels, default localhost binding, IPv6 listener, and file-descriptor
cleanup.

## Benchmarks

```sh
python3 bench/run_bench.py --build           # rebuild binaries, run full suite, write bench/results.json
python3 bench/run_bench.py --size-mb 128 --runs 1 --conns 500 --soak-seconds 2 --skip-capacity
```

The suite uses a native Blood load generator (`bench/loadgen`) for throughput so Python is not in
the data path, and a selector-based Python echo target/client for connection latency, concurrent
capacity, and soak testing. It measures proxy CPU time from `/proc/<pid>/stat`, RSS/HWM from
`/proc/<pid>/status`, and file descriptors from `/proc/<pid>/fd`.

### Measured results (latest `bench/results.json`)

Environment: Linux 7.0.0 x86_64 (glibc 2.43), 1 logical CPU, Blood 0.0.28
(`#de7e0ab5`), binary `socks5` built with `--opt s --lto full`.

| Metric | Result |
|---|---|
| Compiled binary size | **440,736 bytes** (430.4 KiB) |
| Idle RSS / fds | **2,220 KiB** / 6 fds |
| Upload throughput (256 MiB, 3 runs) | mean **12.46 Gbps**, max 13.80, min 11.53 (aggregate 12.39) |
| Download throughput (256 MiB, 3 runs) | mean **13.11 Gbps**, max 13.50, min 12.78 (aggregate 13.10) |
| Proxy CPU during transfer | ~**61–63% of one core**, ~**400–440 CPU-ms per GiB** (includes syscalls; client+sink share the single CPU) |
| Parallel upload (4 streams × 64 MiB) | aggregate **11.49 Gbps** on 1 CPU (context-switch overhead) |
| Peak RSS during 256 MiB transfer | 2,348 KiB |
| SOCKS5 CONNECT latency (200 sequential) | mean **245.8 µs**, median 240.8, p95 288.0, p99 309.5 µs |
| Direct TCP connect baseline | mean 52.16 µs (proxy adds ~193.6 µs for accept + greeting + request + upstream dial) |
| Tunnel echo RTT (64 B, 400 samples) | mean **49.8 µs**, median 49.2, p95 59.5, p99 70.1 µs |
| Concurrent established tunnels | **1,000 / 1,000** in 178.5 ms (**5,603 tunnels/s**), 0 failed |
| Memory at 1,000 established tunnels | peak RSS **3,644 KiB** (~**1.43 KiB per idle tunnel** over idle RSS, lazy buffers) |
| FDs during 1,000 tunnels / after close | 2,006 / **6** (same as idle; no leak) |
| Soak (4 workers, 5 s, mixed success/malformed/refused) | **32,007 ops** (~6,401 ops/s), **0 errors**, alive, fds 6 → **6**, RSS 2,200 → 2,280 KiB |

Notes: this machine has one logical CPU, so load generator, target service, and proxy contend for
the same core; absolute Gbps is therefore a single-core end-to-end figure. A one-off build sweep
on the same workload gave ~13.4 Gbps for `--opt 3 --lto full` (674,208 B), ~14.3/13.3 Gbps for
`--opt s --lto full` (440,736 B), and ~13.4/12.3 Gbps for `--opt z --lto full` (407,968 B); `--opt s`
was chosen for the best size/throughput balance. Run-to-run variance on the shared single core is
visible in the upload min/max.

### Reproducing and measuring optimizations

- Change `RELAY_BUFFER_BYTES` or pool caps in `proxy.blood`, rebuild, and rerun
  `bench/run_bench.py --build`. A buffer-size sweep (2 runs each, 256 MiB transfers) measured
  ~4.7/4.5 Gbps at 8 KiB, ~6.7/7.5 at 16 KiB, ~9.7/10.5 at 32 KiB, ~13.6/12.7 at 64 KiB, and
  ~14.4/13.3 at 128 KiB (upload/download means); 64 KiB was selected to bound peak tunnel memory.
- Compare compiler flags with `blood build --opt {2,3,s,z} --lto full -o /tmp/socks5-optX` and
  point the load generator at each binary.

## Comparison with other SOCKS5 repositories

Metadata below is a snapshot from GitHub on 2026-12-31 (stars are approximate and change);
features come from each project's README/source at that time. This project is intentionally
scoped to a single-purpose, auditable, native Blood SOCKS5 CONNECT proxy rather than a
multi-protocol proxy suite or embeddable library.

| Project | Language / License | Stars* | Architecture | SOCKS5 commands | Auth | Destination policy / controls | Tradeoffs vs this proxy |
|---|---|---:|---|---|---|---|---|
| **socks5 (this repo)** | Blood / MIT | new | Single-thread `Poll` event loop + 2 DNS worker threads; pooled bounded buffers | `CONNECT` | No-auth only (others get `05 FF`) | `--allow` host / `*.suffix` / IPv4/IPv6 CIDR + port, resolved-IP filtering, `--max-conns`, handshake/connect/idle timeouts | 441 KB binary, ~1.4 KiB per idle tunnel, ~12–13 Gbps single stream; no UDP/BIND/auth |
| [rofl0r/microsocks](https://github.com/rofl0r/microsocks) | C / MIT | ~2.3k | Thread per client, minimal blocking `poll` relay | `CONNECT` | No-auth, user/pass, auth-once | Client-IP whitelist (`-w`); no destination allowlist; relay `-t` timeout | Much smaller 23 KB binary and mature/simple; no destination ACL, no half-close relay, no UDP/BIND |
| [heiher/hev-socks5-server](https://github.com/heiher/hev-socks5-server) | C / MIT | ~642 | Multi-worker C server, YAML config, C/Java/Kotlin APIs | `CONNECT`, `UDP ASSOCIATE`, extended `FWD UDP` | Multiple user/pass accounts, auth file live reload | Per-user connection limits (via firewall mark), bind address/interface, mark, TCP fastopen, timeouts; no destination ACL documented | Much broader C feature set (UDP, workers, config file); larger surface than this minimal daemon |
| [3proxy/3proxy](https://github.com/3proxy/3proxy) | C / BSD-style custom (also Apache-2.0/GPL/LGPL) | ~5.7k | Threaded multi-protocol proxy suite | `CONNECT`, `UDP ASSOCIATE`, `BIND` | User/pass, RADIUS, DNS-hostname/Windows auth | Rich ACL by user/source/destination IP/hostname/port/day/time, bandwidth quotas, parent chaining | Very feature-complete (HTTP/FTP/POP3/SMTP/DNS/TLS/admin) but far larger codebase/config and not a single-purpose minimal proxy |
| [armon/go-socks5](https://github.com/armon/go-socks5) | Go / MIT | ~2.1k | Go library, goroutine per connection | `CONNECT` | No-auth, user/pass | Programmatic `Ruleset` filtering and custom resolver | Embeddable Go building block; no UDP/BIND, no standalone ACL CLI |
| [things-go/go-socks5](https://github.com/things-go/go-socks5) | Go / MIT | ~621 | Go library, goroutine and buffer pools | `CONNECT`, `UDP ASSOCIATE` (BIND TODO) | No-auth, user/pass, optional user address limits | Programmatic filtering, custom DNS resolver | More features than armon's library; still library/Go runtime, not a minimal native binary |
| [dizda/fast-socks5](https://github.com/dizda/fast-socks5) | Rust / MIT | ~631 | Async Tokio client/server library | `CONNECT` + UDP | No-auth, user/pass, custom `AuthMethod` trait | Custom request handlers/routing via server typestate API | Async/scalable and extensible; Tokio dependency; library with examples, not a standalone ACL daemon |
| [go-gost/gost](https://github.com/go-gost/gost) (successor to [ginuerzh/gost](https://github.com/ginuerzh/gost)) | Go / MIT | ~8.1k active (~18.3k old repo) | Full multi-protocol tunnel/proxy platform | SOCKS5 alongside HTTP/HTTPS/SS/SNI/TLS/WS/gRPC tunnels | User/pass, TLS, permission/routing controls | Routing/bypass rules, load balancing, multi-level chains, DNS/TUN features | Huge ecosystem and feature set; much larger binary/operability surface for a single SOCKS5 hop |

Dante (C, long-standing SOCKS server/client, distributed from inet.no rather than a primary
GitHub repo) is another mature reference point, but its daemon/config footprint is closer to
3proxy than to this minimal proxy.

### Head-to-head benchmark vs microsocks

Both proxies were tested on the same machine (1 logical CPU, Linux x86-64) with the same native
Blood load generator, local echo target, and Python selector client. Upload uses fixed-length
sink acknowledgements (so microsocks, which closes both relay directions on EOF, can be compared
fairly); download uses a fixed-length source. Raw data: `bench/comparison.json`.

| Metric | socks5 (Blood) | microsocks (C) |
|---|---|---|
| Build | Blood 0.0.28, `--opt s --lto full` | `cc -O2 -pthread -std=c99 ...` + `strip` |
| Binary size (dynamic) | 440,736 B (430 KiB) | **23,040 B (22.5 KiB)** |
| Idle RSS / fds | 2,220 KiB / 6 | 2,028 KiB / 4 |
| Upload, 256 MiB × 5 (fixed ack) | **12.79 Gbps mean** (10.50–14.10), 63.5% one core | 7.87 Gbps mean (7.04–8.79), 61.1% one core |
| Download, 256 MiB × 5 | **12.29 Gbps mean** (11.82–13.06), 64.0% one core | 9.90 Gbps mean (9.10–10.42), 72.7% one core |
| SOCKS5 CONNECT latency (200) | **260.3 µs mean**, 252.5 median, 304.6 p95, 327.4 p99 | 276.6 µs mean, 275.8 median, 346.1 p95, 370.6 p99 |
| Echo RTT, 64 B (400) | 50.9 µs mean, 50.1 median, 64.5 p95 | 52.6 µs mean, **42.1 median**, 65.3 p95 |
| 1,000 concurrent tunnels | **185.4 ms** (5,394/s), 0 failed | 219.2 ms (4,561/s), 0 failed |
| Peak RSS at 1,000 tunnels | **3,648 KiB** | 19,228 KiB |
| Memory per idle tunnel (over idle) | **1.43 KiB** | 17.28 KiB (thread stacks) |
| FDs during / after 1,000 tunnels | 2,006 / **6** (idle) | 2,004 / 4 (idle) |
| RSS after closing 1,000 tunnels | **3,720 KiB** | 15,228 KiB |
| Destination allowlist | **Yes** (host, suffix, IPv4/IPv6 CIDR, port) | No (client-IP whitelist only) |
| TCP half-close forwarding | **Yes** | No (relay closes both sides on EOF) |
| Handshake / connect / idle timeouts | **Yes** (all configurable) | Relay `-t` timeout only |
| User/password authentication | No | **Yes** (plus auth-once) |
| UDP / BIND | No | No |

Interpretation: this proxy trades microsocks' tiny 23 KB footprint and user/password auth for
~1.6× upload throughput, lower per-tunnel memory, destination allowlisting, async DNS, explicit
timeouts, and half-close handling; microsocks has lower idle RSS and a smaller binary and slightly
better median echo RTT. Single-core loopback measurements vary run to run; absolute results and
methodology are recorded in `bench/results.json` and `bench/comparison.json`.

Reproduce the comparison (clones/builds microsocks outside the repo):

```sh
git clone --depth 1 https://github.com/rofl0r/microsocks /tmp/microsocks
(cd /tmp/microsocks && cc -O2 -pthread -std=c99 sockssrv.c server.c sblist.c sblist_delete.c -lpthread -o microsocks && strip microsocks)
python3 bench/compare_proxies.py --build --microsocks /tmp/microsocks/microsocks
```

## Known limitations

- **TCP CONNECT only.** `BIND` and `UDP ASSOCIATE` are rejected with reply `0x07`; UDP is not relayed.
- **No-auth only.** Username/password (RFC 1929) is not implemented; such methods are refused with
  `05 FF`.
- **Single-threaded relay loop.** One process uses one core for all socket I/O; DNS is offloaded to
  two worker threads, but there is no `SO_REUSEPORT` multi-reactor option. Throughput on multi-core
  hosts would require running multiple processes on distinct ports/listeners.
- **DNS worker model.** Resolution uses the OS resolver (`getaddrinfo`) in two fixed worker threads;
  in-flight blocking lookups cannot be cancelled and can delay later lookups behind them. Queue is
  bounded at min(`--max-conns`, 1024). `--connect-timeout` bounds the client-visible wait and replies
  `0x06`; a late DNS result is discarded. No custom `/etc/resolv.conf`/DoH resolver is built in.
- **Reply address.** Successful CONNECT replies always use `ATYP=1`, `BND.ADDR=0.0.0.0`,
  `BND.PORT=0` rather than the actual upstream local endpoint (legal for CONNECT; clients must not
  use it to infer the target).
- **Timeout units.** Timeouts are whole seconds; `0` disables the corresponding timeout.
  Connect timeout covers the DNS wait plus all resolved-address dial attempts. An idle tunnel is
  closed silently (no SOCKS message) when expired.
- **Connection limit behavior.** Connections beyond `--max-conns` are accepted and closed
  immediately; if the client already sent bytes this may appear as a TCP reset. The process fd
  limit must be raised for large `--max-conns` values.
- **Approved-destination matching details.** `*.example.com` matches strict subdomains only;
  trailing dots are not normalized; host rules are ASCII case-insensitive without IDNA conversion;
  hostname rules trust DNS, while IP/CIDR rules filter resolved answers when the hostname itself was
  not allowed by name. CIDR matching masks host bits (e.g. `10.0.0.1/8` matches `10.0.0.0/8`).
- **No logging/metrics/graceful drain.** Only the startup line is logged. `SIGTERM`/`SIGINT` use the
  default OS process termination (the kernel reclaims sockets; there is no draining phase).
- **Portability.** Developed and tested on Linux x86_64; the code uses Blood's portable
  `std.sys.Poll`/`Net` APIs, but macOS/Windows were not exercised here.
- **Kernel zero-copy.** Blood's `std` exposes `sendfile` for files but no socket-to-socket `splice`;
  the relay is pure Blood bounded-buffer copying, which measured ~12.6–12.9 Gbps on one CPU.
