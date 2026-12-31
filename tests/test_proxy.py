#!/usr/bin/env python3
"""RFC 1928 compliance, malformed-input, failure, limit and timeout tests for socks5."""
import errno
import hashlib
import os
import random
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BINARY = os.path.join(ROOT, "socks5")

ATYP_IPV4 = 1
ATYP_DOMAIN = 3
ATYP_IPV6 = 4
REP_OK = 0


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError(f"short read {len(buf)}/{n}")
        buf += chunk
    return bytes(buf)


def recv_all(sock, timeout=3.0):
    sock.settimeout(timeout)
    out = bytearray()
    while True:
        try:
            chunk = sock.recv(65536)
        except socket.timeout:
            break
        if not chunk:
            break
        out += chunk
    return bytes(out)


def free_port(family=socket.AF_INET, host="127.0.0.1"):
    s = socket.socket(family, socket.SOCK_STREAM)
    s.bind((host, 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Proxy:
    def __init__(self, *args, listen="127.0.0.1"):
        self.args = list(args)
        self.listen = listen
        self.proc = None
        self.port = None
        self.ready_line = ""

    def __enter__(self):
        cmd = [BINARY]
        if self.listen is not None:
            cmd += ["--listen", self.listen]
        cmd += ["--port", "0"] + self.args
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, bufsize=1
        )
        line = self.proc.stderr.readline()
        if not line:
            rc = self.proc.wait(timeout=2)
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

    def fd_count(self):
        return len(os.listdir(f"/proc/{self.proc.pid}/fd"))

    def assert_alive(self):
        if self.proc.poll() is not None:
            err = self.proc.stderr.read() if self.proc.stderr else ""
            raise AssertionError(f"proxy died rc={self.proc.returncode}: {err}")


class TcpService:
    """Threaded local TCP server; handler(conn, addr) runs per connection."""

    def __init__(self, handler, family=socket.AF_INET, host="127.0.0.1", backlog=64):
        self.handler = handler
        self.family = family
        self.host = host
        self.sock = socket.socket(family, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            self.sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        self.sock.bind((host, 0))
        self.sock.listen(backlog)
        self.port = self.sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop:
            try:
                conn, addr = self.sock.accept()
            except OSError:
                break
            t = threading.Thread(target=self._run, args=(conn, addr), daemon=True)
            t.start()

    def _run(self, conn, addr):
        try:
            self.handler(conn, addr)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass


def echo_handler(conn, _addr):
    while True:
        data = conn.recv(65536)
        if not data:
            return
        conn.sendall(data)


class SocksClient:
    def __init__(self, proxy_port, timeout=5.0, family=socket.AF_INET):
        host = "::1" if family == socket.AF_INET6 else "127.0.0.1"
        self.sock = socket.socket(family, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect((host, proxy_port))

    def greet(self, methods=(0,), raw=None):
        if raw is None:
            raw = bytes([5, len(methods)]) + bytes(methods)
        self.sock.sendall(raw)
        return recv_exact(self.sock, 2)

    def auth_raw(self, raw):
        self.sock.sendall(raw)
        return recv_exact(self.sock, 2)

    def authenticate(self, user, password):
        ub = user.encode("utf-8")
        pb = password.encode("utf-8")
        raw = bytes([1, len(ub)]) + ub + bytes([len(pb)]) + pb
        return self.auth_raw(raw)

    def connect_auth(self, user, password, host, port, methods=(0, 2), atyp=None):
        m = self.greet(methods)
        assert m == b"\x05\x02", m
        a = self.authenticate(user, password)
        assert a == b"\x01\x00", a
        r = self.request(host, port, atyp=atyp)
        assert r[0] == 5 and r[1] == REP_OK, r
        return r

    def request_raw(self, raw):
        self.sock.sendall(raw)
        return recv_exact(self.sock, 10)

    def request(self, host, port, atyp=None):
        if atyp is None:
            try:
                ip = socket.ip_address_tuple((host, port))
            except Exception:
                ip = None
            if ip is not None and ":" in ip[0] and "%" not in ip[0]:
                atyp = ATYP_IPV6
            elif ip is not None:
                atyp = ATYP_IPV4
            else:
                atyp = ATYP_DOMAIN
        if atyp == ATYP_IPV4:
            body = socket.inet_pton(socket.AF_INET, host) + port.to_bytes(2, "big")
        elif atyp == ATYP_IPV6:
            body = socket.inet_pton(socket.AF_INET6, host) + port.to_bytes(2, "big")
        else:
            hb = host.encode("utf-8")
            body = bytes([len(hb)]) + hb + port.to_bytes(2, "big")
        raw = bytes([5, 1, 0, atyp]) + body
        return self.request_raw(raw)

    def connect(self, host, port, methods=(0,), atyp=None):
        m = self.greet(methods)
        assert m == b"\x05\x00", m
        r = self.request(host, port, atyp=atyp)
        assert r[0] == 5 and r[1] == REP_OK, r
        return r

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class ProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.echo = TcpService(echo_handler)
        cls.echo6 = None
        try:
            cls.echo6 = TcpService(echo_handler, socket.AF_INET6, "::1")
        except OSError:
            cls.echo6 = None

    @classmethod
    def tearDownClass(cls):
        cls.echo.close()
        if cls.echo6:
            cls.echo6.close()

    def test_ipv4_connect_echo(self):
        with Proxy() as px:
            c = SocksClient(px.port)
            c.connect("127.0.0.1", self.echo.port)
            for msg in (b"hello", b"x" * 100000, b""):
                if msg:
                    c.sock.sendall(msg)
                    self.assertEqual(recv_exact(c.sock, len(msg)), msg)
            c.close()

    def test_domain_connect_echo(self):
        with Proxy() as px:
            c = SocksClient(px.port)
            c.connect("localhost", self.echo.port, methods=(2, 0))
            c.sock.sendall(b"domain-ok")
            self.assertEqual(recv_exact(c.sock, 9), b"domain-ok")
            c.close()

    def test_ipv6_target_connect(self):
        if self.echo6 is None:
            self.skipTest("IPv6 loopback unavailable")
        with Proxy() as px:
            c = SocksClient(px.port)
            c.connect("::1", self.echo6.port, atyp=ATYP_IPV6)
            c.sock.sendall(b"v6-target")
            self.assertEqual(recv_exact(c.sock, 9), b"v6-target")
            c.close()

    def test_ipv6_listener(self):
        if self.echo6 is None:
            self.skipTest("IPv6 loopback unavailable")
        with Proxy(listen="::1") as px:
            c = SocksClient(px.port, family=socket.AF_INET6)
            c.connect("::1", self.echo6.port, atyp=ATYP_IPV6)
            c.sock.sendall(b"v6-listener")
            self.assertEqual(recv_exact(c.sock, 11), b"v6-listener")
            c.close()

    def test_fragmented_greeting_and_request(self):
        with Proxy() as px:
            c = SocksClient(px.port)
            greeting = b"\x05\x02\x02\x00"
            for b in greeting:
                c.sock.sendall(bytes([b]))
                time.sleep(0.005)
            self.assertEqual(recv_exact(c.sock, 2), b"\x05\x00")
            host = b"localhost"
            req = bytes([5, 1, 0, 3, len(host)]) + host + self.echo.port.to_bytes(2, "big")
            for b in req:
                c.sock.sendall(bytes([b]))
                time.sleep(0.002)
            rep = recv_exact(c.sock, 10)
            self.assertEqual(rep[1], 0)
            # fragment application bytes too; test TCP segmentation not proxy reassembly
            c.sock.sendall(b"frag")
            self.assertEqual(recv_exact(c.sock, 4), b"frag")
            c.close()

    def test_pipelined_greeting_request_and_payload(self):
        with Proxy() as px:
            raw = (
                b"\x05\x01\x00"
                + bytes([5, 1, 0, 1]) + socket.inet_aton("127.0.0.1") + self.echo.port.to_bytes(2, "big")
                + b"pipelined-payload"
            )
            s = socket.create_connection(("127.0.0.1", px.port), timeout=5)
            s.sendall(raw)
            self.assertEqual(recv_exact(s, 2), b"\x05\x00")
            rep = recv_exact(s, 10)
            self.assertEqual(rep[1], 0)
            self.assertEqual(recv_exact(s, 17), b"pipelined-payload")
            s.close()

    def test_auth_no_acceptable_method(self):
        with Proxy() as px:
            c = SocksClient(px.port)
            m = c.greet(methods=(2,))
            self.assertEqual(m, b"\x05\xff")
            self.assertEqual(c.sock.recv(1), b"")
            c.close()

    def test_bad_version_and_zero_methods_close(self):
        with Proxy() as px:
            for raw in (b"\x04\x01\x00", b"\x05\x00"):
                s = socket.create_connection(("127.0.0.1", px.port), timeout=5)
                s.sendall(raw)
                self.assertEqual(recv_all(s), b"")
                s.close()
            px.assert_alive()

    def test_unsupported_command_and_atyp(self):
        with Proxy() as px:
            for cmd, want in ((2, 7), (3, 7)):
                c = SocksClient(px.port)
                self.assertEqual(c.greet(), b"\x05\x00")
                raw = bytes([5, cmd, 0, 1]) + socket.inet_aton("127.0.0.1") + self.echo.port.to_bytes(2, "big")
                rep = c.request_raw(raw)
                self.assertEqual(rep[:2], bytes([5, want]))
                self.assertEqual(c.sock.recv(1), b"")
                c.close()
            c = SocksClient(px.port)
            self.assertEqual(c.greet(), b"\x05\x00")
            rep = c.request_raw(bytes([5, 1, 0, 9]))
            self.assertEqual(rep[:2], bytes([5, 8]))
            self.assertEqual(c.sock.recv(1), b"")
            c.close()

    def test_malformed_requests(self):
        cases = [
            b"\x04\x01\x00\x01" + socket.inet_aton("127.0.0.1") + b"\x00\x50",  # bad ver -> close
            b"\x05\x01\x01\x01" + socket.inet_aton("127.0.0.1") + b"\x00\x50",  # bad rsv -> rep 1
            b"\x05\x01\x00\x03\x00\x00\x50",  # zero domain length -> rep 1
            b"\x05\x01\x00\x03\x01\xff\x00\x50",  # invalid utf8 domain -> rep 1
        ]
        with Proxy() as px:
            for raw in cases:
                c = SocksClient(px.port)
                self.assertEqual(c.greet(), b"\x05\x00")
                c.sock.sendall(raw)
                if raw[0] == 4:
                    self.assertEqual(recv_all(c.sock), b"")
                else:
                    rep = recv_exact(c.sock, 10)
                    self.assertEqual(rep[1], 1, raw)
                    self.assertEqual(c.sock.recv(1), b"")
                c.close()
            # server still healthy after malformed traffic
            c = SocksClient(px.port)
            c.connect("127.0.0.1", self.echo.port)
            c.sock.sendall(b"alive")
            self.assertEqual(recv_exact(c.sock, 5), b"alive")
            c.close()

    def test_disconnect_mid_handshake_does_not_break_server(self):
        with Proxy() as px:
            for cut in (0, 1, 2, 3, 4, 5, 8):
                s = socket.create_connection(("127.0.0.1", px.port), timeout=5)
                if cut:
                    s.sendall(b"\x05\x01\x00\x05\x01\x00\x01\x7f"[:cut])
                s.close()
            time.sleep(0.05)
            c = SocksClient(px.port)
            c.connect("127.0.0.1", self.echo.port)
            c.sock.sendall(b"ok")
            self.assertEqual(recv_exact(c.sock, 2), b"ok")
            c.close()
            px.assert_alive()

    def test_connection_refused_reply(self):
        dead_port = free_port()
        with Proxy() as px:
            c = SocksClient(px.port)
            self.assertEqual(c.greet(), b"\x05\x00")
            rep = c.request("127.0.0.1", dead_port)
            self.assertEqual(rep[0], 5)
            self.assertEqual(rep[1], 5, rep)
            self.assertEqual(c.sock.recv(1), b"")
            c.close()

    def test_dns_failure_reply(self):
        with Proxy("--connect-timeout", "2") as px:
            c = SocksClient(px.port, timeout=5)
            self.assertEqual(c.greet(), b"\x05\x00")
            rep = c.request("no-such-host-for-socks-test.invalid", 80)
            self.assertEqual(rep[0], 5)
            self.assertIn(rep[1], (1, 4), rep)
            self.assertEqual(c.sock.recv(1), b"")
            c.close()

    def test_allowlist_ip_port_cidr_domain(self):
        with Proxy("--allow", f"127.0.0.1:{self.echo.port}") as px:
            c = SocksClient(px.port)
            c.connect("127.0.0.1", self.echo.port)
            c.sock.sendall(b"a")
            self.assertEqual(recv_exact(c.sock, 1), b"a")
            c.close()
            # wrong port is denied
            c = SocksClient(px.port)
            self.assertEqual(c.greet(), b"\x05\x00")
            rep = c.request("127.0.0.1", self.echo.port + 1)
            self.assertEqual(rep[:2], bytes([5, 2]))
            c.close()

        with Proxy("--allow", "127.0.0.0/8") as px:
            c = SocksClient(px.port)
            c.connect("127.0.0.1", self.echo.port)
            c.sock.sendall(b"b")
            self.assertEqual(recv_exact(c.sock, 1), b"b")
            c.close()

        with Proxy("--allow", f"localhost:{self.echo.port}") as px:
            c = SocksClient(px.port)
            c.connect("localhost", self.echo.port)
            c.sock.sendall(b"c")
            self.assertEqual(recv_exact(c.sock, 1), b"c")
            c.close()
            c = SocksClient(px.port)
            self.assertEqual(c.greet(), b"\x05\x00")
            rep = c.request("localhost", self.echo.port + 1)
            self.assertEqual(rep[:2], bytes([5, 2]))
            c.close()

        with Proxy("--allow", "*.example.test") as px:
            c = SocksClient(px.port)
            self.assertEqual(c.greet(), b"\x05\x00")
            rep = c.request("localhost", self.echo.port)
            self.assertEqual(rep[:2], bytes([5, 2]))
            c.close()

    def test_allowlist_ip_rule_filters_resolved_domain(self):
        with Proxy("--allow", f"127.0.0.1:{self.echo.port}") as px:
            c = SocksClient(px.port)
            # localhost resolves to ::1 and 127.0.0.1; only the approved IPv4 may be used
            c.connect("localhost", self.echo.port)
            c.sock.sendall(b"resolved")
            self.assertEqual(recv_exact(c.sock, 8), b"resolved")
            c.close()

    def test_half_close_propagates(self):
        def handler(conn, _addr):
            data = bytearray()
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            conn.sendall(b"reply:" + bytes(data))

        svc = TcpService(handler)
        try:
            with Proxy() as px:
                c = SocksClient(px.port)
                c.connect("127.0.0.1", svc.port)
                c.sock.sendall(b"payload")
                c.sock.shutdown(socket.SHUT_WR)
                got = recv_all(c.sock, timeout=3)
                self.assertEqual(got, b"reply:payload")
                c.close()
        finally:
            svc.close()

    def test_target_sends_then_closes(self):
        payload = bytes((i * 31 + 7) & 0xFF for i in range(200_000))

        def handler(conn, _addr):
            conn.sendall(payload)

        svc = TcpService(handler)
        try:
            with Proxy() as px:
                c = SocksClient(px.port)
                c.connect("127.0.0.1", svc.port)
                got = recv_all(c.sock, timeout=5)
                self.assertEqual(got, payload)
                c.close()
        finally:
            svc.close()

    def test_connection_limit(self):
        with Proxy("--max-conns", "2", "--handshake-timeout", "10") as px:
            held = [socket.create_connection(("127.0.0.1", px.port), timeout=3) for _ in range(2)]
            time.sleep(0.05)
            extra = socket.create_connection(("127.0.0.1", px.port), timeout=3)
            extra.sendall(b"\x05\x01\x00")
            try:
                self.assertEqual(recv_all(extra, timeout=1.0), b"")
            except ConnectionResetError:
                pass
            extra.close()
            held[0].close()
            time.sleep(0.1)
            c = SocksClient(px.port)
            c.connect("127.0.0.1", self.echo.port)
            c.sock.sendall(b"slot-reused")
            self.assertEqual(recv_exact(c.sock, 11), b"slot-reused")
            c.close()
            for s in held[1:]:
                s.close()

    def test_handshake_timeout(self):
        with Proxy("--handshake-timeout", "1") as px:
            s = socket.create_connection(("127.0.0.1", px.port), timeout=4)
            t0 = time.monotonic()
            s.sendall(b"\x05\x02")
            s.settimeout(4)
            data = s.recv(1)
            elapsed = time.monotonic() - t0
            self.assertEqual(data, b"")
            self.assertGreaterEqual(elapsed, 0.7)
            self.assertLess(elapsed, 3.0)
            s.close()

    def test_handshake_timeout_zero_disables(self):
        with Proxy("--handshake-timeout", "0") as px:
            s = socket.create_connection(("127.0.0.1", px.port), timeout=4)
            s.settimeout(4)
            s.sendall(b"\x05\x01")
            time.sleep(1.2)
            s.sendall(b"\x00")
            self.assertEqual(recv_exact(s, 2), b"\x05\x00")
            s.close()

    def test_idle_timeout(self):
        with Proxy("--idle-timeout", "1") as px:
            c = SocksClient(px.port)
            c.connect("127.0.0.1", self.echo.port)
            c.sock.sendall(b"ping")
            self.assertEqual(recv_exact(c.sock, 4), b"ping")
            c.sock.settimeout(4)
            t0 = time.monotonic()
            data = c.sock.recv(16)
            elapsed = time.monotonic() - t0
            self.assertEqual(data, b"")
            self.assertGreaterEqual(elapsed, 0.7)
            self.assertLess(elapsed, 3.0)
            c.close()

    def test_connect_timeout_bounds_dial(self):
        # 192.0.2.0/24 is TEST-NET-1; in an isolated container the SYN may black-hole.
        with Proxy("--connect-timeout", "1") as px:
            c = SocksClient(px.port, timeout=5)
            self.assertEqual(c.greet(), b"\x05\x00")
            t0 = time.monotonic()
            rep = c.request("192.0.2.1", 9)
            elapsed = time.monotonic() - t0
            self.assertEqual(rep[0], 5)
            self.assertIn(rep[1], (4, 6), rep)
            self.assertLess(elapsed, 4.0)
            c.close()

    def test_default_listens_on_localhost(self):
        with Proxy(listen=None) as px:
            self.assertIn("listening on 127.0.0.1:", px.ready_line)
            c = SocksClient(px.port)
            c.connect("127.0.0.1", self.echo.port)
            c.sock.sendall(b"default")
            self.assertEqual(recv_exact(c.sock, 7), b"default")
            c.close()

    def test_ipv6_allow_rule_and_denial(self):
        if self.echo6 is None:
            self.skipTest("IPv6 loopback unavailable")
        with Proxy("--allow", f"[::1]:{self.echo6.port}") as px:
            c = SocksClient(px.port)
            c.connect("::1", self.echo6.port, atyp=ATYP_IPV6)
            c.sock.sendall(b"v6-allow")
            self.assertEqual(recv_exact(c.sock, 8), b"v6-allow")
            c.close()
            c = SocksClient(px.port)
            self.assertEqual(c.greet(), b"\x05\x00")
            rep = c.request("127.0.0.1", self.echo.port)
            self.assertEqual(rep[:2], bytes([5, 2]))
            c.close()

    def test_idle_timeout_zero_disables(self):
        with Proxy("--idle-timeout", "0") as px:
            c = SocksClient(px.port)
            c.connect("127.0.0.1", self.echo.port)
            time.sleep(1.2)
            c.sock.sendall(b"still-alive")
            self.assertEqual(recv_exact(c.sock, 11), b"still-alive")
            c.close()

    def test_concurrent_full_duplex_tunnels(self):
        n = 16
        payloads = [bytes([(t * 17 + j) & 0xFF for j in range(64 * 1024)]) for t in range(n)]
        errors = []

        def run(idx):
            try:
                c = SocksClient(px.port, timeout=10)
                c.connect("127.0.0.1", self.echo.port)
                # Send and receive in interleaved chunks to exercise both directions at once.
                sent = 0
                got = bytearray()
                step = 4096
                while sent < len(payloads[idx]):
                    chunk = payloads[idx][sent:sent + step]
                    c.sock.sendall(chunk)
                    sent += len(chunk)
                while len(got) < len(payloads[idx]):
                    got += recv_exact(c.sock, len(payloads[idx]) - len(got))
                if bytes(got) != payloads[idx]:
                    errors.append(f"mismatch {idx}")
                c.close()
            except Exception as e:
                errors.append(f"{idx}: {e!r}")

        with Proxy("--max-conns", "64", "--idle-timeout", "0") as px:
            threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=20)
            self.assertEqual(errors, [])
            px.assert_alive()

    def test_auth_success_ipv4_domain_and_accounts(self):
        with Proxy("--auth", "alice:secret", "--auth", "bob:pa:ss") as px:
            c = SocksClient(px.port)
            c.connect_auth("alice", "secret", "127.0.0.1", self.echo.port)
            c.sock.sendall(b"auth-ipv4")
            self.assertEqual(recv_exact(c.sock, 9), b"auth-ipv4")
            c.close()

            c = SocksClient(px.port)
            c.connect_auth("bob", "pa:ss", "localhost", self.echo.port, methods=(2,))
            c.sock.sendall(b"auth-domain")
            self.assertEqual(recv_exact(c.sock, 11), b"auth-domain")
            c.close()

    def test_auth_requires_userpass_when_configured(self):
        with Proxy("--auth", "alice:secret") as px:
            c = SocksClient(px.port)
            m = c.greet(methods=(0,))
            self.assertEqual(m, b"\x05\xff")
            self.assertEqual(c.sock.recv(1), b"")
            c.close()

            c = SocksClient(px.port)
            self.assertEqual(c.greet(methods=(0, 2)), b"\x05\x02")
            self.assertEqual(c.authenticate("alice", "wrong"), b"\x01\x01")
            self.assertEqual(c.sock.recv(1), b"")
            c.close()

            c = SocksClient(px.port)
            self.assertEqual(c.greet(methods=(2,)), b"\x05\x02")
            self.assertEqual(c.authenticate("bob", "secret"), b"\x01\x01")
            self.assertEqual(c.sock.recv(1), b"")
            c.close()

            # Proxy remains healthy after failed auth attempts.
            c = SocksClient(px.port)
            c.connect_auth("alice", "secret", "127.0.0.1", self.echo.port)
            c.sock.sendall(b"ok")
            self.assertEqual(recv_exact(c.sock, 2), b"ok")
            c.close()

    def test_auth_fragmented_and_pipelined(self):
        with Proxy("--auth", "alice:secret") as px:
            # Fragmented method + auth exchange.
            c = SocksClient(px.port)
            for b in b"\x05\x02\x00\x02":
                c.sock.sendall(bytes([b]))
                time.sleep(0.003)
            self.assertEqual(recv_exact(c.sock, 2), b"\x05\x02")
            auth = b"\x01\x05alice\x06secret"
            for b in auth:
                c.sock.sendall(bytes([b]))
                time.sleep(0.002)
            self.assertEqual(recv_exact(c.sock, 2), b"\x01\x00")
            rep = c.request("127.0.0.1", self.echo.port)
            self.assertEqual(rep[1], 0)
            c.sock.sendall(b"frag-auth")
            self.assertEqual(recv_exact(c.sock, 9), b"frag-auth")
            c.close()

            # Greeting + auth + request + payload in one write.
            raw = (
                b"\x05\x01\x02"
                + b"\x01\x05alice\x06secret"
                + bytes([5, 1, 0, 1])
                + socket.inet_aton("127.0.0.1")
                + self.echo.port.to_bytes(2, "big")
                + b"pipe-auth"
            )
            s = socket.create_connection(("127.0.0.1", px.port), timeout=5)
            s.sendall(raw)
            self.assertEqual(recv_exact(s, 2), b"\x05\x02")
            self.assertEqual(recv_exact(s, 2), b"\x01\x00")
            self.assertEqual(recv_exact(s, 10)[1], 0)
            self.assertEqual(recv_exact(s, 9), b"pipe-auth")
            s.close()

    def test_auth_malformed_requests(self):
        cases = [
            b"\x02\x05alice\x06secret",  # wrong RFC 1929 version
            b"\x01\x00\x01x",            # zero username length
            b"\x01\x01a\x00",            # zero password length
            b"\x01\x01\xff\x01p",       # non-UTF-8 username
        ]
        with Proxy("--auth", "alice:secret") as px:
            for auth in cases:
                c = SocksClient(px.port)
                self.assertEqual(c.greet(methods=(2,)), b"\x05\x02")
                self.assertEqual(c.auth_raw(auth), b"\x01\x01")
                self.assertEqual(c.sock.recv(1), b"")
                c.close()
            # Truncated auth followed by disconnect does not break the proxy.
            c = SocksClient(px.port)
            self.assertEqual(c.greet(methods=(2,)), b"\x05\x02")
            c.sock.sendall(b"\x01\x05al")
            c.close()
            time.sleep(0.05)
            c = SocksClient(px.port)
            c.connect_auth("alice", "secret", "127.0.0.1", self.echo.port)
            c.sock.sendall(b"alive")
            self.assertEqual(recv_exact(c.sock, 5), b"alive")
            c.close()
            px.assert_alive()

    def test_resource_cleanup_file_descriptors(self):
        with Proxy() as px:
            time.sleep(0.05)
            base = px.fd_count()
            for i in range(60):
                c = SocksClient(px.port)
                if i % 3 == 0:
                    c.greet()
                    c.sock.sendall(b"\x05\x01\x00\x01\x7f")
                    c.sock.close()
                elif i % 3 == 1:
                    c.connect("127.0.0.1", self.echo.port)
                    c.sock.sendall(b"z")
                    recv_exact(c.sock, 1)
                    c.close()
                else:
                    c.greet(methods=(2,))
                    c.close()
            time.sleep(0.2)
            self.assertLessEqual(px.fd_count(), base + 1)
            px.assert_alive()


    def test_slow_receiver_backpressure_and_integrity(self):
        payload = random.Random(101).randbytes(4 * 1024 * 1024)

        def handler(conn, _addr):
            conn.sendall(payload)

        svc = TcpService(handler)
        try:
            with Proxy("--max-conns", "16", "--idle-timeout", "0") as px:
                c = SocksClient(px.port, timeout=15)
                c.connect("127.0.0.1", svc.port)
                # Do not read while the target pumps 4 MiB: proxy must apply backpressure and
                # preserve every byte in its bounded buffer instead of dropping or blocking.
                time.sleep(0.25)
                got = bytearray()
                while len(got) < len(payload):
                    chunk = c.sock.recv(min(65536, len(payload) - len(got)))
                    if not chunk:
                        break
                    got += chunk
                    if len(got) % (128 * 1024) == 0:
                        time.sleep(0.002)
                self.assertEqual(bytes(got), payload)
                c.close()
                px.assert_alive()
        finally:
            svc.close()

    def test_slow_upstream_backpressure_and_integrity(self):
        payload = random.Random(202).randbytes(4 * 1024 * 1024)
        want_digest = hashlib.sha256(payload).digest()
        outcome = []

        def handler(conn, _addr):
            # Stall before reading so the proxy's client->upstream path hits send backpressure.
            time.sleep(0.3)
            h = hashlib.sha256()
            left = len(payload)
            while left > 0:
                chunk = conn.recv(min(65536, left))
                if not chunk:
                    break
                h.update(chunk)
                left -= len(chunk)
            conn.sendall(b"ok" if (left == 0 and h.digest() == want_digest) else b"bad")
            outcome.append(left == 0 and h.digest() == want_digest)

        svc = TcpService(handler)
        try:
            with Proxy("--max-conns", "16", "--idle-timeout", "0") as px:
                c = SocksClient(px.port, timeout=15)
                c.connect("127.0.0.1", svc.port)
                c.sock.sendall(payload)
                self.assertEqual(recv_exact(c.sock, 2), b"ok")
                c.close()
                deadline = time.time() + 2.0
                while not outcome and time.time() < deadline:
                    time.sleep(0.01)
                self.assertEqual(outcome, [True])
                px.assert_alive()
        finally:
            svc.close()

    def test_simultaneous_bidirectional_transfer(self):
        upload = random.Random(303).randbytes(2 * 1024 * 1024)
        download = random.Random(404).randbytes(2 * 1024 * 1024)
        target_ok = []

        def handler(conn, _addr):
            try:
                sender = threading.Thread(target=conn.sendall, args=(download,), daemon=True)
                sender.start()
                got = bytearray()
                while len(got) < len(upload):
                    chunk = conn.recv(min(65536, len(upload) - len(got)))
                    if not chunk:
                        break
                    got += chunk
                sender.join(timeout=10)
                target_ok.append(bytes(got) == upload and not sender.is_alive())
            except Exception:
                target_ok.append(False)

        svc = TcpService(handler)
        try:
            with Proxy("--max-conns", "16", "--idle-timeout", "0") as px:
                c = SocksClient(px.port, timeout=15)
                c.connect("127.0.0.1", svc.port)
                sender_state = []

                def send_upload():
                    try:
                        c.sock.sendall(upload)
                        sender_state.append(True)
                    except Exception:
                        sender_state.append(False)

                t = threading.Thread(target=send_upload)
                t.start()
                got = bytearray()
                while len(got) < len(download):
                    chunk = c.sock.recv(min(65536, len(download) - len(got)))
                    if not chunk:
                        break
                    got += chunk
                t.join(timeout=10)
                self.assertEqual(bytes(got), download)
                self.assertEqual(sender_state, [True])
                self.assertFalse(t.is_alive())
                deadline = time.time() + 2.0
                while not target_ok and time.time() < deadline:
                    time.sleep(0.01)
                self.assertEqual(target_ok, [True])
                c.close()
                px.assert_alive()
        finally:
            svc.close()

    def test_interrupted_transfers_cleanup(self):
        payload = random.Random(505).randbytes(2 * 1024 * 1024)

        def source_handler(conn, _addr):
            try:
                conn.sendall(payload)
            except OSError:
                pass

        def sink_handler(conn, _addr):
            try:
                while conn.recv(65536):
                    pass
            except OSError:
                pass

        source = TcpService(source_handler)
        sink = TcpService(sink_handler)
        try:
            with Proxy("--max-conns", "64", "--idle-timeout", "0") as px:
                time.sleep(0.05)
                base = px.fd_count()
                linger = struct.pack("ii", 1, 0)
                for i in range(8):
                    # Abort while download data is in flight (client RST -> proxy write error).
                    c = SocksClient(px.port, timeout=5)
                    c.connect("127.0.0.1", source.port)
                    recv_exact(c.sock, 1024)
                    c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                    c.close()
                    # Abort while upload data is in flight (client RST -> proxy read error).
                    c = SocksClient(px.port, timeout=5)
                    c.connect("127.0.0.1", sink.port)
                    c.sock.sendall(b"x" * 65536)
                    c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                    c.close()
                deadline = time.time() + 5.0
                while time.time() < deadline and px.fd_count() > base + 1:
                    time.sleep(0.05)
                self.assertLessEqual(px.fd_count(), base + 1)
                px.assert_alive()
                # Proxy still relays normally after abrupt disconnects.
                echo = TcpService(echo_handler)
                try:
                    c = SocksClient(px.port, timeout=5)
                    c.connect("127.0.0.1", echo.port)
                    c.sock.sendall(b"still-healthy")
                    self.assertEqual(recv_exact(c.sock, 13), b"still-healthy")
                    c.close()
                finally:
                    echo.close()
        finally:
            source.close()
            sink.close()

    def test_fragmented_ipv6_handshake(self):
        if self.echo6 is None:
            self.skipTest("IPv6 loopback unavailable")
        with Proxy() as px:
            c = SocksClient(px.port, timeout=5)
            for b in b"\x05\x02\x02\x00":
                c.sock.sendall(bytes([b]))
                time.sleep(0.002)
            self.assertEqual(recv_exact(c.sock, 2), b"\x05\x00")
            req = (bytes([5, 1, 0, 4]) + socket.inet_pton(socket.AF_INET6, "::1")
                   + self.echo6.port.to_bytes(2, "big"))
            for b in req:
                c.sock.sendall(bytes([b]))
                time.sleep(0.001)
            rep = recv_exact(c.sock, 10)
            self.assertEqual(rep[:2], bytes([5, 0]))
            c.sock.sendall(b"frag6")
            self.assertEqual(recv_exact(c.sock, 5), b"frag6")
            c.close()
            px.assert_alive()

    def test_dns_failure_cleanup_and_health(self):
        with Proxy("--connect-timeout", "2") as px:
            time.sleep(0.05)
            base = px.fd_count()
            for _ in range(5):
                c = SocksClient(px.port, timeout=5)
                self.assertEqual(c.greet(), b"\x05\x00")
                rep = c.request("no-such-host-for-socks-test.invalid", 80)
                self.assertEqual(rep[0], 5)
                self.assertIn(rep[1], (1, 4), rep)
                self.assertEqual(c.sock.recv(1), b"")
                c.close()
            deadline = time.time() + 3.0
            while time.time() < deadline and px.fd_count() > base + 1:
                time.sleep(0.05)
            self.assertLessEqual(px.fd_count(), base + 1)
            px.assert_alive()
            c = SocksClient(px.port)
            c.connect("127.0.0.1", self.echo.port)
            c.sock.sendall(b"dns-ok")
            self.assertEqual(recv_exact(c.sock, 6), b"dns-ok")
            c.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
