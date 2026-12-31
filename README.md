# Vena

**A lightweight, high-performance SOCKS5 CONNECT proxy written in Blood.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Version 0.1.0](https://img.shields.io/badge/version-0.1.0-blue.svg)
![Blood 0.0.28](https://img.shields.io/badge/Blood-0.0.28-7a1f1f.svg)
![RFC 1928](https://img.shields.io/badge/RFC-1928-informational.svg)
![Tested on Linux x86-64](https://img.shields.io/badge/tested%20on-Linux%20x86--64-lightgrey.svg)

Vena (Blood package and executable name `socks5`) is a from-scratch RFC 1928 SOCKS5 proxy for
TCP `CONNECT` tunnels over IPv4, IPv6, and domain names. It is written natively in
[Blood](https://github.com/anomalyco/blood) using `std.sys` networking, readiness polling,
timers, DNS, threads, and channels; the proxy uses no FFI, C libraries, or third-party packages.

It is intentionally small and single-purpose: a non-blocking event loop, asynchronous DNS
workers, bounded reusable buffers, destination allowlisting, connection limits, and
configurable timeouts.

## Performance and Comparison Snapshot

Same-machine measurements below use 1 logical CPU and loopback networking. **Vena and microsocks
were benchmarked** with this repository's native Blood load generator; the other projects are
compared by architecture and feature scope only and were **not benchmarked here**. Vena's
headline throughput comes from `bench/results.json`; the head-to-head microsocks numbers use
fixed-length sink acknowledgements so upload can be compared fairly (microsocks does not forward
TCP half-close; see [Comparison with Other SOCKS5 Servers](#comparison-with-other-socks5-servers)).

| Project | Language / License | Architecture | SOCKS5 scope | Auth and destination policy | Performance (this machine) / notes |
|---|---|---|---|---|---|
| **Vena (this repo)** | Blood / MIT | Single `Poll` event loop + 2 DNS worker threads; lazy pooled 64 KiB buffers | `CONNECT`, IPv4/IPv6/domain | No-auth only; `--allow` host/subdomain/IPv4/IPv6 CIDR + port, resolved-IP filtering, max-conns, 3 timeouts | **12.46 Gbps up / 13.11 Gbps down** (256 MiB mean); **245.8 µs** CONNECT; **1.43 KiB** RSS per idle tunnel; 440,736 B binary |
| [microsocks](https://github.com/rofl0r/microsocks) | C / MIT | Thread per client; blocking `poll` relay | `CONNECT`, IPv4/IPv6/domain | No-auth, user/pass, auth-once; client-IP whitelist only; relay `-t` timeout | **7.87 Gbps** up-fixed / **9.90 Gbps** down (same-harness 256 MiB × 5 mean); 276.6 µs CONNECT; 17.28 KiB/tunnel; **23,040 B** binary |
| [HevSocks5Server](https://github.com/heiher/hev-socks5-server) | C / MIT | Multi-worker C server; YAML config; C/Java/Kotlin APIs | `CONNECT`, `UDP ASSOCIATE`, `FWD UDP` | Multi-user auth file with live reload; per-user limits via firewall mark; bind/mark/TFO | Not benchmarked here; broader UDP + config-file feature set |
| [3proxy](https://github.com/3proxy/3proxy) | C / custom BSD-style (also Apache-2.0/GPL/LGPL) | Threaded multi-protocol proxy suite | `CONNECT`, `UDP ASSOCIATE`, `BIND` | User/pass, RADIUS, DNS/Windows auth; rich ACL by user/source/destination/time, quotas | Not benchmarked here; largest feature set (HTTP/FTP/SMTP/DNS/TLS/admin) |
| [armon/go-socks5](https://github.com/armon/go-socks5) | Go / MIT | Embeddable library; goroutine per connection | `CONNECT` | No-auth/user/pass; programmatic `Ruleset` and resolver | Not benchmarked here; library, not a standalone daemon |
| [things-go/go-socks5](https://github.com/things-go/go-socks5) | Go / MIT | Embeddable library; goroutine + buffer pools | `CONNECT`, `UDP ASSOCIATE` | No-auth/user/pass; programmatic filtering and resolver | Not benchmarked here; more features than armon's library |
| [fast-socks5](https://github.com/dizda/fast-socks5) | Rust / MIT | Async Tokio client/server library | `CONNECT` + UDP | No-auth/user/pass/custom `AuthMethod`; custom handlers/routing | Not benchmarked here; library on Tokio |
| [GOST](https://github.com/go-gost/gost) | Go / MIT | Multi-protocol tunnel/proxy platform | SOCKS5 + HTTP/TLS/WS/gRPC/SS/SNI tunnels | User/pass, TLS, routing and permission controls | Not benchmarked here; full proxy/tunnel platform |

*Feature metadata is a snapshot from GitHub on 2026-12-31; full details and the
reproducible microsocks harness are in [Performance](#performance) and
[Comparison with Other SOCKS5 Servers](#comparison-with-other-socks5-servers).*

## Table of Contents

- [Performance and Comparison Snapshot](#performance-and-comparison-snapshot)
- [Overview](#overview)
- [Features](#features)
- [Architecture](#architecture)
- [Requirements](#requirements)
- [Quick Start](#quick-start)
- [Usage](#usage)
  - [Command-Line Options](#command-line-options)
  - [Approved Destinations](#approved-destinations)
  - [Examples](#examples)
- [Configuration](#configuration)
- [Protocol Behavior](#protocol-behavior)
- [Performance](#performance)
- [Comparison with Other SOCKS5 Servers](#comparison-with-other-socks5-servers)
- [Testing](#testing)
- [Repository Structure](#repository-structure)
- [Deployment](#deployment)
- [Security Considerations](#security-considerations)
- [Known Limitations](#known-limitations)
- [Public Report](#public-report)
- [Contributing](#contributing)
- [References](#references)
- [License](#license)

## Overview

Vena accepts SOCKS5 client connections, negotiates no-authentication access, parses `CONNECT`
requests, resolves domain targets without blocking the event loop, dials the upstream host
non-blockingly, and relays bytes in both directions with TCP half-close support.

The project targets environments where a small, auditable, low-overhead SOCKS5 hop is useful:
local development, bastion/loopback forwarding, test harnesses, or trusted private networks.
It defaults to listening on `127.0.0.1:1080` and is not designed to be exposed directly to
untrusted networks without access controls and transport protection (see
[Security Considerations](#security-considerations)).

Current status: **v0.1.0**, tested on Linux x86-64 with Blood 0.0.28. See
[Public Report](#public-report) for the release summary and measured results.

## Features

### Protocol

- RFC 1928 SOCKS5 no-authentication greeting and `CONNECT` command.
- IPv4 (`ATYP=1`), domain name (`ATYP=3`), and IPv6 (`ATYP=4`) targets.
- RFC reply codes for success, general failure, policy denial, unreachable network/host,
  connection refused, timeout, unsupported command, and unsupported address type.
- Partial greeting/request reads, pipelined greeting + request + payload, and payload bytes
  arriving in the same TCP segment as the request.
- TCP half-close propagation (`shutdown(SHUT_WR)`) with the opposite direction left open.
- Explicit rejection of malformed greetings/requests, unsupported commands (`BIND`,
  `UDP ASSOCIATE`), and unsupported address types.
- IPv4 and IPv6 listeners; IPv6 listeners use `IPV6_V6ONLY`.

### Networking and performance

- Single-threaded `std.sys.Poll` event loop (epoll on Linux, kqueue on macOS, WSAPoll on
  Windows through Blood's standard library).
- Non-blocking upstream dials with `connect_start` / `connect_finish` and sequential fallback
  across multiple resolved addresses.
- Two dedicated DNS worker threads so blocking `getaddrinfo` calls do not stall the relay loop.
- Per-direction stop-and-wait relay with bounded, lazily acquired, recycled buffers:
  512-byte handshake buffers and 64 KiB relay buffers only while data is in flight.
- Lazy idle-timeout rearming; timers are managed with Blood's `TimerHeap` and
  `Poll.wait_timers`, avoiding timer-heap writes on every packet.
- Reused event batch and buffer pools; after pool warm-up, relay chunks do not allocate
  per-read/per-write buffers.
- Listener backoff on persistent accept errors (for example `EMFILE`) instead of spinning on a
  level-triggered descriptor.

### Operations and configuration

- Default loopback listener (`127.0.0.1:1080`); configurable IPv4/IPv6 listen address and port.
- Concurrent connection limit (`--max-conns`).
- Handshake, DNS+connect, and relay idle timeouts (`--handshake-timeout`, `--connect-timeout`,
  `--idle-timeout`; `0` disables).
- Approved-destination rules: wildcard, exact host, wildcard subdomain, IPv4/IPv6 CIDR, and
  optional port restrictions (`--allow`, repeatable or comma-separated).
- Fail-closed DNS filtering: when a hostname rule does not match but IP rules exist, only
  resolved addresses matching an IP rule are dialed.

### Verification and benchmarking

- 21 Blood unit tests for wire parsing, reply encoding, CLI/config parsing, and allow rules.
- 27 Python integration tests against the compiled binary covering protocol compliance,
  malformed input, failure handling, allowlists, timeouts, IPv6, concurrency, and fd cleanup.
- Native Blood load generator plus reproducible Python benchmark and microsocks comparison
  harnesses.

## Architecture

Vena runs one event-loop thread for all socket I/O and two DNS worker threads. Each accepted
client has a slot-indexed state machine with a generation-tagged poll token; stale readiness
events cannot affect a reused slot. Domain requests are sent over a bounded channel to DNS
workers, which return results through a second channel and wake the poller with a `Waker`.

```mermaid
flowchart LR
    client["SOCKS5 client"] -->|"TCP connection"| listener["Listener socket"]

    subgraph vena[Vena process]
        listener --> poll["std.sys.Poll event loop<br/>epoll / kqueue / WSAPoll"]
        poll --> handshake["Handshake state machine<br/>greeting and CONNECT request"]
        handshake --> allow["Destination allowlist<br/>host / subdomain / CIDR / port"]
        allow --> relay["Relay state machine<br/>stop-and-wait per direction"]
        relay --> upstream["Upstream TCP socket"]
        timers["TimerHeap<br/>handshake / connect / idle"] --> poll
        small["Small buffer pool<br/>512 B buffers"] <--> handshake
        big["Relay buffer pool<br/>64 KiB buffers"] <--> relay
        config["CLI configuration"] --> handshake
        req["Bounded request channel"]
        handshake -.->|"domain lookup"| req
    end

    subgraph dns[DNS worker threads x2]
        worker["std.sys.Dns / getaddrinfo"] --> resp["Response channel"]
    end

    req --> worker
    resp -.->|"Waker"| poll
    upstream --> target["Target host"]
```

### Request lifecycle

1. The listener accepts non-blocking client sockets (`accept_nonblocking`), allocates a
   connection slot, and registers the socket for readability.
2. The handshake state machine parses the greeting and selects no-auth (`0x00`), or replies
   `05 FF` and closes. It then parses a `CONNECT` request and returns an RFC reply code on
   invalid or unsupported requests.
3. Numeric targets go directly to the dial path. Domain targets are checked against hostname
   rules and, if needed, queued to a DNS worker; resolved IPs are filtered against IP rules and
   tried in order.
4. `connect_start` either connects immediately or yields a pending socket; readiness triggers
   `connect_finish`. The connect timeout covers DNS wait plus all upstream dial attempts.
5. Once connected, the proxy sends the success reply and relays bytes. A direction reads only
   into an empty buffer, then writes until drained or `EAGAIN`; the source's readability is
   disabled while data is pending, providing backpressure.
6. On EOF, buffered data is flushed and `shutdown_write` is forwarded to the peer. When both
   directions complete, descriptors are deregistered and closed, buffers are returned to their
   pools, the timer slot is cleared, and the connection slot generation is advanced on reuse.

### Implementation details

- **Tokens:** a 64-bit poll token carries a 32-bit slot, a 30-bit generation, and a side bit
  (client vs upstream). Timer events use Blood's `TIMER_TOKEN_TAG` high word and are dispatched
  separately from connection events.
- **Timers:** handshake/connect deadlines are armed once; relay idle time is checked lazily when
  the timer fires and extended from the last activity timestamp.
- **Buffer pools:** relay buffers are 65,536 bytes; retained relay buffers are capped at
  `min(2 × max-conns, 128)` (8 MiB maximum). Small 512-byte buffers are capped at
  `min(2 × max-conns + 8, 4096)` (about 2 MiB maximum).
- **DNS queue:** request channel capacity is `min(max-conns, 1024)`; a full or closed channel
  produces a SOCKS general-failure reply. DNS queue capacity and worker count are compile-time
  constants in `dns.blood` (2 workers) and `proxy.blood`.
- **Listener retry:** on a non-`WouldBlock` accept error, the listener is deregistered and
  retried after 100 ms instead of spinning.
- **Backlog:** `1024` for both IPv4 and IPv6 listeners.

## Requirements

| Requirement | Details |
|---|---|
| Compiler / toolchain | Blood **0.0.28** (`#de7e0ab5`, store vintage `#b6a0044a`) pinned for this release |
| C compiler | Clang 16+ as required by the Blood toolchain (`blood build` uses it) |
| OS / architecture | Developed and tested on Linux x86-64 (glibc). Blood's `std.sys` APIs are portable, but macOS and Windows were not tested here |
| Runtime dependencies | None beyond the OS networking/DNS stack and the built executable |
| Test / benchmark tooling | Python 3 (standard library only) for `tests/` and `bench/` scripts; Git for source checkout |

The compiled `socks5` binary is dynamically linked against glibc; build on the target OS/libc
or use a matching build environment when deploying.

## Quick Start

### Build from source

```sh
git clone https://github.com/braydos-h/vena.git
cd vena

blood check
blood lint
blood test
blood build --opt s --lto full -o socks5
```

A plain `blood build` also works. The release binary in the benchmarks is built with
`--opt s --lto full`; this size-optimized build measured equivalent throughput to `--opt 3` in
local single-core runs while reducing binary size (see [Performance](#performance)).

### Run the proxy

Start the proxy in one terminal:

```sh
./socks5 --port 1080
```

Expected startup line on stderr:

```text
socks5: listening on 127.0.0.1:1080
```

Use the proxy from another terminal:

```sh
curl --socks5-hostname 127.0.0.1:1080 https://example.com/
curl --socks5 127.0.0.1:1080 http://127.0.0.1:8080/
```

`--port 0` lets the OS choose an ephemeral port; the startup line reports the actual port.

## Usage

### Command-Line Options

```text
socks5 [options]
```

| Option | Default | Description |
|---|---|---|
| `-l, --listen ADDR` | `127.0.0.1` | Bind address: IPv4 or IPv6 literal, or `localhost` (mapped to `127.0.0.1`) |
| `-p, --port PORT` | `1080` | Bind port (`0` chooses an ephemeral port) |
| `--max-conns N` | `1024` | Concurrent connection limit, `1..1,000,000`; excess connections are accepted and immediately closed |
| `--handshake-timeout S` | `10` | Seconds from accept to completed greeting/request; `0` disables |
| `--connect-timeout S` | `10` | Seconds covering DNS wait plus all upstream connect attempts; `0` disables |
| `--idle-timeout S` | `300` | Seconds without transferred bytes on an established tunnel before closing; `0` disables |
| `--allow RULE` | unrestricted | Approved destination rule; repeatable or comma-separated |
| `-h, --help` | — | Print usage and exit |
| `--version` | — | Print version (`socks5 0.1.0`) and exit |

Both `--flag value` and `--flag=value` are accepted. Invalid options or values print an error
to stderr and exit with status `2`.

### Approved Destinations

Without `--allow`, every destination is permitted. With one or more rules, a target is
permitted only when some rule matches; if a rule has a port, the destination port must match too.

| Rule syntax | Matches |
|---|---|
| `*` | Any host or address, any port |
| `*:443` | Any host or address on port 443 only |
| `example.com`, `example.com:443` | Exact hostname (ASCII case-insensitive) |
| `*.example.com`, `*.example.com:443` | Strict subdomains of `example.com` (does not match `example.com` itself) |
| `10.0.0.0/8`, `10.1.2.3`, `10.0.0.0/8:443` | IPv4 CIDR or literal, optional port |
| `[::1]`, `[2001:db8::]/32`, `[::1]:1080` | Bracketed IPv6 literal/CIDR, optional port |

Matching rules and edge cases:

- Rules are OR-ed. If multiple `--allow` flags are given, all rules are combined; comma-separated
  values inside one flag are split into separate rules.
- Numeric requests match only `*`, IPv4, or IPv6 rules. Domain rules are not matched against
  literal IP addresses.
- For a domain request, exact/subdomain rules are tested against the requested hostname. If no
  hostname rule matches but the rule list contains IP rules, Vena resolves the domain and dials
  only resolved addresses matching an IP rule. If none match, it replies `0x02` (not allowed by
  ruleset). If the hostname itself matched a hostname rule, DNS is trusted for that name.
- Hostname matching is ASCII case-insensitive. Internationalized names must be supplied in
  punycode; no IDNA conversion is performed. A trailing dot is not stripped for matching.
- CIDR matching masks host bits by prefix length, so `10.0.0.1/8` matches the same addresses as
  `10.0.0.0/8`.
- IPv6 rules must be bracketed in the CLI (`[::1]`), including when a port is given.

### Examples

Default local proxy:

```sh
./socks5
```

IPv6 listener on an explicit port:

```sh
./socks5 --listen ::1 --port 1080
```

Restrict destinations and tune operational limits:

```sh
./socks5 \
  --listen 127.0.0.1 \
  --port 1080 \
  --max-conns 4096 \
  --handshake-timeout 5 \
  --connect-timeout 5 \
  --idle-timeout 60 \
  --allow '*.example.com:443,10.0.0.0/8,127.0.0.1:8080'
```

Ephemeral port for tests and local tooling:

```sh
./socks5 --port 0
# stderr: socks5: listening on 127.0.0.1:<assigned-port>
```

Using the proxy with `curl`:

```sh
# Resolve target hostnames on the proxy side (SOCKS5 domain request)
curl --socks5-hostname 127.0.0.1:1080 https://example.com/

# Resolve target hostnames locally (client sends IPv4/IPv6 CONNECT)
curl --socks5 127.0.0.1:1080 http://127.0.0.1:8080/
```

## Configuration

Vena has **no configuration file and reads no application environment variables**. All runtime
configuration is passed via command-line flags.

Compile-time constants that require a rebuild to change:

| Constant | Value | Location | Purpose |
|---|---|---|---|
| `RELAY_BUFFER_BYTES` | `65_536` | `proxy.blood` | Per-direction relay buffer size while data is in flight |
| `SMALL_BUFFER_BYTES` | `512` | `proxy.blood` | Handshake/pipelining buffer size per connection |
| `LISTENER_RETRY_NS` | `100_000_000` | `proxy.blood` | Delay before retrying the listener after accept errors |
| DNS worker count | `2` spawned in `run_loop` | `proxy.blood` / `dns.blood` | Dedicated blocking resolver threads |
| `DNS_QUEUE_CAPACITY` | `1024` | `dns.blood` | Upper bound for queued DNS requests |

## Protocol Behavior

### Greeting and authentication

- Client sends `VER=5`, `NMETHODS` (`1..255`), and methods.
- If `0x00` (no authentication) is offered, Vena replies `05 00` and proceeds to the request.
- If no acceptable method is offered, Vena replies `05 FF` and closes.
- Invalid version or `NMETHODS=0` closes the connection without a reply.

### Request and replies

- Request requires `VER=5`, `RSV=0`, `CMD=1` (`CONNECT`), and `ATYP` 1, 3, or 4.
- Bytes after a valid request are retained as initial client payload and forwarded after the
  tunnel is established.
- Successful `CONNECT` replies use `ATYP=1`, `BND.ADDR=0.0.0.0`, `BND.PORT=0`.

| Reply code | Meaning in Vena |
|---|---|
| `0x00` | Succeeded |
| `0x01` | General failure; also malformed request (`RSV != 0`) or invalid address (zero-length/non-UTF-8 domain) |
| `0x02` | Connection not allowed by ruleset (`--allow` denial) |
| `0x03` | Network unreachable (`ENETUNREACH`) |
| `0x04` | Host unreachable (DNS failure/invalid host/`EHOSTUNREACH`) |
| `0x05` | Connection refused (`ECONNREFUSED`) |
| `0x06` | TTL expired on connect/DNS timeout, or `ETIMEDOUT` |
| `0x07` | Command not supported (`BIND`, `UDP ASSOCIATE`, or any non-CONNECT command) |
| `0x08` | Address type not supported |

Additional behavior:

- A bad request version closes the connection. Unsupported command/address type is answered
  after the four-byte request header is available.
- A relay idle expiry, handshake timeout, or handshake flush failure closes the connection
  silently; a connect/DNS timeout sends a `0x06` failure reply when possible before closing.
- Data flows both ways concurrently; each direction has one in-flight buffer and independent
  backpressure. TCP half-close is forwarded with a write shutdown, and the tunnel closes once
  both directions have reached EOF and drained.

## Performance

Measured on Linux 7.0.0 x86-64 (glibc 2.43), **1 logical CPU**, loopback networking, Blood
0.0.28, release build `--opt s --lto full`. The load generator, target, and proxy share the
single core, so results are end-to-end single-core figures. Raw data: `bench/results.json`.
Reproduce with `python3 bench/run_bench.py --build`.

| Metric | Result |
|---|---|
| Binary size | 440,736 bytes (430.4 KiB) |
| Idle RSS / open file descriptors | 2,220 KiB / 6 |
| Upload throughput, 256 MiB × 3 | **12.46 Gbps mean** (range 11.53–13.80; aggregate 12.39) |
| Download throughput, 256 MiB × 3 | **13.11 Gbps mean** (range 12.78–13.50; aggregate 13.10) |
| Proxy CPU during transfer | 63.5% of one core upload / 61.0% download; ~440 / ~400 proxy CPU-ms per GiB |
| Peak RSS during 256 MiB transfer | 2,348 KiB |
| Parallel upload, 4 × 64 MiB streams | 11.49 Gbps aggregate (single-core contention) |
| SOCKS5 CONNECT latency, 200 sequential | **245.8 µs mean**, 240.8 median, 288.0 p95, 309.5 p99 |
| Direct TCP connect baseline | 52.2 µs mean (proxy adds ~193.6 µs for accept, greeting, request, upstream dial) |
| Tunnel echo RTT, 64 B payload, 400 samples | **49.8 µs mean**, 49.2 median, 59.5 p95, 70.1 p99 |
| 1,000 concurrent established tunnels | **178.5 ms** (5,603 tunnels/s), 0 failed |
| Peak RSS at 1,000 tunnels | 3,644 KiB (~1.43 KiB per idle tunnel over idle RSS) |
| File descriptors at 1,000 tunnels / after close | 2,006 / 6 (idle baseline) |
| 5 s mixed soak, 4 workers | 32,007 operations (~6,401 ops/s), 0 errors; fds 6 → 6; RSS 2,200 → 2,280 KiB |

Methodology notes:

- Throughput tests use the native Blood load generator (`bench/loadgen/`) so Python is not in
  the data path; upload sends 256 MiB through a local sink and download receives 256 MiB from a
  local source. SOCKS5 handshake/connect time is included in each transfer measurement.
- Latency and capacity use a selector-driven local echo target; capacity counts fully
  established tunnels that complete a 64-byte echo and remain open.
- CPU time is read from `/proc/<pid>/stat`; RSS/HWM from `/proc/<pid>/status`; descriptors from
  `/proc/<pid>/fd`.
- A build-flag sweep on the same single-core workload found `--opt s --lto full` at 440,736 B
  with comparable throughput to the larger `--opt 3 --lto full` build (674,208 B), so the
  size-optimized build is used for releases.
- A buffer-size sweep measured higher throughput with larger buffers (up to 64–128 KiB) at the
  cost of per-tunnel memory; 64 KiB was selected as the balance, with lazy release when buffers
  drain.

## Comparison with Other SOCKS5 Servers

Project metadata below is a snapshot from GitHub on 2026-12-31 (stars approximate and changing);
features are taken from each project's README/source at that time.

| Project | Language / License | Stars* | Architecture | SOCKS5 scope | Auth | Destination controls / notes |
|---|---|---|---:|---|---|---|---|
| **Vena (this repo)** | Blood / MIT | new | Single `Poll` loop + 2 DNS worker threads; pooled bounded buffers | `CONNECT` | No-auth only | `--allow` host/subdomain/IPv4/IPv6 CIDR + port; resolved-IP filtering; max-conns; handshake/connect/idle timeouts |
| [rofl0r/microsocks](https://github.com/rofl0r/microsocks) | C / MIT | ~2.3k | Thread per client, blocking `poll` relay | `CONNECT` | No-auth, user/pass, auth-once | Client-IP whitelist (`-w`); no destination allowlist; relay `-t` timeout; no half-close relay |
| [heiher/hev-socks5-server](https://github.com/heiher/hev-socks5-server) | C / MIT | ~642 | Multi-worker C server, YAML config, C/Java/Kotlin APIs | `CONNECT`, `UDP ASSOCIATE`, extended `FWD UDP` | Multi-user auth file with live reload | Per-user connection limits (via firewall mark), bind address/interface, mark, TCP fastopen, timeouts |
| [3proxy/3proxy](https://github.com/3proxy/3proxy) | C / custom BSD-style (also Apache-2.0/GPL/LGPL) | ~5.7k | Threaded multi-protocol proxy suite | `CONNECT`, `UDP ASSOCIATE`, `BIND` | User/pass, RADIUS, DNS-hostname/Windows auth | Rich ACL by user/source/destination IP/hostname/port/day/time, quotas, chaining, HTTP/FTP/SMTP/DNS/TLS/admin |
| [armon/go-socks5](https://github.com/armon/go-socks5) | Go / MIT | ~2.1k | Go library, goroutine per connection | `CONNECT` | No-auth, user/pass | Programmatic `Ruleset` filtering and custom resolver; no UDP/BIND |
| [things-go/go-socks5](https://github.com/things-go/go-socks5) | Go / MIT | ~621 | Go library, goroutine + buffer pools | `CONNECT`, `UDP ASSOCIATE` (BIND TODO) | No-auth, user/pass, optional user address limits | Programmatic filtering, custom resolver |
| [dizda/fast-socks5](https://github.com/dizda/fast-socks5) | Rust / MIT | ~631 | Async Tokio client/server library | `CONNECT` + UDP | No-auth, user/pass, custom `AuthMethod` trait | Custom server handlers/routing; library with examples |
| [go-gost/gost](https://github.com/go-gost/gost) (successor to [ginuerzh/gost](https://github.com/ginuerzh/gost)) | Go / MIT | ~8.1k active (~18.3k old repo) | Multi-protocol tunnel/proxy platform | SOCKS5 plus HTTP/HTTPS/SS/SNI/TLS/WS/gRPC tunnels | User/pass, TLS, routing/permission controls | Routing/bypass rules, load balancing, multi-level chains, DNS/TUN features |

Dante (C, long-standing SOCKS server/client distributed from inet.no rather than a primary
GitHub repository) is another mature reference point, but its daemon/config footprint is closer
to 3proxy than to Vena.

### Head-to-head: Vena vs microsocks

Measured on the same 1-CPU machine with the same native Blood load generator, local echo
target, and Python client. Upload uses fixed-length sink acknowledgements so proxies that do not
forward TCP half-close can be compared fairly. Raw data: `bench/comparison.json`.

| Metric | Vena (Blood) | microsocks (C) |
|---|---|---|
| Build | Blood 0.0.28 `--opt s --lto full` | `cc -O2 -pthread -std=c99 ...` + `strip` |
| Binary size (dynamic) | 440,736 B (430 KiB) | **23,040 B (22.5 KiB)** |
| Idle RSS / fds | 2,220 KiB / 6 | **2,028 KiB / 4** |
| Upload, 256 MiB × 5 (fixed ack) | **12.79 Gbps mean** (10.50–14.10) | 7.87 Gbps mean (7.04–8.79) |
| Download, 256 MiB × 5 | **12.29 Gbps mean** (11.82–13.06) | 9.90 Gbps mean (9.10–10.42) |
| CONNECT latency, 200 attempts | **260.3 µs mean**, 252.5 median, 304.6 p95 | 276.6 µs mean, 275.8 median, 346.1 p95 |
| Echo RTT, 64 B, 400 samples | 50.9 µs mean, 50.1 median, 64.5 p95 | 52.6 µs mean, **42.1 median**, 65.3 p95 |
| 1,000 concurrent tunnels | **185.4 ms** (5,394/s), peak RSS **3,648 KiB** | 219.2 ms (4,561/s), peak RSS 19,228 KiB |
| Memory per idle tunnel over idle | **1.43 KiB** | 17.28 KiB |
| RSS after closing 1,000 tunnels | **3,720 KiB** | 15,228 KiB |
| Destination allowlist / half-close / configurable timeouts | **Yes / Yes / Yes** | No / No / relay `-t` only |
| User/password authentication | No | **Yes** (plus auth-once) |
| UDP / BIND | No | No |

Summary: Vena has higher measured single-stream throughput and lower per-tunnel memory, plus
destination allowlisting, async DNS, explicit timeouts, and half-close forwarding. Microsocks
has a much smaller binary, slightly lower idle RSS, slightly lower median echo RTT, and
built-in user/password authentication that Vena does not implement. Both are single-purpose TCP
`CONNECT` proxies without UDP/BIND support.

Reproduce the comparison:

```sh
git clone --depth 1 https://github.com/rofl0r/microsocks /tmp/microsocks
(cd /tmp/microsocks && cc -O2 -pthread -std=c99 sockssrv.c server.c sblist.c sblist_delete.c -lpthread -o microsocks && strip microsocks)
python3 bench/compare_proxies.py --build --microsocks /tmp/microsocks/microsocks
```

## Testing

```sh
# Blood typecheck and lint (no files are modified by these commands)
blood check
blood lint

# Unit tests: protocol parsing, reply encoding, CLI/rules
blood test

# Integration/compliance/failure/cleanup tests against the compiled binary
python3 tests/test_proxy.py
```

Validation status for this revision:

| Check | Result |
|---|---|
| `blood check` | pass |
| `blood lint` | 0 findings |
| `blood test --all-reaching` | 21/21 tests passed |
| `python3 tests/test_proxy.py` | 27/27 tests passed |
| Benchmark smoke run | completed, 0 errors, no fd leak |

What the test suites cover:

- **Blood unit tests (`protocol_tests.blood`, `config_tests.blood`):** greeting/request parsing
  at every byte boundary, malformed versions/reserved fields/commands/address types, non-UTF-8
  domains, reply encodings, errno-to-reply mapping, defaults, every CLI option form, invalid
  values, host/suffix/CIDR/port rules, IPv6 rules, and wildcard/zero-prefix matching.
- **Python integration tests (`tests/test_proxy.py`):** IPv4/domain/IPv6 `CONNECT`, IPv6
  listener, fragmented handshakes, pipelined greeting + request + payload, no-acceptable-auth
  rejection, bad version/zero methods, unsupported commands/ATYP, malformed requests,
  mid-handshake disconnects, connection refused, DNS failure, allowlist enforcement and
  resolved-IP filtering, IPv6 allow rules, half-close, target-sends-then-closes, connection
  limit, handshake/idle/connect timeouts and `0` disabling, concurrent full-duplex tunnels,
  default localhost binding, and fd cleanup after mixed traffic.

Individual tests can be run with `blood test protocol_tests.blood` or
`python3 tests/test_proxy.py ProxyTests.test_ipv4_connect_echo`. The repository has no CI
workflow; validation is performed by running the commands above locally.

## Repository Structure

```text
.
├── main.blood              # CLI entry point and --help/--version handling
├── config.blood            # Argument parsing, allowlist parser and matcher
├── protocol.blood          # RFC 1928 greeting/request parsing and reply encoders
├── proxy.blood             # Event loop, connection state machine, relay, timers, pools
├── dns.blood               # DNS worker loop and request/response channel protocol
├── protocol_tests.blood    # Blood unit tests for protocol parsing/replies
├── config_tests.blood      # Blood unit tests for CLI and allowlist rules
├── package.blood           # Blood package manifest (entry: socks5.main)
├── tests/
│   └── test_proxy.py       # Python integration/compliance test suite
├── bench/
│   ├── run_bench.py        # Throughput, latency, capacity, memory, soak benchmark suite
│   ├── compare_proxies.py  # Head-to-head harness (Vena vs microsocks)
│   ├── results.json        # Latest Vena benchmark results
│   ├── comparison.json     # Latest Vena vs microsocks comparison results
│   └── loadgen/            # Native Blood load generator/sink/source package
│       ├── main.blood
│       └── package.blood
├── README.md
├── LICENSE                 # MIT
└── AGENTS.md               # Blood package tooling note
```

Build artifacts `/socks5` and `bench/loadgen/loadgen` are ignored by Git and generated by the
build commands.

## Deployment

Vena is a foreground process that logs only a startup line to stderr and exits nonzero on
startup failure or a fatal poller error. There is no built-in daemonization, installer,
container image, or service unit in this repository. Build the binary for the target OS/libc
and run it under your process supervisor.

Example minimal systemd unit (review paths, user, and restrictions for your host):

```ini
[Unit]
Description=Vena SOCKS5 proxy
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=vena
ExecStart=/usr/local/bin/socks5 --listen 127.0.0.1 --port 1080 --max-conns 4096 --allow '*.example.com:443,10.0.0.0/8'
Restart=on-failure
RestartSec=2
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true

[Install]
WantedBy=multi-user.target
```

Operational notes:

- Raise the process file-descriptor limit (`LimitNOFILE=`) above roughly `2 × max-conns + 16`
  when increasing `--max-conns`.
- Keep the listener on loopback or behind a firewall/VPN. Vena does not provide authentication
  or encryption.
- There is no graceful drain phase on `SIGTERM`/`SIGINT`; the process terminates and the kernel
  closes sockets. Restart behavior should account for dropped in-flight tunnels.

## Security Considerations

- **No authentication and no transport encryption.** Anyone who can connect to the listener can
  use the proxy to reach any destination allowed by the rules. The default `127.0.0.1` binding
  and `--allow` rules are the intended controls. Do not expose the listener directly to the
  public internet.
- **Destination policy is not a sandbox.** Hostname rules trust DNS resolution for that name; if
  stricter control is required, use IP/CIDR rules, which filter resolved answers for domains not
  matched by name.
- **DNS behavior.** Resolution runs in two blocking `getaddrinfo` workers. Client-visible waits
  are bounded by `--connect-timeout`, but in-flight OS resolver calls cannot be cancelled and
  occupy the worker until they return. Queue capacity is bounded; a full queue returns a general
  failure.
- **Resource limits.** Use `--max-conns`, timeouts, and OS fd limits to bound resource use.
  Connections over `--max-conns` are accepted and closed immediately (which may look like a TCP
  reset if the client has already sent data).
- **No traffic logging or inspection.** Vena does not log destinations or payloads; it is a
  raw TCP relay. Ensure any regulatory or privacy requirements for your deployment are handled
  outside the proxy.
- **Compiler/toolchain currency.** Blood 0.0.28 is a pinned pre-1.0 toolchain; review compiler
  and standard-library changes when upgrading. This repository pins the known-working version
  used for the tests and benchmarks.

## Known Limitations

- **TCP `CONNECT` only.** `BIND` and `UDP ASSOCIATE` are rejected with reply `0x07`.
- **No authentication.** Only the no-auth method (`0x00`) is accepted; all other methods result
  in `05 FF`. User/password (RFC 1929) is not implemented.
- **Single-threaded relay loop.** One process uses one CPU core for socket I/O. There is no
  `SO_REUSEPORT` multi-reactor mode; run separate processes on separate listeners if needed.
- **DNS worker model.** Two fixed worker threads call the OS resolver (`getaddrinfo`); blocking
  lookups cannot be cancelled, and late results after timeout are discarded.
- **Reply address.** Successful `CONNECT` replies always advertise `ATYP=1`,
  `BND.ADDR=0.0.0.0`, `BND.PORT=0` rather than the actual upstream local endpoint.
- **Timeout units.** Timeouts are whole seconds; `0` disables the corresponding timeout.
  Connect timeout spans DNS wait plus all resolved-address dial attempts.
- **Allowlist matching details.** `*.example.com` matches strict subdomains only; trailing dots
  are not normalized; rules are ASCII case-insensitive without IDNA conversion; hostname rules
  trust DNS.
- **No logging, metrics, config file, environment variable configuration, or graceful drain.**
  Only the startup line is printed to stderr; termination uses default signal behavior.
- **Platform coverage.** Linux x86-64 is the only tested platform. The code uses Blood's
  portable `std.sys` interfaces, but macOS/Windows were not exercised.
- **Kernel zero-copy.** Blood's standard library exposes `sendfile` for files but no
  socket-to-socket `splice`; relay uses bounded userspace buffers.

## Public Report

| | |
|---|---|
| **Project** | Vena — Blood-native SOCKS5 CONNECT proxy |
| **Version** | 0.1.0 (report date: 2026-12-31) |
| **License** | MIT |
| **Repository** | [github.com/braydos-h/vena](https://github.com/braydos-h/vena) (`main` branch) |
| **Toolchain pin** | Blood 0.0.28 (`#de7e0ab5`, store vintage `#b6a0044a`) |

**Executive summary.** Vena is a complete, working SOCKS5 TCP `CONNECT` proxy written natively
in Blood. It implements RFC 1928 no-auth `CONNECT` for IPv4, IPv6, and domains; an event-driven
`std.sys.Poll` loop with non-blocking dials; asynchronous DNS worker threads; bounded reusable
buffers; destination allowlisting; connection limits; and configurable handshake/connect/idle
timeouts. It passes 21 Blood unit tests and 27 integration tests with clean `blood check` and
`blood lint`.

**Measured highlights** (1 logical CPU, Linux x86-64 loopback; full tables in
[Performance](#performance) and raw `bench/results.json`):

- 12.46 Gbps mean upload and 13.11 Gbps mean download on 256 MiB transfers; ~400–440 proxy
  CPU-ms per GiB; 2,348 KiB peak RSS during transfer.
- 245.8 µs mean SOCKS5 `CONNECT` latency; 49.8 µs mean 64-byte tunnel echo RTT.
- 1,000 concurrent tunnels established in 178.5 ms with 0 failures, 1.43 KiB RSS per idle
  tunnel, and descriptor count returning to the 6-fd idle baseline after close.
- 5-second mixed soak: 32,007 operations, 0 errors, no fd leak.
- Release binary: 440,736 bytes (`--opt s --lto full`).

**Competitive position.** Against microsocks on the same machine, Vena measured higher upload and
download throughput, lower per-tunnel memory, and lower peak RSS at 1,000 tunnels, while
microsocks has a 23 KB binary, lower idle RSS, and user/password authentication. Compared with
HevSocks5Server, 3proxy, go-socks5, fast-socks5, and GOST, Vena is deliberately narrower:
single-purpose CONNECT-only TCP proxying rather than a multi-protocol platform or embeddable
library (see [Comparison with Other SOCKS5 Servers](#comparison-with-other-socks5-servers)).

**Risks and status.** Vena has no authentication or encryption and should be restricted to
trusted networks/loopback with firewall and `--allow` controls. UDP/BIND, auth, graceful drain,
and multi-core relay reactors are not implemented. Release status: **0.1.0 — implementation,
tests, benchmarks, and comparisons complete**; source is published on `main`, with raw measured
results in `bench/results.json` and `bench/comparison.json`.

## Contributing

Contributions are welcome. This repository does not yet have a separate `CONTRIBUTING.md`; use
the workflow below:

1. Open an issue or start a discussion for significant changes, especially changes to protocol
   behavior, configuration flags, or public formats.
2. Create a topic branch from `main`.
3. Keep changes focused and consistent with the existing Blood style and architecture. Avoid
   adding FFI or third-party dependencies without prior discussion.
4. Add or update tests for behavior changes. Update `README.md` and benchmark results when
   user-visible behavior, configuration, or performance claims change.
5. Run the full validation set before opening a pull request:

   ```sh
   blood check
   blood lint
   blood test
   python3 tests/test_proxy.py
   ```

6. Commit with a clear message and open a pull request describing the change, testing performed,
   and any known limitations or follow-ups.

Please do not include secrets, private keys, real user data, or network captures with sensitive
payloads in issues, tests, or benchmark artifacts.

## References

- [RFC 1928 — SOCKS Protocol Version 5](https://www.rfc-editor.org/rfc/rfc1928.html)
- [Blood programming language](https://github.com/anomalyco/blood)
- [Vena repository](https://github.com/braydos-h/vena)
- [microsocks](https://github.com/rofl0r/microsocks) (comparison benchmark)

## License

MIT License. See [LICENSE](LICENSE) for the full text.

Copyright (c) 2026 socks5 contributors.
