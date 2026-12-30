import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import ssl
import tempfile
import threading
import unittest
from unittest.mock import patch

import certifi
import h2.config
import h2.connection
import h2.events
import h2.settings
import httpcore
import httpx

from cross_zone import USER_AGENT
from cross_zone.cli import error_hint
from cross_zone.hapi import HapiClient, HapiError, _build_proxy_warning_check_url, build_http_client


def json_response(value, *, status=200, http_version="HTTP/2"):
    return httpx.Response(status, json=value, extensions={"http_version": http_version.encode("ascii")})


def html_response(text, *, status=200):
    return httpx.Response(status, text=text, headers={"Content-Type": "text/html; charset=utf-8"})


WARNING_HTML = """<!doctype html>
<html>
<body>
<input id="sessionid" style="display:none" value="3156537e9ea0d59828cbb051159e1df5">
<input id="pid" style="display:none" value="3318">
<input id="uid" style="display:none" value="0">
<a class="button" id="continueBtn">接受风险并访问</a>
</body>
</html>
"""


class _AlpnH2SslObject:
    @staticmethod
    def selected_alpn_protocol():
        return "h2"


class _SocketStream(httpcore.NetworkStream):
    def __init__(self, sock):
        self._sock = sock

    def read(self, max_bytes, timeout=None):
        self._sock.settimeout(timeout)
        try:
            return self._sock.recv(max_bytes)
        except TimeoutError as exc:
            raise httpcore.ReadTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore.ReadError(str(exc)) from exc

    def write(self, buffer, timeout=None):
        self._sock.settimeout(timeout)
        try:
            self._sock.sendall(buffer)
        except TimeoutError as exc:
            raise httpcore.WriteTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore.WriteError(str(exc)) from exc

    def close(self):
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self

    def get_extra_info(self, info):
        if info == "ssl_object":
            return _AlpnH2SslObject()
        return None


class _InMemoryH2Backend(httpcore.NetworkBackend):
    """Drives real httpcore HTTP2Connection + h2 framing over an OS socketpair."""

    def __init__(self, on_connect):
        self.connect_calls = 0
        self._on_connect = on_connect

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connect_calls += 1
        client_sock, server_sock = socket.socketpair()
        self._on_connect(server_sock)
        return _SocketStream(client_sock)


class HubEndpointTests(unittest.TestCase):
    def make_client(self, base_url="https://hapi.kurox.cn/", *, delivery_mode="queue", replies=()):
        requests = []
        queue = [] if callable(replies) else list(replies)
        lock = threading.Lock()

        def handler(request):
            with lock:
                requests.append(request)
                item = queue.pop(0) if not callable(replies) else None
            if callable(replies):
                return replies(request)
            if isinstance(item, Exception):
                raise item
            return item

        client = HapiClient(
            base_url,
            "test-key",
            delivery_mode=delivery_mode,
            transport=httpx.MockTransport(handler),
        )
        self.addCleanup(client.close)
        return client, requests

    def test_auth_rest_and_send_use_configured_hub(self):
        client, requests = self.make_client(
            replies=[
                json_response({"token": "jwt"}),
                json_response({"sessions": []}),
                json_response({"ok": True}),
            ]
        )
        self.assertEqual(client.sessions(), [])
        client.send("blue", "result", "stable-id")
        self.assertEqual(
            [str(req.url) for req in requests],
            [
                "https://hapi.kurox.cn/api/auth",
                "https://hapi.kurox.cn/api/sessions",
                "https://hapi.kurox.cn/api/sessions/blue/messages",
            ],
        )
        request = requests[-1]
        self.assertEqual(
            json.loads(request.content),
            {"text": "result", "localId": "stable-id", "deliveryMode": "queue"},
        )
        self.assertEqual(request.headers.get("Authorization"), "Bearer jwt")
        self.assertEqual(request.headers.get("User-Agent"), USER_AGENT)

    def test_response_body_timeouts_are_hapi_errors(self):
        class StalledStream(httpx.SyncByteStream):
            def __init__(self):
                self.closed = False

            def __iter__(self):
                raise httpx.ReadTimeout("The read operation timed out")
                yield b""

            def close(self):
                self.closed = True

        for name, invoke, authenticate_first in (
            ("auth", lambda c: c.authenticate(), False),
            ("messages", lambda c: c.messages("blue", limit=1), True),
            ("send", lambda c: c.send("blue", "result", "stable-id"), True),
        ):
            with self.subTest(operation=name):
                stalled = StalledStream()
                stalled_resp = httpx.Response(200, stream=stalled)
                items = [json_response({"token": "jwt"}), stalled_resp] if authenticate_first else [stalled_resp]
                client, requests = self.make_client(replies=items)
                with self.assertLogs("cross_zone.hapi", level="WARNING") as logs:
                    with self.assertRaises(HapiError):
                        invoke(client)
                self.assertIn("HTTP body read failed", "\n".join(logs.output))
                self.assertTrue(stalled.closed)
                self.assertEqual(len(requests), len(items))

    def test_configured_delivery_mode_is_sent_without_queue_fallback(self):
        for mode in ("queue", "auto", "steer"):
            with self.subTest(mode=mode):
                client, requests = self.make_client(
                    "https://example.test/",
                    delivery_mode=mode,
                    replies=[
                        httpx.Response(409, text="delivery rejected"),
                        json_response({"ok": True}),
                    ],
                )
                client.token, client.expires = "jwt", float("inf")
                with self.assertLogs("cross_zone.hapi", level="WARNING"), self.assertRaises(HapiError):
                    client.send("blue", "result", "stable-id")
                self.assertEqual(len(requests), 1)
                client.send("blue", "result", "stable-id")
                for req in requests:
                    self.assertEqual(
                        json.loads(req.content),
                        {"text": "result", "localId": "stable-id", "deliveryMode": mode},
                    )

    def test_event_stream_uses_configured_hub(self):
        client, requests = self.make_client(
            replies=[httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=b"data: {}\n\n")]
        )
        response = client._open("events?sessionId=blue", timeout=30)
        try:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b"".join(response.iter_bytes()), b"data: {}\n\n")
        finally:
            response.close()
        self.assertEqual([str(req.url) for req in requests], ["https://hapi.kurox.cn/api/events?sessionId=blue"])
        self.assertEqual(requests[0].extensions["timeout"]["read"], 30)

    def test_failure_does_not_switch_hosts(self):
        for reply, status, level in (
            (httpx.ConnectError("unreachable"), None, "DEBUG"),
            (httpx.Response(530, text="unavailable"), 530, "WARNING"),
        ):
            with self.subTest(status=status):
                client, requests = self.make_client(replies=[reply])
                with self.assertLogs("cross_zone.hapi", level=level) as captured, self.assertRaises(HapiError) as raised:
                    client.authenticate()
                self.assertIn("host=hapi.kurox.cn", "\n".join(captured.output))
                self.assertEqual(raised.exception.status, status)
                self.assertEqual([str(req.url) for req in requests], ["https://hapi.kurox.cn/api/auth"])

    def test_url_error_warns_only_after_three_consecutive_failures_and_resets_on_recovery(self):
        client, _ = self.make_client(
            replies=[
                httpx.ConnectError("transient-1"),
                httpx.ConnectError("transient-2"),
                httpx.ConnectError("transient-3"),
                json_response({"messages": []}),
                httpx.ConnectError("transient-after-recovery"),
            ]
        )
        client.token, client.expires = "jwt", float("inf")
        for expected_streak in (1, 2):
            with self.assertLogs("cross_zone.hapi", level="DEBUG") as captured, self.assertRaises(HapiError) as raised:
                client.messages("blue", limit=1)
            self.assertEqual(raised.exception.consecutive_failures, expected_streak)
            self.assertFalse([line for line in captured.output if line.startswith("WARNING:")])
            self.assertTrue(any(f"consecutive_failures={expected_streak}" in line for line in captured.output))

        with self.assertLogs("cross_zone.hapi", level="WARNING") as captured, self.assertRaises(HapiError) as raised:
            client.messages("blue", limit=1)
        self.assertEqual(raised.exception.consecutive_failures, 3)
        self.assertIn("consecutive_failures=3", "\n".join(captured.output))

        self.assertEqual(client.messages("blue", limit=1), {"messages": []})
        with self.assertLogs("cross_zone.hapi", level="DEBUG") as captured, self.assertRaises(HapiError) as raised:
            client.messages("blue", limit=1)
        self.assertEqual(raised.exception.consecutive_failures, 1)
        self.assertFalse([line for line in captured.output if line.startswith("WARNING:")])

    def test_debug_timings_log_protocol_without_credentials_or_bodies(self):
        client, _ = self.make_client(
            replies=[
                json_response({"token": "private-response-token"}, http_version="HTTP/2"),
                json_response({"ok": "private-response-body"}, http_version="HTTP/2"),
            ]
        )
        with self.assertLogs("cross_zone.hapi", level="DEBUG") as captured:
            client.send("blue", "private-request-body", "event-1")
        logs = "\n".join(captured.output)
        self.assertIn("HTTP begin", logs)
        self.assertIn("HTTP headers", logs)
        self.assertIn("protocol=HTTP/2", logs)
        self.assertIn("HTTP body end", logs)
        self.assertIn("route=messages", logs)
        self.assertIn("elapsed_ms=", logs)
        for secret in ("test-key", "private-response-token", "private-response-body", "private-request-body"):
            self.assertNotIn(secret, logs)

    def test_message_logs_identify_session_and_page_direction_without_query_values(self):
        session = "19146292-52a4-4094-9cd5-6086b0c3ec05"
        for query, direction in (({}, "latest"), ({"afterSeq": 1}, "after"), ({"beforeSeq": 2}, "before")):
            with self.subTest(direction=direction):
                client, _ = self.make_client(
                    replies=[json_response({"token": "jwt"}), json_response({"messages": []})]
                )
                with self.assertLogs(level="DEBUG") as captured:
                    client.messages(session, **query, private="private-query-value")
                logs = "\n".join(captured.output)
                self.assertIn("route=messages session=" + session + " direction=" + direction, logs)
                self.assertNotIn("private-query-value", logs)

    def test_sessions_preserve_configured_urls(self):
        for base, expected_url, expected_base in (
            ("https://hapi-cf.kurox.cn/", "https://hapi-cf.kurox.cn/api/sessions", "https://hapi-cf.kurox.cn/api/"),
            ("https://hapi.kurox.cn/prefix/", "https://hapi.kurox.cn/prefix/api/sessions", "https://hapi.kurox.cn/prefix/api/"),
            ("https://hapi.kurox.cn:443/", "https://hapi.kurox.cn/api/sessions", "https://hapi.kurox.cn:443/api/"),
            ("https://hapi.kurox.cn:8443/", "https://hapi.kurox.cn:8443/api/sessions", "https://hapi.kurox.cn:8443/api/"),
            ("https://example.test/prefix/", "https://example.test/prefix/api/sessions", "https://example.test/prefix/api/"),
        ):
            with self.subTest(base=base):
                client, requests = self.make_client(base, replies=[json_response({"sessions": []})])
                client.token = "jwt"
                client.expires = float("inf")
                client.sessions()
                self.assertEqual(str(requests[0].url), expected_url)
                self.assertEqual(client.base, expected_base)

    def test_missing_httpx_dependency_raises_actionable_error(self):
        with patch("cross_zone.hapi.httpx", None):
            with self.assertRaisesRegex(RuntimeError, r"httpx\[http2\]") as raised:
                build_http_client()
        self.assertIn('pip install "httpx[http2]"', error_hint(raised.exception))

    def test_http_client_loads_system_ca_store_and_surfaces_safe_error_types(self):
        pem_bundle = Path(certifi.where()).read_text(encoding="ascii")
        end_marker = "-----END CERTIFICATE-----"
        first_cert = pem_bundle[: pem_bundle.index(end_marker) + len(end_marker)] + "\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            custom_ca = Path(tmpdir) / "enterprise-ca.pem"
            custom_ca.write_text(first_cert, encoding="ascii")
            created_contexts = []
            real_create = ssl.create_default_context

            def spy_create_context(*args, **kwargs):
                ctx = real_create(*args, **kwargs)
                created_contexts.append((args, kwargs, ctx))
                return ctx

            proxies = {"https": "http://proxy.corp.test:8080"}
            with patch.dict(os.environ, {"SSL_CERT_FILE": str(custom_ca)}, clear=False), \
                    patch("httpx._utils.getproxies", return_value=proxies), \
                    patch("cross_zone.hapi.ssl.create_default_context", side_effect=spy_create_context):
                http = build_http_client()
                self.addCleanup(http.close)

            # Must call ssl.create_default_context() with no cafile/capath so Python
            # runs load_default_certs() (including Windows OS Root/CA certificate stores).
            self.assertEqual(len(created_contexts), 1)
            args, kwargs, ctx = created_contexts[0]
            self.assertEqual(args, ())
            self.assertEqual(kwargs, {})
            self.assertIs(http._transport._pool._ssl_context, ctx)
            proxy_transports = [mount for mount in http._mounts.values() if mount is not None]
            self.assertEqual(len(proxy_transports), 1)
            self.assertIs(proxy_transports[0]._pool._ssl_context, ctx)

            # Nonexistent SSL_CERT_FILE must not break startup when OS/certifi roots exist.
            with patch.dict(os.environ, {"SSL_CERT_FILE": str(Path(tmpdir) / "missing.pem")}, clear=False):
                fallback_http = build_http_client()
                fallback_http.close()

        # Reproduce green Windows chain: httpx.ConnectError -> httpcore.ConnectError -> SSLCertVerificationError.
        ssl_err = ssl.SSLCertVerificationError(1, "unable to get local issuer certificate")
        core_err = httpcore.ConnectError(ssl_err)
        core_err.__cause__ = ssl_err
        httpx_err = httpx.ConnectError("https://hapi.kurox.cn/api/auth?secret=private-url-secret")
        httpx_err.__cause__ = core_err
        client, _ = self.make_client(replies=[httpx_err])
        with self.assertLogs("cross_zone.hapi", level="DEBUG") as captured, self.assertRaises(HapiError) as raised:
            client.authenticate()
        self.assertEqual(raised.exception.error_label, "ConnectError: SSLCertVerificationError")
        self.assertEqual(
            str(raised.exception),
            "HAPI connection/protocol failure (ConnectError: SSLCertVerificationError)",
        )
        logs = "\n".join(captured.output)
        self.assertIn("error=ConnectError: SSLCertVerificationError", logs)
        self.assertNotIn("private-url-secret", str(raised.exception))
        self.assertNotIn("private-url-secret", logs)

    def test_system_proxy_bypass_honors_platform_override_rules(self):
        # Simulate Windows Registry getproxies() (which sets http/https without 'no')
        # paired with ProxyOverride rules handled by urllib.request.proxy_bypass().
        proxies = {"http": "http://proxy.corp.test:8080", "https": "http://proxy.corp.test:8080"}

        def fake_bypass(host):
            hostname = host.split(":", 1)[0]
            return hostname in {"127.0.0.1", "localhost"} or hostname.endswith(".ascend.huawei.com")

        with patch("httpx._utils.getproxies", return_value=proxies), \
                patch("urllib.request.proxy_bypass", side_effect=fake_bypass):
            http = build_http_client()
            self.addCleanup(http.close)
            self.assertTrue(bool(http._mounts))
            self.assertIs(http._transport_for_url(httpx.URL("http://models.ascend.huawei.com/v1/chat/completions")),
                          http._transport)
            self.assertIs(http._transport_for_url(httpx.URL("http://127.0.0.1:18080/api/sessions")),
                          http._transport)
            self.assertIsNot(http._transport_for_url(httpx.URL("https://hapi.kurox.cn/api/sessions")),
                             http._transport)

    def test_mid_body_http2_protocol_error_maps_to_hapi_error_and_recovers(self):
        attempt = 0

        def serve_h2(server_sock):
            nonlocal attempt
            attempt += 1
            current_attempt = attempt

            def run_server():
                conn = h2.connection.H2Connection(config=h2.config.H2Configuration(client_side=False))
                conn.initiate_connection()
                server_sock.sendall(conn.data_to_send())
                try:
                    while True:
                        server_sock.settimeout(0.5)
                        data = server_sock.recv(65535)
                        if not data:
                            break
                        for event in conn.receive_data(data):
                            if isinstance(event, h2.events.StreamEnded):
                                sid = event.stream_id
                                conn.send_headers(sid, [(":status", "200"), ("content-type", "application/json")])
                                server_sock.sendall(conn.data_to_send())
                                if current_attempt == 1:
                                    # Send one body byte first; once iter_bytes() consumes it and returns
                                    # WINDOW_UPDATE on stream 1, send a corrupt HTTP/2 frame mid-body.
                                    conn.send_data(sid, b"{", end_stream=False)
                                else:
                                    payload = json.dumps({"sessions": [{"id": "recovered"}]}).encode("utf-8")
                                    conn.send_data(sid, payload, end_stream=True)
                            elif (
                                current_attempt == 1
                                and isinstance(event, h2.events.WindowUpdated)
                                and event.stream_id == 1
                                and event.delta == 1
                            ):
                                server_sock.sendall(b"\x00\x00\x00\x04\x00\x00\x00\x00\x01")
                                return
                        outbound = conn.data_to_send()
                        if outbound:
                            server_sock.sendall(outbound)
                except OSError:
                    pass
                finally:
                    server_sock.close()

            threading.Thread(target=run_server, daemon=True).start()

        backend = _InMemoryH2Backend(serve_h2)
        transport = httpx.HTTPTransport(http2=True, trust_env=False)
        transport._pool = httpcore.ConnectionPool(http2=True, network_backend=backend)
        client = HapiClient("https://hub.example.test/", "test-key", transport=transport)
        self.addCleanup(client.close)
        client.token, client.expires = "jwt", float("inf")

        with self.assertLogs("cross_zone.hapi", level="WARNING") as captured:
            with self.assertRaises(HapiError):
                client.sessions()
        self.assertIn("HTTP body read failed", "\n".join(captured.output))
        self.assertEqual(client.sessions(), [{"id": "recovered"}])
        self.assertEqual(backend.connect_calls, 2)

    def test_real_http2_multiplexes_rest_and_isolates_sse_stream(self):
        rest_streams = []
        sse_streams = []
        both_in_flight = threading.Event()
        first_rest_waiting = threading.Event()
        sse_opened = threading.Event()
        release_sse = threading.Event()
        server_threads = []

        def serve_h2(server_sock):
            def run_server():
                conn = h2.connection.H2Connection(config=h2.config.H2Configuration(client_side=False))
                conn.initiate_connection()
                conn.update_settings({h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: 100})
                server_sock.sendall(conn.data_to_send())
                sse_stream_id = None
                held_get_sid = None
                req_info = {}
                req_bodies = {}
                try:
                    while True:
                        if sse_stream_id is not None and release_sse.is_set():
                            conn.send_data(sse_stream_id, b"", end_stream=True)
                            server_sock.sendall(conn.data_to_send())
                            sse_stream_id = None
                        server_sock.settimeout(0.02)
                        try:
                            data = server_sock.recv(65535)
                        except TimeoutError:
                            continue
                        if not data:
                            break
                        for event in conn.receive_data(data):
                            if isinstance(event, h2.events.RequestReceived):
                                hdrs = {
                                    (k.decode() if isinstance(k, bytes) else k): (
                                        v.decode() if isinstance(v, bytes) else v
                                    )
                                    for k, v in event.headers
                                }
                                req_info[event.stream_id] = hdrs
                                req_bodies[event.stream_id] = bytearray()
                            elif isinstance(event, h2.events.DataReceived):
                                req_bodies[event.stream_id].extend(event.data)
                                conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                            elif isinstance(event, h2.events.StreamEnded):
                                sid = event.stream_id
                                path = req_info[sid][":path"]
                                method = req_info[sid][":method"]
                                if path == "/api/auth":
                                    rest_streams.append(sid)
                                    payload = json.dumps({"token": "h2-jwt"}).encode("utf-8")
                                    conn.send_headers(sid, [(":status", "200"), ("content-type", "application/json")])
                                    conn.send_data(sid, payload, end_stream=True)
                                elif path.startswith("/api/events"):
                                    sse_streams.append(sid)
                                    conn.send_headers(sid, [(":status", "200"), ("content-type", "text/event-stream")])
                                    conn.send_data(sid, b"id: evt-1\ndata: {}\n\n", end_stream=False)
                                    sse_stream_id = sid
                                    sse_opened.set()
                                elif path.startswith("/api/sessions/blue/messages") and method == "GET":
                                    rest_streams.append(sid)
                                    held_get_sid = sid
                                    first_rest_waiting.set()
                                elif path.startswith("/api/sessions/blue/messages") and method == "POST":
                                    rest_streams.append(sid)
                                    both_in_flight.set()
                                    sent = json.loads(req_bodies[sid].decode("utf-8"))
                                    payload = json.dumps({"ok": True, "localId": sent["localId"]}).encode("utf-8")
                                    conn.send_headers(sid, [(":status", "200"), ("content-type", "application/json")])
                                    conn.send_data(sid, payload, end_stream=True)
                                    if held_get_sid is not None:
                                        msg_payload = json.dumps({"messages": [{"seq": 1}]}).encode("utf-8")
                                        conn.send_headers(
                                            held_get_sid, [(":status", "200"), ("content-type", "application/json")]
                                        )
                                        conn.send_data(held_get_sid, msg_payload, end_stream=True)
                                        held_get_sid = None
                        outbound = conn.data_to_send()
                        if outbound:
                            server_sock.sendall(outbound)
                except OSError:
                    pass
                finally:
                    server_sock.close()

            thread = threading.Thread(target=run_server, daemon=True)
            thread.start()
            server_threads.append(thread)

        backend = _InMemoryH2Backend(serve_h2)
        real_pool = httpcore.ConnectionPool
        with patch("httpx.HTTPTransport", wraps=httpx.HTTPTransport), \
                patch(
                    "httpcore.ConnectionPool",
                    side_effect=lambda *args, **kwargs: real_pool(*args, **{**kwargs, "network_backend": backend}),
                ):
            client = HapiClient("https://hub.example.test/", "test-key")
            stop = threading.Event()
            wake = threading.Event()
            listener = threading.Thread(target=client.listen, args=("blue", wake, stop), daemon=True)
            get_result = {}
            try:
                with self.assertLogs("cross_zone.hapi", level="DEBUG") as captured:
                    client.authenticate()
                    listener.start()
                    self.assertTrue(sse_opened.wait(3) and wake.wait(3), "SSE stream did not deliver event over HTTP/2")
                    # Start GET messages on stream 3 (server holds response until POST arrives on stream 5),
                    # proving concurrent HTTP/2 stream multiplexing over a single REST connection.
                    getter = threading.Thread(target=lambda: get_result.update(client.messages("blue", limit=1)))
                    getter.start()
                    self.assertTrue(first_rest_waiting.wait(3), "first REST stream did not arrive")
                    self.assertEqual(client.send("blue", "hello", "evt-1"), {"ok": True, "localId": "evt-1"})
                    getter.join(3)
                    # Exercise real shutdown order: stop.set() + client.close() while
                    # the HTTP/2 SSE stream is still open without server end_stream.
                    stop.set()
                    client.close()
                    listener.join(3)
            finally:
                stop.set()
                release_sse.set()
                client.close()
                for thread in server_threads:
                    thread.join(2)

        self.assertTrue(both_in_flight.is_set())
        self.assertEqual(get_result, {"messages": [{"seq": 1}]})
        self.assertFalse(listener.is_alive())
        self.assertTrue(wake.is_set())
        # One HTTP/2 connection for multiplexed REST (streams 1, 3, 5) + one isolated HTTP/2 connection for SSE.
        self.assertEqual(backend.connect_calls, 2)
        self.assertEqual(rest_streams, [1, 3, 5])
        self.assertEqual(sse_streams, [1])
        self.assertIn("protocol=HTTP/2", "\n".join(captured.output))

    def test_http11_fallback_reuses_keepalive_connection(self):
        client_ports = []

        class KeepAliveHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _reply(self, payload):
                client_ports.append(self.client_address[1])
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                if self.path == "/api/auth":
                    self._reply({"token": "http11-jwt"})
                else:
                    self._reply({"ok": True})

            def do_GET(self):
                if self.path == "/api/sessions":
                    self._reply({"sessions": [{"id": "blue"}]})
                else:
                    self._reply({"messages": []})

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        client = HapiClient(
            f"http://127.0.0.1:{server.server_port}/",
            "test-key",
            transport=httpx.HTTPTransport(http2=True, trust_env=False),
        )
        try:
            with self.assertLogs("cross_zone.hapi", level="DEBUG") as captured:
                self.assertEqual(client.sessions(), [{"id": "blue"}])
                self.assertEqual(client.messages("blue", limit=1), {"messages": []})
                self.assertEqual(client.send("blue", "hello", "evt-1"), {"ok": True})
        finally:
            client.close()
            server.shutdown()
            server.server_close()
            thread.join(2)

        self.assertEqual(len(client_ports), 4)
        self.assertEqual(len(set(client_ports)), 1)
        self.assertIn("protocol=HTTP/1.1", "\n".join(captured.output))

    def test_proxy_warning_check_url_matches_hotfix19_vectors(self):
        cases = [
            (
                "http://proxy-warn.example.test:9421/proxycontrolwarn/httpwarning_3318.html"
                "?ori_url=aHR0cHM6Ly9odWIuZXhhbXBsZS50ZXN0&uid=0",
                "3156537e9ea0d59828cbb051159e1df5",
                "3318",
                "0",
                "cyVGOGU4JTJCJUZDWSVBQyU3QiUxRSVCMyUyOCVGM1olQTklRDQlQkYlMjgxVFMlRjYlM0QlOEUlREYlQzYlQjMlRjhDJTI0JTFEJUE2JUZGJTIyJTAxJUUwJTk3JUYyQSU4OCU5N2ptJTk4JUIzRiVCMSVGNCVFRjIlMTElRjQlQjMlQzJZJTVDVyUxNiU3RFAlOEYlRTIlOTclQTQlRjMlOUUlRkQlRUElQzMuJUQxJUZFJTBGJTJBJUQ1KyUwQjQlRDElRDYlM0YlOEUlQzUlODglM0JCJUM5JUNFJTlGTiVGREIlRjMlMjQ5JUZDJUU3diVGREglRTN6JUY5JUZFJTA3diUzRCU4OCUwMyUwRSVGMSVFQyU4MyVBNnElOTBLaiVGMSUxQyVGRmYlQTklRjhvJUEyJTdEJTlDJUJGJTlFNSUwQQ==",
            ),
            (
                "http://proxy-warn.example.test:9421/proxycontrolwarn/httpwarning_2970.html"
                "?ori_url=aHR0cHM6Ly9odWIuZXhhbXBsZS50ZXN0L2FwaS9hdXRo&uid=42",
                "0123456789abcdef0123456789abcdef",
                "2970",
                "42",
                "cyVGOGU4JTJCJUZDWSVBQyU3QiUxRSVCMyUyOCVGM1olQTklRDQlQkYlMjgxVFMlRjYlM0QlOEUlREYlQzYlQjMlRjhDJTI0JTFEJUE2JUZGJTIyJTAxJUUwJTk3JUYyQSU4OCU5N2ptJTk4JUIzRiVCMSVGNCVFRjIlMTElRjQlQjMlQTIlRUQlOUNHeiUyOSUxOCVBM1YlM0QlRkMlMkYlMTZhJUJDNyVFRSUyOSUyQyUyN2YlMEQrJUZGJTkyJUU3JUQ0JUUzJThFJUVEJUZBJUQzQiVDMSVGQyVERjIlRTUlRTIlMUIlM0UlQURGJUE3JUJFNSVDMCVDQiUxQyUxOWQlMDclMEElREQlNDAlRUIlMEUlRTlWN24lREQlOEElQjNidVQlRDclRkElM0QlOTglMTMlQTIlRDElRkNzViU4MSU2MCVCQiU5QSUyMSUxRSVDRiVFMiUzRCUwOCU5RlIlOERsJUFGJThFLTg=",
            ),
        ]
        for warn_url, sid, pid, uid, expected_token in cases:
            with self.subTest(pid=pid):
                self.assertEqual(
                    _build_proxy_warning_check_url(warn_url, sid, pid, uid),
                    "http://proxy-warn.example.test:9421/proxycontrolwarn/check?" + expected_token,
                )

    def test_proxy_warning_redirect_auto_confirms_and_retries_without_leaking_credentials(self):
        ori = base64.b64encode(b"https://hub.example.test/api/sessions/blue/messages").decode("ascii")
        warn_url = f"http://proxy-warn.example.test:9421/proxycontrolwarn/httpwarning_3318.html?ori_url={ori}&uid=0"
        expected_check = _build_proxy_warning_check_url(
            warn_url, "3156537e9ea0d59828cbb051159e1df5", "3318", "0"
        )
        client, requests = self.make_client(
            "https://hub.example.test/",
            replies=[
                httpx.Response(302, headers={"Location": warn_url, "Server": "netentsec"}),
                html_response(WARNING_HTML),
                html_response(""),
                json_response({"ok": True}),
            ],
        )
        client.token = "secret-jwt"
        client.expires = float("inf")
        with self.assertLogs(level="DEBUG") as captured:
            result = client.send("blue", "hello", "evt-1")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(
            [str(req.url) for req in requests],
            [
                "https://hub.example.test/api/sessions/blue/messages",
                warn_url,
                expected_check,
                "https://hub.example.test/api/sessions/blue/messages",
            ],
        )
        warn_req, check_req, retry_req = requests[1], requests[2], requests[3]
        for req in (warn_req, check_req):
            self.assertEqual(req.method, "GET")
            self.assertEqual(req.content, b"")
            self.assertIsNone(req.headers.get("Authorization"))
            self.assertEqual(req.headers.get("User-Agent"), USER_AGENT)
        self.assertEqual(check_req.headers.get("Referer"), warn_url)
        self.assertEqual(retry_req.method, "POST")
        self.assertEqual(retry_req.headers.get("Authorization"), "Bearer secret-jwt")
        self.assertEqual(
            json.loads(retry_req.content),
            {"text": "hello", "localId": "evt-1", "deliveryMode": "queue"},
        )
        logs = "\n".join(captured.output)
        self.assertIn("Proxy risk warning confirmed for host=hub.example.test", logs)
        for secret in ("test-key", "secret-jwt", "3156537e9ea0d59828cbb051159e1df5", expected_check.split("?")[1]):
            self.assertNotIn(secret, logs)

    def test_proxy_warning_ignores_unrelated_or_mismatched_redirects(self):
        other_ori = base64.b64encode(b"https://other.example/api/sessions").decode("ascii")
        locations = [
            "https://other.example/login",
            f"http://proxy-warn.example.test:9421/proxycontrolwarn/httpwarning_3318.html?ori_url={other_ori}&uid=0",
            "http://proxy-warn.example.test:9421/proxycontrolwarn/httpwarning_3318.html?uid=0",
            f"http://proxy-warn.example.test:9421/proxycontrolwarn/check?ori_url={base64.b64encode(b'https://hub.example.test/').decode()}",
        ]
        for loc in locations:
            with self.subTest(location=loc):
                client, requests = self.make_client(
                    "https://hub.example.test/",
                    replies=[httpx.Response(302, headers={"Location": loc})],
                )
                client.token = "jwt"
                client.expires = float("inf")
                with self.assertLogs("cross_zone.hapi", level="WARNING"), self.assertRaises(HapiError) as raised:
                    client.sessions()
                self.assertEqual(raised.exception.status, 302)
                self.assertEqual(len(requests), 1)

    def test_proxy_warning_without_continue_button_or_repeated_redirect_stops_safely(self):
        ori = base64.b64encode(b"https://hub.example.test/api/sessions").decode("ascii")
        warn_url = f"http://proxy-warn.example.test:9421/proxycontrolwarn/httpwarning_3318.html?ori_url={ori}&uid=0"

        # Hard-block page without continueBtn must not send /check or retry Hub.
        client, requests = self.make_client(
            "https://hub.example.test/",
            replies=[
                httpx.Response(302, headers={"Location": warn_url}),
                html_response(
                    "<html><body><input id='sessionid' value='abc'><input id='pid' value='1'><input id='uid' value='0'>Blocked</body></html>"
                ),
            ],
        )
        client.token = "jwt"
        client.expires = float("inf")
        with self.assertLogs("cross_zone.hapi", level="WARNING"), self.assertRaises(HapiError) as raised:
            client.sessions()
        self.assertEqual(raised.exception.status, 302)
        self.assertEqual([str(req.url) for req in requests], ["https://hub.example.test/api/sessions", warn_url])

        # Repeated 302 after confirmation must not loop.
        client, requests = self.make_client(
            "https://hub.example.test/",
            replies=[
                httpx.Response(302, headers={"Location": warn_url}),
                html_response(WARNING_HTML),
                html_response(""),
                httpx.Response(302, headers={"Location": warn_url}),
            ],
        )
        client.token = "jwt"
        client.expires = float("inf")
        with self.assertLogs("cross_zone.hapi", level="WARNING"), self.assertRaises(HapiError) as raised:
            client.sessions()
        self.assertEqual(raised.exception.status, 302)
        self.assertEqual(len(requests), 4)

    def test_proxy_warning_concurrent_redirects_confirm_only_once(self):
        ori = base64.b64encode(b"https://hub.example.test/api/sessions").decode("ascii")
        warn_url = f"http://proxy-warn.example.test:9421/proxycontrolwarn/httpwarning_3318.html?ori_url={ori}&uid=0"
        both_redirected = threading.Barrier(2)
        confirmed = threading.Event()
        check_calls = 0
        lock = threading.Lock()

        def handler(req):
            nonlocal check_calls
            url = str(req.url)
            if url == "https://hub.example.test/api/sessions":
                if not confirmed.is_set():
                    both_redirected.wait(timeout=5)
                    return httpx.Response(302, headers={"Location": warn_url})
                return json_response({"sessions": [{"id": "ok"}]})
            if url == warn_url:
                return html_response(WARNING_HTML)
            if "/proxycontrolwarn/check?" in url:
                with lock:
                    check_calls += 1
                confirmed.set()
                return html_response("")
            raise AssertionError(f"Unexpected URL: {url}")

        client, _ = self.make_client("https://hub.example.test/", replies=handler)
        client.token = "jwt"
        client.expires = float("inf")
        results = []
        errors = []

        def worker():
            try:
                results.append(client.sessions())
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(5)
        t2.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(results, [[{"id": "ok"}], [{"id": "ok"}]])
        self.assertEqual(check_calls, 1)
