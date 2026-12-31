# Vena

**A lightweight, high-performance SOCKS5 CONNECT proxy written in Blood.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Version 0.1.0](https://img.shields.io/badge/version-0.1.0-blue.svg)
![Blood 0.0.28](https://img.shields.io/badge/Blood-0.0.28-7a1f1f.svg)
![RFC 1928](https://img.shields.io/badge/RFC-1928-informational.svg)
![Tested on Linux x86-64](https://img.shields.io/badge/tested%20on-Linux%20x86--64-lightgrey.svg)
  <a href="https://opencode.ai"><picture><source media="(prefers-color-scheme: dark)" srcset="https://opencode.ai/brand/badges/opencode-built-with-g-dark-20.svg"><img alt="Built with OpenCode" src="https://opencode.ai/brand/badges/opencode-built-with-g-light-20.svg" height="20" /></picture></a>
<img width="2172" height="724" alt="image" src="https://github.com/user-attachments/assets/4c6403f3-3482-4d16-9266-1a91e5b74aba" />

Vena (Blood package and executable name `socks5`) is a from-scratch RFC 1928 SOCKS5 proxy for
TCP `CONNECT` tunnels over IPv4, IPv6, and domain names. It is written natively in
[Blood](https://github.com/anomalyco/blood) using `std.sys` networking, readiness polling,
timers, DNS, threads, and channels. On Linux it uses a small target-gated libc FFI seam for
`splice(2)` zero-copy relay through one shared pipe, with the original portable buffered relay
as an automatic fallback; it adds no third-party packages or libraries.

It is intentionally small and single-purpose: a non-blocking event loop, asynchronous DNS
workers, bounded reusable buffers, Linux zero-copy splice for sustained transfers, destination
allowlisting, connection limits, and configurable timeouts.

## Quick Start

### Download a prebuilt executable

Prebuilt Linux x86-64 executables are attached to each
[GitHub release](https://github.com/braydos-h/vena/releases):

```sh
VERSION=v0.1.0
curl -fLO "https://github.com/braydos-h/vena/releases/download/${VERSION}/socks5-${VERSION}-linux-x86_64"
curl -fLO "https://github.com/braydos-h/vena/releases/download/${VERSION}/socks5-${VERSION}-linux-x86_64.sha256"
sha256sum -c "socks5-${VERSION}-linux-x86_64.sha256"
chmod +x "socks5-${VERSION}-linux-x86_64"
mv "socks5-${VERSION}-linux-x86_64" socks5
./socks5 --version
```

### Build from source

```sh
git clone https://github.com/braydos-h/vena.git
cd vena

blood check
blood lint
blood test
blood build --opt s --lto full -o socks5
```

A plain `blood build` also works. Release builds use `--opt s --lto full`; this size-optimized
build matched `--opt 3 --lto full` throughput while reducing binary size by ~35% (448,928 B vs
686,496 B in the compiler sweep; see [Performance](#performance) and `PERFORMANCE.md`). Build
the benchmark load generator with `cd bench/loadgen && blood build --opt 3 --lto full -o loadgen`.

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

With authentication enabled (`./socks5 --auth alice:secret`):

```sh
curl --proxy-user alice:secret --socks5-hostname 127.0.0.1:1080 https://example.com/
```

`--port 0` lets the OS choose an ephemeral port; the startup line reports the actual port.

To verify a checkout end to end:

```sh
blood check && blood lint && blood test && python3 tests/test_proxy.py
python3 bench/run_bench.py --proxy socks5 --size-mb 64 --runs 1 --latency-iters 100 --skip-soak
```

## Performance and Feature Comparison

Measured with the same harness on 1 logical vCPU, Linux x86-64 loopback: 256 MiB transfers × 5 runs
with deterministic full-payload verification, no-auth benchmark configuration, 1,000
concurrent-tunnel capacity test. Raw data: `bench/server_benchmarks.json`.

| Project | Language / License | Throughput (up / down) | **Download CPU cost** | CONNECT latency | RSS / tunnel | Binary | Core (CONNECT, IPv4/6, DNS) | UDP | Auth | Dest. ACL |
|---|---|---|---:|---:|---:|---:|:---:|:---:|:---:|:---:|
| **Vena** | Blood / MIT | 15.91 / 16.53 Gbps | **143.4 ms/GiB** | **257.8 µs** (median 244.8) | **1.94 KiB** | 449 KB | ✅ | ❌ | ✅ | ✅ |
| [microsocks](https://github.com/rofl0r/microsocks) | C / MIT | 8.54 / 8.89 Gbps | 717.8 ms/GiB | 272.4 µs | 17.28 KiB | **23 KB** | ✅ | ❌ | ✅ | ❌ |
| [HevSocks5Server](https://github.com/heiher/hev-socks5-server) | C / MIT | 14.93 / 15.04 Gbps | 194.7 ms/GiB | 300.7 µs | 4.30 KiB | 191 KB | ✅ | ✅ | ✅ | ❌ |
| [3proxy](https://github.com/3proxy/3proxy) | C / BSD-style | 11.07 / 12.75 Gbps | 400.0 ms/GiB | 322.7 µs | 19.47 KiB | 384 KB | ✅ | ✅ | ✅ | ✅ |
| [armon/go-socks5](https://github.com/armon/go-socks5) | Go / MIT | 16.99 / 17.10 Gbps | **122.3 ms/GiB** | 317.4 µs | 24.53 KiB | 2.46 MB | ✅ | ❌ | ✅ | ✅ (API) |
| [things-go/go-socks5](https://github.com/things-go/go-socks5) | Go / MIT | **16.29 / 16.94 Gbps** | 125.8 ms/GiB | 319.6 µs | 26.94 KiB | 3.39 MB | ✅ | ✅ | ✅ | ✅ (API) |
| [fast-socks5](https://github.com/dizda/fast-socks5) | Rust / MIT | 7.19 / 7.90 Gbps | 859.5 ms/GiB | 272.4 µs | 20.64 KiB | 3.23 MB | ✅ | ✅ | ✅ | ✅ (API) |
| [GOST](https://github.com/go-gost/gost) | Go / MIT | 8.99 / 8.45 Gbps | 724.1 ms/GiB | 492.4 µs | 49.80 KiB | 49.9 MB | ✅ | ✅ | ✅ | ✅ |

✅ supported · ❌ not supported · Auth = RFC 1929 username/password auth · Dest. ACL = destination allow/deny policy (API = programmatic hook).

All rows: 256 MiB × 5 runs, same harness with full-payload verification, auth disabled,
1,000-tunnel capacity test (`bench/server_benchmarks.json`). Upload uses fixed-length sink
acknowledgements. **Download CPU cost** is proxy CPU time per GiB of downloaded payload measured
by the same per-process snapshot method for every proxy (summed thread `schedstat` with process
CPU-tick fallback). Go/Rust rows use minimal wrappers/upstream examples; binary sizes include
them. Vena's separate 7-run before/after run is in `bench/results-before.json`,
`bench/results-after.json`, and `bench/results.json` (16.44 / 16.45 Gbps mean and 145.3 ms/GiB
download CPU cost on that run). Single-core results vary by roughly 5–10% run to run on this
virtualized host; compare rows within the same harness run.

**Performance highlight:** Vena's optimized download relay costs **143.4 proxy CPU-ms per GiB**
in the cross-server benchmark (145.3 ms/GiB in the 7-run before/after run), down from
**479.5 ms/GiB** baseline (**-70%**) while using only **27.8% of one core** at **16.53 Gbps**.

## Table of Contents

- [Quick Start](#quick-start)
- [Performance and Feature Comparison](#performance-and-feature-comparison)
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
- [Performance Engineering Report](PERFORMANCE.md)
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

Vena accepts SOCKS5 client connections, negotiates no-auth or RFC 1929 username/password
authentication, parses `CONNECT` requests, resolves domain targets without blocking the event
loop, dials the upstream host non-blockingly, and relays bytes in both directions with TCP
half-close support.

The project targets environments where a small, auditable, low-overhead SOCKS5 hop is useful:
local development, bastion/loopback forwarding, test harnesses, or trusted private networks.
It defaults to listening on `127.0.0.1:1080` and is not designed to be exposed directly to
untrusted networks without access controls and transport protection (see
[Security Considerations](#security-considerations)).

Current status: **v0.1.0**, tested on Linux x86-64 with Blood 0.0.28. See
[Public Report](#public-report) for the release summary and measured results.

## Features

- ✅ RFC 1928 `CONNECT` for IPv4, IPv6, and domain names
- ✅ Optional RFC 1929 username/password authentication (`--auth USER:PASS`, repeatable)
- ✅ Partial reads/writes, pipelined requests and payloads, TCP half-close forwarding
- ✅ Malformed input rejection with RFC reply codes; `BIND`/UDP rejected with `0x07`
- ✅ Default `127.0.0.1:1080`; IPv4 and IPv6 listeners (`IPV6_V6ONLY` on IPv6)
- ✅ Single `std.sys.Poll` event loop; non-blocking dials with multi-address fallback
- ✅ Two DNS worker threads; blocking `getaddrinfo` never stalls the relay loop
- ✅ `--max-conns`, handshake/connect/idle timeouts, destination allowlist (`--allow`)
- ✅ Linux `splice(2)` zero-copy relay through one shared 256 KiB pipe for sustained transfers, with automatic portable buffered fallback and a 1 MiB promotion threshold
- ✅ Bounded lazy-pooled buffers: 640 B handshake, 64 KiB portable/backpressure fallback, 8 MiB retained relay-buffer cap
- ✅ Generation-tagged poll tokens, listener error backoff, full fd/timer/buffer cleanup
- ✅ 26 Blood unit tests + 37 Python integration tests; native Blood load generator with full-payload verification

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
        poll --> handshake["Handshake state machine<br/>greeting, auth, CONNECT request"]
        handshake --> allow["Destination allowlist<br/>host / subdomain / CIDR / port"]
        allow --> relay["Relay state machine<br/>buffered + Linux splice hybrid"]
        relay --> upstream["Upstream TCP socket"]
        relay <-.-> pipe["Shared 256 KiB splice pipe<br/>Linux zero-copy (runtime probed)"]
        timers["TimerHeap<br/>handshake / connect / idle"] --> poll
        small["Small buffer pool<br/>640 B buffers"] <--> handshake
        big["Relay buffer pool<br/>64 KiB fallback, 8 MiB cap"] <--> relay
        config["CLI config + credentials"] --> handshake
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
2. The handshake state machine parses the greeting and selects no-auth (`0x00`) when no
   credentials are configured, or RFC 1929 username/password (`0x02`) when `--auth` is present;
   otherwise it replies `05 FF` and closes. After optional auth sub-negotiation it parses a
   `CONNECT` request and returns an RFC reply code on invalid or unsupported requests.
3. Numeric targets go directly to the dial path. Domain targets are checked against hostname
   rules and, if needed, queued to a DNS worker; resolved IPs are filtered against IP rules and
   tried in order.
4. `connect_start` either connects immediately or yields a pending socket; readiness triggers
   `connect_finish`. The connect timeout covers DNS wait plus all upstream dial attempts.
5. Once connected, the proxy sends the success reply and relays bytes. Short/interactive
   transfers use the buffered path: a direction reads only into an empty buffer, then writes
   until drained or `EAGAIN`; the source's readability is disabled while data is pending,
   providing backpressure. On Linux, once a tunnel has relayed 1 MiB it is promoted to
   `splice(2)` through one shared 256 KiB pipe (`socket -> pipe -> socket` in kernel space);
   an unaccepted pipe tail is drained into the bounded fallback buffer on backpressure, and
   the original buffered path is used automatically if splice is unavailable.
6. On EOF, buffered data is flushed and `shutdown_write` is forwarded to the peer. When both
   directions complete, descriptors are deregistered and closed, buffers are returned to their
   pools, the timer slot is cleared, and the connection slot generation is advanced on reuse.

### Implementation details

- **Tokens:** a 64-bit poll token carries a 32-bit slot, a 30-bit generation, and a side bit
  (client vs upstream). Timer events use Blood's `TIMER_TOKEN_TAG` high word and are dispatched
  separately from connection events.
- **Timers:** handshake/connect deadlines are armed once; relay idle time is checked lazily when
  the timer fires and extended from the last activity timestamp.
- **Zero-copy relay:** Linux `splice(2)` is probed once at startup (`pipe2` + one-byte
  `splice` round trip) and configured with a 256 KiB pipe size when available. One shared pipe
  pair is reused by all tunnels because the event loop is single-threaded. Source sockets are
  filled into the pipe in a loop and the pipe is drained to the destination socket in a loop;
  `EAGAIN` on the destination drains the unaccepted tail into the connection's bounded
  `in_data`/`out_data` fallback buffer and preserves normal backpressure/half-close behavior.
  `SIGPIPE` is ignored on Linux when splice is initialized (splice has no per-call
  `MSG_NOSIGNAL`); closed peers fail with `EPIPE`. Probe failure or `ENOSYS`/`EINVAL` selects
  the unchanged portable buffered path.
- **Buffer pools:** portable/fallback relay buffers are 65,536 bytes (splice backpressure can
  grow one up to the 256 KiB pipe capacity); retained relay capacity is capped at 8 MiB via
  `RELAY_POOL_MAX_BYTES` and `min(2 × max-conns, 128)` entries. Small 640-byte buffers (enough
  for the maximum 513-byte RFC 1929 auth request) are capped at `min(2 × max-conns + 8, 4096)`
  (about 2.5 MiB maximum).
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
| Runtime dependencies | None beyond glibc and the OS networking/DNS stack; no third-party libraries (Linux uses target-gated libc FFI symbols for `splice` and fallback) |
| Test / benchmark tooling | Python 3 (standard library only) for `tests/` and `bench/` scripts; native Blood load generator under `bench/loadgen/`; Git for source checkout |

The compiled `socks5` binary is dynamically linked against glibc; build on the target OS/libc
or use a matching build environment when deploying.

## Usage

### Command-Line Options

```text
socks5 [options]
```

| Option | Default | Description |
|---|---|---|
| `-l, --listen ADDR` | `127.0.0.1` | Bind address: IPv4 or IPv6 literal, or `localhost` (mapped to `127.0.0.1`) |
| `-p, --port PORT` | `1080` | Bind port (`0` chooses an ephemeral port) |
| `--auth USER:PASS` | disabled | Require RFC 1929 username/password authentication; repeatable. Enables auth and disables no-auth. User/password each 1–255 bytes; split at first `:`. |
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

Username/password authentication (multiple accounts allowed):

```sh
./socks5 --auth 'alice:secret' --auth 'bob:another-pass' --allow '*.example.com:443'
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

# With --auth enabled, supply --proxy-user USER:PASS (or -U USER:PASS)
curl --proxy-user alice:secret --socks5-hostname 127.0.0.1:1080 https://example.com/
```

## Configuration

Vena has **no configuration file and reads no application environment variables**. All runtime
configuration is passed via command-line flags.

Compile-time constants that require a rebuild to change:

| Constant | Value | Location | Purpose |
|---|---|---|---|
| `RELAY_BUFFER_BYTES` | `65_536` | `proxy.blood` | Portable buffered relay / splice backpressure fallback size per direction |
| `RELAY_POOL_MAX_BYTES` | `8_388_608` | `proxy.blood` | Maximum retained relay-buffer pool capacity |
| `SPLICE_PIPE_BYTES` | `262_144` | `splice.blood` | Shared Linux splice pipe capacity (when kernel permits) |
| `SPLICE_SWITCH_BYTES` | `1_048_576` | `proxy.blood` | Bytes relayed before a tunnel is promoted from buffered to splice |
| `SMALL_BUFFER_BYTES` | `640` | `proxy.blood` | Handshake/auth/pipelining buffer size per connection |
| `LISTENER_RETRY_NS` | `100_000_000` | `proxy.blood` | Delay before retrying the listener after accept errors |
| DNS worker count | `2` spawned in `run_loop` | `proxy.blood` / `dns.blood` | Dedicated blocking resolver threads |
| `DNS_QUEUE_CAPACITY` | `1024` | `dns.blood` | Upper bound for queued DNS requests |

## Protocol Behavior

### Greeting and authentication

- Client sends `VER=5`, `NMETHODS` (`1..255`), and offered methods.
- **Default (no `--auth`):** if `0x00` (no authentication) is offered, Vena replies `05 00` and
  proceeds to the request.
- **Auth enabled (`--auth USER:PASS`):** no-auth is disabled; if `0x02` (username/password) is
  offered, Vena replies `05 02` and enters RFC 1929 sub-negotiation. Otherwise it replies
  `05 FF` and closes.
- Invalid greeting version or `NMETHODS=0` closes the connection without a reply.
- **RFC 1929 exchange (when auth is enabled):** client sends
  `VER=1, ULEN, UNAME, PLEN, PASSWD` (`ULEN`/`PLEN` are `1..255`, UTF-8 fields). Vena compares
  the username and password against all configured `--auth` accounts without early exit and
  replies `01 00` on success or `01 01` on mismatch/malformed input; failure closes the
  connection. Auth must complete before a `CONNECT` request is accepted.
- Username/password fields are sent in cleartext by RFC 1929; Vena does not encrypt them.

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

Measured on Linux 7.0.0-14-generic x86-64 (glibc 2.43), **1 logical vCPU**, loopback networking,
Blood 0.0.28, release build `--opt s --lto full`. The load generator client, target, and proxy
share the single core, so results are end-to-end single-core figures. Full profiling evidence,
compiler/buffer/splice sweeps, rejected experiments, and remaining bottlenecks are in
[PERFORMANCE.md](PERFORMANCE.md). Raw data: `bench/results-before.json`,
`bench/results-after.json`, and `bench/results.json`.

Reproduce the baseline/optimized comparison:

```sh
(cd bench/loadgen && blood build --opt 3 --lto full -o loadgen)
python3 bench/run_bench.py --proxy /path/to/baseline/socks5 --label baseline \
  --size-mb 256 --runs 7 --direct-runs 7 --latency-iters 1000 \
  --conns 1000 --capacity-runs 3 --parallel-streams 4 --parallel-runs 5 \
  --soak-seconds 5 --json bench/results-before.json
python3 bench/run_bench.py --proxy socks5 --label optimized \
  --size-mb 256 --runs 7 --direct-runs 7 --latency-iters 1000 \
  --conns 1000 --capacity-runs 3 --parallel-streams 4 --parallel-runs 5 \
  --soak-seconds 5 --json bench/results-after.json
```

### Optimized build results (7-run before/after harness)

| Metric | Baseline (commit `71a9097`) | Optimized (splice hybrid, `e303a2a`) | Change |
|---|---:|---:|---:|
| Binary size | 444,832 B (434.4 KiB) | 448,928 B (438.4 KiB) | +4,096 B |
| Idle RSS / open file descriptors | 2,208 KiB / 6 | 2,228 KiB / 8 | +20 KiB / +2 pipe fds |
| Upload throughput, 256 MiB × 7 | 12.121 Gbps mean (12.144 median) | **16.439 Gbps mean (16.402 median)** | **+35.6%** |
| Download throughput, 256 MiB × 7 | 11.841 Gbps mean (11.846 median) | **16.452 Gbps mean (16.599 median)** | **+38.9%** |
| Proxy CPU during transfer | 66.35% / 65.92% of one core | **28.13% / 27.81% of one core** | ~2.4× lower |
| **Download proxy CPU cost** | 479.5 ms/GiB | **145.3 ms/GiB** | **-69.7%** |
| Upload proxy CPU cost | 472.8 ms/GiB | **147.1 ms/GiB** | -68.9% |
| Estimated proxy cycles/byte | 1.501 / 1.522 | **0.467 / 0.461** | ~3.2–3.3× lower |
| Direct TCP baseline (no proxy) | 37.236 / 32.215 Gbps | 33.176 / 30.969 Gbps | same binary/harness; host variance |
| Parallel 4 × 64 MiB upload / download | 9.370 / 9.800 Gbps | **13.578 / 13.913 Gbps** | **+44.9% / +42.0%** |
| Peak RSS during 256 MiB transfer | 2,352 KiB | 2,744 KiB | bounded 8 MiB pool |
| SOCKS5 CONNECT latency, 1,000 sequential | 242.8 µs mean, 237.6 median, 292.2 p95, 344.5 p99 | 254.8 µs mean, 246.4 median, 313.5 p95, 343.3 p99 | unchanged within host noise |
| Direct TCP connect baseline | 59.7 µs mean | 62.1 µs mean | hardware baseline |
| Tunnel echo RTT, 64 B, 2,000 samples | 49.46 µs mean, 48.65 median, 76.62 p99 | 48.99 µs mean, 48.57 median, 68.19 p99 | unchanged |
| 1,000 concurrent established tunnels | 174.8 ms (5,736/s), 0 failed | 180.0 ms (5,561/s), 0 failed | similar, within noise |
| Memory per idle tunnel over idle | 1.94 KiB | **1.95 KiB** | unchanged |
| Peak RSS at 1,000 tunnels | 4,168 KiB | 4,168 KiB | unchanged |
| File descriptors at 1,000 tunnels / after close | 2,006 / 6 | 2,008 / 8 | +2 pipe fds; no leak |
| 5 s mixed soak, 4 workers | 32,517 ops, 0 errors, no fd leak | 31,287 ops, 0 errors, no fd leak | stable |
| Transfer integrity | all verified | all verified | 100% of runs |
Methodology notes:

- The native Blood load generator (`bench/loadgen/`) runs outside Python and verifies every
  received byte against a deterministic per-chunk pattern; upload uses fixed-length sink
  acknowledgements and download uses a fixed-length source, so both proxies/transfers and
  direct baselines are checked end-to-end.
- Connection establishment (`connect_ns`: TCP connect + SOCKS5 greeting/request/upstream dial)
  is measured separately from sustained transfer (`transfer_ns`); throughput uses only
  `transfer_ns`.
- Parallel runs use a sync barrier deadline after all tunnels are established and report the
  shared window `max(end_ns) - min(start_ns)` across streams.
- Latency and capacity use a selector-driven local echo target; capacity counts fully
  established tunnels that complete a 64-byte echo and remain open.
- CPU time is summed per-thread nanosecond runtime from `/proc/<pid>/task/*/schedstat` (with
  `/proc/<pid>/stat` ticks also recorded); RSS/HWM/context switches from `/proc/<pid>/status`;
  descriptors from `/proc/<pid>/fd`. Cycles/byte is estimated from the reported CPU MHz.
- The compiler sweep found `--opt s --lto full` matched `--opt 3` within noise at ~35% smaller
  binary; `--opt 0`/`--opt z` were slower. The relay buffer sweep and 16 KiB–1 MiB splice pipe
  sweep are recorded in `PERFORMANCE.md`; 256 KiB pipe plus 1 MiB hybrid promotion threshold
  were selected, and the portable fallback stays at 64 KiB to keep bounded memory.
- Authentication is disabled in throughput runs to isolate relay performance; auth adds one
  short RFC 1929 exchange before `CONNECT`.

## Comparison with Other SOCKS5 Servers

Feature support and performance for all projects are summarized in the
[top comparison table](#performance-and-feature-comparison). All rows were measured with this
repository's harness and full-payload verification; the detailed Vena vs microsocks measurement
follows (`bench/comparison.json`, 256 MiB × 5 runs, 1 logical vCPU).

### Head-to-head: Vena vs microsocks

Measured on the same 1-vCPU machine with the same native Blood load generator and local echo
target. Upload uses fixed-length sink acknowledgements so proxies that do not forward TCP
half-close can be compared fairly. Raw data: `bench/comparison.json`.

| Metric | Vena (Blood) | microsocks (C) |
|---|---|---|
| Build | Blood 0.0.28 `--opt s --lto full` | `cc -O2 -pthread -std=c99 ...` + `strip` |
| Binary size (dynamic) | 448,928 B (438 KiB) | **23,040 B (22.5 KiB)** |
| Idle RSS / fds | 2,224 KiB / 8 | **2,024 KiB / 4** |
| Upload, 256 MiB × 5 (fixed ack) | **16.36 Gbps mean** (14.19–17.00) | 7.55 Gbps mean (7.03–8.14) |
| Download, 256 MiB × 5 | **17.02 Gbps mean** (16.87–17.17) | 8.63 Gbps mean (8.26–8.89) |
| **Download CPU cost** | **140.6 ms/GiB** | 744.0 ms/GiB |
| CONNECT latency, 300 attempts | **244.4 µs mean**, 240.3 median, 286.4 p95 | 276.3 µs mean, 275.7 median, 337.0 p95 |
| Echo RTT, 64 B, 600 samples | 48.4 µs mean, 47.9 median, 58.0 p95 | **44.8 µs mean**, 42.0 median, 59.3 p95 |
| 1,000 concurrent tunnels | **178.3 ms** (5,609/s), peak RSS **4,168 KiB** | 207.5 ms (4,820/s), peak RSS 19,224 KiB |
| Memory per idle tunnel over idle | **1.94 KiB** | 17.28 KiB |
| RSS after closing 1,000 tunnels | **4,232 KiB** | 15,224 KiB |
| Destination allowlist / half-close / configurable timeouts | **Yes / Yes / Yes** | No / No / relay `-t` only |
| User/password authentication | **Yes (RFC 1929, multiple accounts)** | **Yes** (plus auth-once) |
| UDP / BIND | No | No |

Summary: Vena has ~2× higher measured single-stream throughput, ~5× lower download CPU cost,
lower CONNECT latency, and ~9× lower per-tunnel memory, plus RFC 1929 user/password
authentication, destination
allowlisting, async DNS, explicit timeouts, and half-close forwarding. Microsocks has a smaller
binary, slightly lower idle RSS, and slightly lower echo RTT. Both are single-purpose TCP
`CONNECT` proxies without UDP/BIND support.

Reproduce the comparison:

```sh
git clone --depth 1 https://github.com/rofl0r/microsocks /tmp/microsocks
(cd /tmp/microsocks && cc -O2 -pthread -std=c99 sockssrv.c server.c sblist.c sblist_delete.c -lpthread -o microsocks && strip microsocks)
(cd bench/loadgen && blood build --opt 3 --lto full -o loadgen)
python3 bench/compare_proxies.py --microsocks /tmp/microsocks/microsocks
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
| `blood test --all-reaching` | 26/26 tests passed |
| `python3 tests/test_proxy.py` | 37/37 tests passed |
| Benchmark before/after run | 100% transfers verified, 0 errors, no fd leak |

What the test suites cover:

- **Blood unit tests (`protocol_tests.blood`, `config_tests.blood`):** greeting/request parsing
  at every byte boundary, RFC 1929 username/password parsing and truncation/malformed cases,
  method selection, reply encodings, errno-to-reply mapping, defaults, every CLI option form,
  `--auth` parsing/credential matching (including multiple accounts and colon passwords),
  invalid values, host/suffix/CIDR/port rules, IPv6 rules, and wildcard/zero-prefix matching.
- **Python integration tests (`tests/test_proxy.py`):** IPv4/domain/IPv6 `CONNECT`, IPv6
  listener, fragmented handshakes, pipelined greeting + request + payload, no-acceptable-auth
  rejection, bad version/zero methods, RFC 1929 auth success/failure, multiple accounts,
  fragmented/pipelined auth, malformed auth requests, unsupported commands/ATYP, malformed
  requests, mid-handshake disconnects, connection refused, DNS failure, allowlist enforcement
  and resolved-IP filtering, IPv6 allow rules, half-close, target-sends-then-closes, connection
  limit, handshake/idle/connect timeouts and `0` disabling, concurrent full-duplex tunnels,
  default localhost binding, and fd cleanup after mixed traffic. New regression tests cover
  slow-receiver backpressure in both directions over 4 MiB, simultaneous bidirectional 2 MiB
  transfers, abrupt interrupted transfers with RST/linger and cleanup, byte-at-a-time IPv6
  handshakes, and repeated DNS failures with fd cleanup/health checks. A temporary build with
  the splice path forced off also passes all 37 integration tests (portable fallback check).

Individual tests can be run with `blood test protocol_tests.blood` or
`python3 tests/test_proxy.py ProxyTests.test_ipv4_connect_echo`. The repository has no CI
workflow; validation is performed by running the commands above locally.

## Repository Structure

```text
.
├── main.blood              # CLI entry point and --help/--version handling
├── config.blood            # Argument/auth parsing, allowlist parser and matcher
├── protocol.blood          # RFC 1928/1929 greeting, auth, request parsing and reply encoders
├── proxy.blood             # Event loop, connection state machine, hybrid relay, timers, pools
├── splice.blood            # Linux splice(2) zero-copy relay primitives + runtime probe
├── dns.blood               # DNS worker loop and request/response channel protocol
├── protocol_tests.blood    # Blood unit tests for protocol parsing/replies
├── config_tests.blood      # Blood unit tests for CLI and allowlist rules
├── package.blood           # Blood package manifest (entry: socks5.main)
├── tests/
│   └── test_proxy.py       # Python integration/compliance test suite
├── bench/
│   ├── run_bench.py        # Throughput, latency, capacity, memory, soak benchmark suite
│   ├── compare_proxies.py  # Head-to-head harness (Vena vs microsocks)
│   ├── results-before.json # Baseline Vena benchmark results (commit 71a9097)
│   ├── results-after.json  # Optimized Vena benchmark results
│   ├── results.json        # Latest full Vena benchmark results (copy of results-after)
│   ├── server_benchmarks.json # All measured servers (raw data + methodology)
│   ├── comparison.json     # Vena vs microsocks head-to-head results
│   └── loadgen/            # Native Blood load generator/sink/source package
│       ├── main.blood
│       └── package.blood
├── README.md
├── PERFORMANCE.md          # Profiling evidence, optimizations, rejected experiments, bottlenecks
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

- Raise the process file-descriptor limit (`LimitNOFILE=`) above roughly `2 × max-conns + 24`
  when increasing `--max-conns` (two extra descriptors are held by the shared Linux splice pipe).
- Keep the listener on loopback or behind a firewall/VPN. `--auth` provides RFC 1929
  username/password authentication but no transport encryption.
- There is no graceful drain phase on `SIGTERM`/`SIGINT`; the process terminates and the kernel
  closes sockets. Restart behavior should account for dropped in-flight tunnels.

## Security Considerations

- **Cleartext credentials and no transport encryption.** Optional `--auth USER:PASS` enables
  RFC 1929 username/password authentication, but RFC 1929 sends credentials in cleartext over
  the TCP connection and Vena does not provide TLS/encryption. Use loopback, a VPN, or an
  encrypted tunnel for untrusted networks, and combine `--auth` with `--allow`. Without
  `--auth`, anyone who can connect can use the proxy. Do not expose the listener directly to the
  public internet.
- **Credential handling.** `--auth` values are visible in the process command line to local
  users (`ps`), so avoid passing reusable production secrets on shared hosts. Credentials are
  compared against all accounts without early exit, but there is no rate limiting, lockout, or
  audit logging. Failed auth closes the connection with `01 01`.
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
- **Linux splice and SIGPIPE.** When the Linux splice path initializes, Vena sets `SIGPIPE` to
  ignored process-wide because `splice(2)` has no per-call `MSG_NOSIGNAL`; a closed peer then
  fails with `EPIPE` and normal connection cleanup. Non-Linux/fallback sends continue to use
  per-call `MSG_NOSIGNAL`/`SO_NOSIGPIPE`.
- **No traffic logging or inspection.** Vena does not log destinations or payloads; it is a
  raw TCP relay. Ensure any regulatory or privacy requirements for your deployment are handled
  outside the proxy.
- **Compiler/toolchain currency.** Blood 0.0.28 is a pinned pre-1.0 toolchain; review compiler
  and standard-library changes when upgrading. This repository pins the known-working version
  used for the tests and benchmarks.

## Known Limitations

- **TCP `CONNECT` only.** `BIND` and `UDP ASSOCIATE` are rejected with reply `0x07`.
- **Authentication limits.** Only no-auth (`0x00`) and RFC 1929 username/password (`0x02`) are
  supported. RFC 1929 credentials are sent in cleartext (no TLS), accounts are configured via
  repeatable `--auth USER:PASS` flags (no config file/user database/live reload), and there is
  no rate limiting or lockout. When no `--auth` is configured, no-auth is accepted and other
  methods get `05 FF`.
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
- **Platform coverage.** Linux x86-64 is the only tested platform. The Linux-specific
  `splice(2)` FFI calls are target-gated and the original buffered relay is retained as an
  automatic fallback, but macOS/Windows builds were not exercised in this environment.
- **Kernel zero-copy / Linux FFI seam.** Sustained Linux transfers use `splice(2)` through one
  shared 256 KiB pipe (promoted after 1 MiB relayed) via a small `ffi: Ffi` libc seam; short
  flows and non-Linux/probe-failure builds use the bounded 64 KiB buffered relay. `splice` is
  not available on every platform or sandbox, so fallback behavior remains first-class.

## Public Report

| | |
|---|---|
| **Project** | Vena — Blood-native SOCKS5 CONNECT proxy |
| **Version** | 0.1.0 (report date: 2026-12-31) |
| **License** | MIT |
| **Repository** | [github.com/braydos-h/vena](https://github.com/braydos-h/vena) (`main` branch) |
| **Toolchain pin** | Blood 0.0.28 (`#de7e0ab5`, store vintage `#b6a0044a`) |

**Executive summary.** Vena is a complete, working SOCKS5 TCP `CONNECT` proxy written natively
in Blood. It implements RFC 1928 `CONNECT` for IPv4, IPv6, and domains with no-auth or RFC 1929
username/password authentication; an event-driven `std.sys.Poll` loop with non-blocking dials;
asynchronous DNS worker threads; bounded reusable buffers; destination allowlisting; connection
limits; and configurable handshake/connect/idle timeouts, with a Linux `splice(2)` zero-copy
hybrid relay and portable buffered fallback. It passes 26 Blood unit tests and 37 integration
tests with clean `blood check` and `blood lint`.

**Measured highlights** (1 logical vCPU, Linux x86-64 loopback; full tables in
[Performance](#performance), raw `bench/results-after.json`, and `PERFORMANCE.md`):

- **145.3 proxy CPU-ms per GiB downloaded** (down from 479.5 ms/GiB, **-69.7%**) — the headline
  efficiency gain — while averaging **16.45 Gbps download and 16.44 Gbps upload** on 256 MiB × 7
  transfers (+38.9% / +35.6% vs the unchanged baseline of 11.84 / 12.12 Gbps); estimated
  0.46 / 0.47 cycles/byte; 2,744 KiB peak RSS during transfer with a bounded 8 MiB
  relay-buffer pool.
- Direct TCP no-proxy baseline 33.2 / 31.0 Gbps on the same one-vCPU host with the same
  loadgen and verification.
- 254.8 µs mean / 246.4 µs median SOCKS5 `CONNECT` latency and 49.0 µs mean 64-byte tunnel
  echo RTT; latency is unchanged within host/run noise (wakeup-bound on one vCPU).
- 1,000 concurrent tunnels with 0 failures, 1.95 KiB RSS per idle tunnel, and descriptors
  returning to the new 8-fd idle baseline (6 base + 2 shared splice-pipe fds) after close.
- 5-second mixed soak: 31,287 operations, 0 errors, no fd leak.
- Release binary: 448,928 bytes (`--opt s --lto full`), +0.9% vs baseline.

**Competitive position.** Across the tested servers under the same verified harness, Vena had
the lowest CONNECT latency and per-idle-tunnel memory, and throughput within ~5–10% of the
leading Go implementations (~17.0–17.4 Gbps download) while using a much smaller binary and
~12–13× less per-tunnel memory; microsocks has a smaller binary, slightly lower idle RSS, and
lower echo RTT. Compared with HevSocks5Server, 3proxy, go-socks5, fast-socks5, and GOST, Vena
is deliberately narrower: single-purpose CONNECT-only TCP proxying rather than a multi-protocol
platform or embeddable library (see
[Performance and Feature Comparison](#performance-and-feature-comparison)).

**Risks and status.** Vena offers optional RFC 1929 username/password authentication but no
transport encryption, so it should be restricted to trusted networks/loopback with firewall,
`--auth`, and `--allow` controls. UDP/BIND, TLS/encryption, graceful drain, and multi-core relay
reactors are not implemented. Release status: **0.1.0 — implementation, tests, benchmarks, and
comparisons complete**; source is published on `main`, with raw measured results in
`bench/results.json`, `bench/results-before.json`, `bench/results-after.json`,
`bench/server_benchmarks.json`, and `bench/comparison.json`.

## Contributing

Contributions are welcome. This repository does not yet have a separate `CONTRIBUTING.md`; use
the workflow below:

1. Open an issue or start a discussion for significant changes, especially changes to protocol
   behavior, configuration flags, or public formats.
2. Create a topic branch from `main`.
3. Keep changes focused and consistent with the existing Blood style and architecture. The
   Linux splice seam is the only intentional FFI surface; avoid adding other FFI or third-party
   dependencies without prior discussion.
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
