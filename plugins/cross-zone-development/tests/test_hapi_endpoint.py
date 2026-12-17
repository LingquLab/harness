import base64
import io
import json
import threading
import unittest
import urllib.error
from unittest.mock import Mock

from cross_zone import USER_AGENT
from cross_zone.hapi import HapiClient, HapiError, _build_proxy_warning_check_url


def response(value):
    return io.BytesIO(json.dumps(value).encode())


def html_response(text):
    return io.BytesIO(text.encode("utf-8"))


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


class HubEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = HapiClient("https://hapi.kurox.cn/", "test-key")
        self.client.opener = Mock()

    def urls(self):
        return [call.args[0].full_url for call in self.client.opener.open.call_args_list]

    def test_auth_rest_and_send_use_configured_hub(self):
        self.client.opener.open.side_effect = [response({"token": "jwt"}),
                                               response({"sessions": []}), response({"ok": True})]
        self.assertEqual(self.client.sessions(), [])
        self.client.send("blue", "result", "stable-id")
        self.assertEqual(self.urls(), ["https://hapi.kurox.cn/api/auth",
                                       "https://hapi.kurox.cn/api/sessions",
                                       "https://hapi.kurox.cn/api/sessions/blue/messages"])
        request = self.client.opener.open.call_args.args[0]
        self.assertEqual(json.loads(request.data),
                         {"text": "result", "localId": "stable-id", "deliveryMode": "queue"})
        self.assertEqual(request.get_header("Authorization"), "Bearer jwt")

    def test_response_body_timeouts_are_hapi_errors(self):
        for operation, authenticate_first in (
            (self.client.authenticate, False),
            (lambda: self.client.messages("blue", limit=1), True),
            (lambda: self.client.send("blue", "result", "stable-id"), True),
        ):
            with self.subTest(operation=operation):
                self.client.token = None
                stalled = response({})
                stalled.read = Mock(side_effect=TimeoutError("The read operation timed out"))
                replies = [response({"token": "jwt"}), stalled] if authenticate_first else [stalled]
                self.client.opener.open.reset_mock()
                self.client.opener.open.side_effect = replies
                with self.assertLogs("cross_zone.hapi", level="WARNING") as logs:
                    with self.assertRaises(HapiError):
                        operation()
                self.assertIn("HTTP body read failed", "\n".join(logs.output))
                self.assertTrue(stalled.closed)
                self.assertEqual(self.client.opener.open.call_count, len(replies))

    def test_configured_delivery_mode_is_sent_without_queue_fallback(self):
        for mode in ("queue", "auto", "steer"):
            with self.subTest(mode=mode):
                client = HapiClient("https://example.test/", "test-key", delivery_mode=mode)
                client.token, client.expires = "jwt", float("inf")
                client.opener = Mock()
                client.opener.open.side_effect = [
                    urllib.error.HTTPError("https://example.test/api/sessions/blue/messages",
                                           409, "delivery rejected", {}, None),
                    response({"ok": True}),
                ]
                with self.assertLogs("cross_zone.hapi", level="WARNING"), self.assertRaises(HapiError):
                    client.send("blue", "result", "stable-id")
                self.assertEqual(client.opener.open.call_count, 1)
                client.send("blue", "result", "stable-id")
                for call in client.opener.open.call_args_list:
                    self.assertEqual(json.loads(call.args[0].data),
                                     {"text": "result", "localId": "stable-id", "deliveryMode": mode})

    def test_event_stream_uses_configured_hub(self):
        stream = io.BytesIO(b"data: {}\n\n")
        self.client.opener.open.return_value = stream
        self.assertIs(self.client._open("events?sessionId=blue", timeout=30), stream)
        self.assertEqual(self.urls(), ["https://hapi.kurox.cn/api/events?sessionId=blue"])
        self.assertEqual(self.client.opener.open.call_args.kwargs["timeout"], 30)

    def test_failure_does_not_switch_hosts(self):
        for error, status, level in (
            (urllib.error.URLError("unreachable"), None, "DEBUG"),
            (urllib.error.HTTPError("https://hapi.kurox.cn/api/auth", 530, "unavailable", {}, None), 530, "WARNING"),
        ):
            with self.subTest(status=status):
                self.client.opener.open.reset_mock()
                self.client.opener.open.side_effect = error
                with self.assertLogs("cross_zone.hapi", level=level) as captured, self.assertRaises(HapiError) as raised:
                    self.client.authenticate()
                self.assertIn("host=hapi.kurox.cn", "\n".join(captured.output))
                self.assertEqual(raised.exception.status, status)
                self.assertEqual(self.urls(), ["https://hapi.kurox.cn/api/auth"])

    def test_url_error_warns_only_after_three_consecutive_failures_and_resets_on_recovery(self):
        self.client.token, self.client.expires = "jwt", float("inf")
        self.client.opener.open.side_effect = [
            urllib.error.URLError("transient-1"),
            urllib.error.URLError("transient-2"),
            urllib.error.URLError("transient-3"),
            response({"messages": []}),
            urllib.error.URLError("transient-after-recovery"),
        ]
        for expected_streak in (1, 2):
            with self.assertLogs("cross_zone.hapi", level="DEBUG") as captured, self.assertRaises(HapiError) as raised:
                self.client.messages("blue", limit=1)
            self.assertEqual(raised.exception.consecutive_failures, expected_streak)
            self.assertFalse([line for line in captured.output if line.startswith("WARNING:")])
            self.assertTrue(any(f"consecutive_failures={expected_streak}" in line for line in captured.output))

        with self.assertLogs("cross_zone.hapi", level="WARNING") as captured, self.assertRaises(HapiError) as raised:
            self.client.messages("blue", limit=1)
        self.assertEqual(raised.exception.consecutive_failures, 3)
        self.assertIn("consecutive_failures=3", "\n".join(captured.output))

        self.assertEqual(self.client.messages("blue", limit=1), {"messages": []})
        with self.assertLogs("cross_zone.hapi", level="DEBUG") as captured, self.assertRaises(HapiError) as raised:
            self.client.messages("blue", limit=1)
        self.assertEqual(raised.exception.consecutive_failures, 1)
        self.assertFalse([line for line in captured.output if line.startswith("WARNING:")])

    def test_debug_timings_do_not_log_credentials_or_bodies(self):
        self.client.opener.open.side_effect = [response({"token": "private-response-token"}),
                                               response({"ok": "private-response-body"})]
        with self.assertLogs("cross_zone.hapi", level="DEBUG") as captured:
            self.client.send("blue", "private-request-body", "event-1")
        logs = "\n".join(captured.output)
        self.assertIn("HTTP begin", logs)
        self.assertIn("HTTP headers", logs)
        self.assertIn("HTTP body end", logs)
        self.assertIn("route=messages", logs)
        self.assertIn("elapsed_ms=", logs)
        for secret in ("test-key", "private-response-token", "private-response-body", "private-request-body"):
            self.assertNotIn(secret, logs)

    def test_message_logs_identify_session_and_page_direction_without_query_values(self):
        session = "19146292-52a4-4094-9cd5-6086b0c3ec05"
        for query, direction in (({}, "latest"), ({"afterSeq": 1}, "after"), ({"beforeSeq": 2}, "before")):
            with self.subTest(direction=direction):
                self.client.opener.open.side_effect = [response({"token": "jwt"}), response({"messages": []})]
                self.client.token = None
                with self.assertLogs("cross_zone.hapi", level="DEBUG") as captured:
                    self.client.messages(session, **query, private="private-query-value")
                logs = "\n".join(captured.output)
                self.assertIn("route=messages session=" + session + " direction=" + direction, logs)
                self.assertNotIn("private-query-value", logs)

    def test_sessions_preserve_configured_urls(self):
        for base, expected in (("https://hapi-cf.kurox.cn/", "https://hapi-cf.kurox.cn/api/"),
                               ("https://hapi.kurox.cn/prefix/", "https://hapi.kurox.cn/prefix/api/"),
                               ("https://hapi.kurox.cn:443/", "https://hapi.kurox.cn:443/api/"),
                               ("https://example.test/prefix/", "https://example.test/prefix/api/")):
            with self.subTest(base=base):
                client = HapiClient(base, "test-key")
                client.opener = Mock()
                client.opener.open.return_value = response({"sessions": []})
                client.token = "jwt"
                client.expires = float("inf")
                client.sessions()
                self.assertEqual(client.opener.open.call_args.args[0].full_url, expected + "sessions")
                self.assertEqual(client.base, base + "api/")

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
        client = HapiClient("https://hub.example.test/", "test-key")
        client.opener = Mock()
        client.token = "secret-jwt"
        client.expires = float("inf")
        ori = base64.b64encode(b"https://hub.example.test/api/sessions/blue/messages").decode("ascii")
        warn_url = f"http://proxy-warn.example.test:9421/proxycontrolwarn/httpwarning_3318.html?ori_url={ori}&uid=0"
        expected_check = _build_proxy_warning_check_url(
            warn_url, "3156537e9ea0d59828cbb051159e1df5", "3318", "0"
        )
        client.opener.open.side_effect = [
            urllib.error.HTTPError(
                "https://hub.example.test/api/sessions/blue/messages",
                302,
                "Found",
                {"Location": warn_url, "Server": "netentsec"},
                None,
            ),
            html_response(WARNING_HTML),
            html_response(""),
            response({"ok": True}),
        ]
        with self.assertLogs("cross_zone.hapi", level="DEBUG") as captured:
            result = client.send("blue", "hello", "evt-1")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(
            [call.args[0].full_url for call in client.opener.open.call_args_list],
            [
                "https://hub.example.test/api/sessions/blue/messages",
                warn_url,
                expected_check,
                "https://hub.example.test/api/sessions/blue/messages",
            ],
        )
        warn_req = client.opener.open.call_args_list[1].args[0]
        check_req = client.opener.open.call_args_list[2].args[0]
        retry_req = client.opener.open.call_args_list[3].args[0]
        for req in (warn_req, check_req):
            self.assertEqual(req.get_method(), "GET")
            self.assertIsNone(req.data)
            self.assertIsNone(req.get_header("Authorization"))
            self.assertEqual(req.get_header("User-agent"), USER_AGENT)
        self.assertEqual(check_req.get_header("Referer"), warn_url)
        self.assertEqual(retry_req.get_method(), "POST")
        self.assertEqual(retry_req.get_header("Authorization"), "Bearer secret-jwt")
        self.assertEqual(
            json.loads(retry_req.data),
            {"text": "hello", "localId": "evt-1", "deliveryMode": "queue"},
        )
        logs = "\n".join(captured.output)
        self.assertIn("Proxy risk warning confirmed for host=hub.example.test", logs)
        for secret in ("test-key", "secret-jwt", "3156537e9ea0d59828cbb051159e1df5", expected_check.split("?")[1]):
            self.assertNotIn(secret, logs)

    def test_proxy_warning_ignores_unrelated_or_mismatched_redirects(self):
        client = HapiClient("https://hub.example.test/", "test-key")
        client.opener = Mock()
        client.token = "jwt"
        client.expires = float("inf")
        other_ori = base64.b64encode(b"https://other.example/api/sessions").decode("ascii")
        locations = [
            "https://other.example/login",
            f"http://proxy-warn.example.test:9421/proxycontrolwarn/httpwarning_3318.html?ori_url={other_ori}&uid=0",
            "http://proxy-warn.example.test:9421/proxycontrolwarn/httpwarning_3318.html?uid=0",
            f"http://proxy-warn.example.test:9421/proxycontrolwarn/check?ori_url={base64.b64encode(b'https://hub.example.test/').decode()}",
        ]
        for loc in locations:
            with self.subTest(location=loc):
                client.opener.open.reset_mock()
                client.opener.open.side_effect = urllib.error.HTTPError(
                    "https://hub.example.test/api/sessions", 302, "Found", {"Location": loc}, None
                )
                with self.assertLogs("cross_zone.hapi", level="WARNING"), self.assertRaises(HapiError) as raised:
                    client.sessions()
                self.assertEqual(raised.exception.status, 302)
                self.assertEqual(client.opener.open.call_count, 1)

    def test_proxy_warning_without_continue_button_or_repeated_redirect_stops_safely(self):
        client = HapiClient("https://hub.example.test/", "test-key")
        client.opener = Mock()
        client.token = "jwt"
        client.expires = float("inf")
        ori = base64.b64encode(b"https://hub.example.test/api/sessions").decode("ascii")
        warn_url = f"http://proxy-warn.example.test:9421/proxycontrolwarn/httpwarning_3318.html?ori_url={ori}&uid=0"

        # Hard-block page without continueBtn must not send /check or retry Hub.
        client.opener.open.side_effect = [
            urllib.error.HTTPError("https://hub.example.test/api/sessions", 302, "Found", {"Location": warn_url}, None),
            html_response("<html><body><input id='sessionid' value='abc'><input id='pid' value='1'><input id='uid' value='0'>Blocked</body></html>"),
        ]
        with self.assertLogs("cross_zone.hapi", level="WARNING"), self.assertRaises(HapiError) as raised:
            client.sessions()
        self.assertEqual(raised.exception.status, 302)
        self.assertEqual(
            [call.args[0].full_url for call in client.opener.open.call_args_list],
            ["https://hub.example.test/api/sessions", warn_url],
        )

        # Repeated 302 after confirmation must not loop.
        client.opener.open.reset_mock()
        client.opener.open.side_effect = [
            urllib.error.HTTPError("https://hub.example.test/api/sessions", 302, "Found", {"Location": warn_url}, None),
            html_response(WARNING_HTML),
            html_response(""),
            urllib.error.HTTPError("https://hub.example.test/api/sessions", 302, "Found", {"Location": warn_url}, None),
        ]
        with self.assertLogs("cross_zone.hapi", level="WARNING"), self.assertRaises(HapiError) as raised:
            client.sessions()
        self.assertEqual(raised.exception.status, 302)
        self.assertEqual(client.opener.open.call_count, 4)

    def test_proxy_warning_concurrent_redirects_confirm_only_once(self):
        client = HapiClient("https://hub.example.test/", "test-key")
        client.opener = Mock()
        client.token = "jwt"
        client.expires = float("inf")
        ori = base64.b64encode(b"https://hub.example.test/api/sessions").decode("ascii")
        warn_url = f"http://proxy-warn.example.test:9421/proxycontrolwarn/httpwarning_3318.html?ori_url={ori}&uid=0"
        both_redirected = threading.Barrier(2)
        confirmed = threading.Event()
        check_calls = 0
        lock = threading.Lock()

        def fake_open(req, timeout=None):
            nonlocal check_calls
            if req.full_url == "https://hub.example.test/api/sessions":
                if not confirmed.is_set():
                    both_redirected.wait(timeout=5)
                    raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": warn_url}, None)
                return response({"sessions": [{"id": "ok"}]})
            if req.full_url == warn_url:
                return html_response(WARNING_HTML)
            if "/proxycontrolwarn/check?" in req.full_url:
                with lock:
                    check_calls += 1
                confirmed.set()
                return html_response("")
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        client.opener.open.side_effect = fake_open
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
