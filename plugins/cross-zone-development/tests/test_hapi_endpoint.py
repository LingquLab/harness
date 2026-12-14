import io
import json
import unittest
import urllib.error
from unittest.mock import Mock

from cross_zone.hapi import HapiClient, HapiError


def response(value):
    return io.BytesIO(json.dumps(value).encode())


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
        for error, status in ((urllib.error.URLError("unreachable"), None),
                              (urllib.error.HTTPError("https://hapi.kurox.cn/api/auth",
                                                      530, "unavailable", {}, None), 530)):
            with self.subTest(status=status):
                self.client.opener.open.reset_mock()
                self.client.opener.open.side_effect = error
                with self.assertLogs("cross_zone.hapi", level="WARNING") as captured, self.assertRaises(HapiError) as raised:
                    self.client.authenticate()
                self.assertIn("host=hapi.kurox.cn", "\n".join(captured.output))
                self.assertEqual(raised.exception.status, status)
                self.assertEqual(self.urls(), ["https://hapi.kurox.cn/api/auth"])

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
