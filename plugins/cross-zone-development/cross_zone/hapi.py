"""Prefix-preserving HTTP client. Credentials are never placed in URLs or logs."""

import base64
from html.parser import HTMLParser
from http.client import HTTPException
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import USER_AGENT

LOG = logging.getLogger(__name__)
TRANSIENT_FAILURE_WARN_THRESHOLD = 3
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_PROXY_WARNING_PREFIX = "/proxycontrolwarn/"
_PROXY_WARNING_CHECK_PATH = "/proxycontrolwarn/check"
_PROXY_WARNING_PAGE_LIMIT = 256 * 1024
_PROXY_WARNING_CHECK_LIMIT = 64 * 1024


class HapiError(RuntimeError):
    def __init__(self, status=None, *, consecutive_failures=None, route=None, method=None):
        self.status = status
        self.consecutive_failures = consecutive_failures
        self.route, self.method = route, method
        super().__init__(f"HAPI HTTP {status}" if status else "HAPI connection/protocol failure")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _ProxyWarningParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inputs = {}
        self.has_continue_btn = False

    def handle_starttag(self, tag, attrs):
        attr_map = {key.lower(): value for key, value in attrs if key}
        elem_id = attr_map.get("id")
        if elem_id == "continueBtn":
            self.has_continue_btn = True
        if tag.lower() == "input" and elem_id in ("sessionid", "pid", "uid"):
            self.inputs[elem_id] = attr_map.get("value") or ""


def _header_value(headers, name):
    if not headers:
        return None
    if hasattr(headers, "get") and not isinstance(headers, dict):
        return headers.get(name)
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def _raw_query_param(query, name):
    """Preserve raw query values (without '+' decoding) to match warning_hotfix19.js."""
    for part in query.split("&"):
        key, sep, value = part.partition("=")
        if sep and key == name:
            return value
    return ""


def _decode_base64_url(value):
    cleaned = value.replace("-", "+").replace("_", "/")
    cleaned = re.sub(r"[^A-Za-z0-9+/]", "", cleaned)
    if not cleaned:
        return None
    padding = "=" * (-len(cleaned) % 4)
    try:
        return base64.b64decode(cleaned + padding).decode("utf-8")
    except (ValueError, UnicodeError):
        return None


def _is_proxy_warning_redirect(location, target_host):
    if not isinstance(location, str) or not location or not target_host:
        return False
    parsed = urllib.parse.urlsplit(location)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        return False
    if not parsed.path.startswith(_PROXY_WARNING_PREFIX) or parsed.path == _PROXY_WARNING_CHECK_PATH:
        return False
    ori_url_raw = _raw_query_param(parsed.query, "ori_url")
    if not ori_url_raw:
        return False
    decoded_ori = _decode_base64_url(ori_url_raw)
    if not decoded_ori:
        return False
    ori_parsed = urllib.parse.urlsplit(decoded_ori)
    return (
        ori_parsed.scheme in ("http", "https")
        and bool(ori_parsed.hostname)
        and ori_parsed.hostname.casefold() == target_host.casefold()
    )


def _bit_reverse_byte(value):
    return (
        ((value & 1) << 7)
        | ((value & 2) << 5)
        | ((value & 4) << 3)
        | ((value & 8) << 1)
        | ((value & 16) >> 1)
        | ((value & 32) >> 3)
        | ((value & 64) >> 5)
        | ((value & 128) >> 7)
    )


def _encode_warning_char(code):
    if code == 0x20:
        return "+"
    if (
        (code < ord("0") and code not in (ord("-"), ord(".")))
        or (ord("9") < code < ord("A"))
        or (ord("Z") < code < ord("a") and code != ord("_"))
        or code > ord("z")
    ):
        return f"%{code:02X}"
    return chr(code)


def _obfuscate_warning_payload(text):
    return "".join(
        _encode_warning_char(53 ^ _bit_reverse_byte(ord(ch)) ^ (index & 0xFF))
        for index, ch in enumerate(text)
    )


def _parse_proxy_warning_page(html_text, warning_url):
    parser = _ProxyWarningParser()
    parser.feed(html_text)
    parser.close()
    if not parser.has_continue_btn:
        raise ValueError("missing continueBtn in proxy warning page")
    session_id = parser.inputs.get("sessionid", "")
    pid = parser.inputs.get("pid", "")
    uid = parser.inputs.get("uid")
    if uid is None:
        uid = _raw_query_param(urllib.parse.urlsplit(warning_url).query, "uid")
    if not session_id or not pid or uid == "":
        raise ValueError("missing required inputs in proxy warning page")
    return session_id, pid, uid


def _build_proxy_warning_check_url(warning_url, session_id, pid, uid):
    parsed = urllib.parse.urlsplit(warning_url)
    ori_url = _raw_query_param(parsed.query, "ori_url")
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not ori_url:
        raise ValueError("incomplete proxy warning URL")
    raw = f"ori_url={ori_url}&sessionid={session_id}&pid={pid}&uid={uid}"
    first = base64.b64encode(raw.encode("utf-8")).decode("ascii")
    obfuscated = _obfuscate_warning_payload(first)
    token = base64.b64encode(obfuscated.encode("utf-8")).decode("ascii")
    return f"{parsed.scheme}://{parsed.netloc}{_PROXY_WARNING_CHECK_PATH}?{token}"


class HapiClient:
    def __init__(self, base_url, access_key, timeout=20, *, delivery_mode="queue"):
        if delivery_mode not in ("queue", "auto", "steer"):
            raise ValueError("delivery_mode must be queue, auto or steer")
        self.base = base_url.rstrip("/") + "/api/"
        self.access_key = access_key
        self.delivery_mode = delivery_mode
        self.timeout = timeout
        self.token = None
        self.expires = 0
        self.auth_lock = threading.Lock()
        self.url_error_lock = threading.Lock()
        self.consecutive_url_errors = {}
        self.proxy_warning_lock = threading.Lock()
        self._proxy_warning_confirmed_at = 0.0
        self.opener = urllib.request.build_opener(NoRedirect())
        LOG.info("Hub endpoint: host=%s", urllib.parse.urlsplit(self.base).hostname)

    def _confirm_proxy_warning(self, warning_url, host, *, failed_at, timeout):
        with self.proxy_warning_lock:
            if self._proxy_warning_confirmed_at >= failed_at:
                LOG.debug("Proxy risk warning already confirmed concurrently for host=%s; retrying", host)
                return True
            confirm_timeout = min(timeout, 20)
            LOG.warning("Proxy risk warning intercepted Hub request for host=%s; confirming automatically", host)
            try:
                page_req = urllib.request.Request(
                    warning_url,
                    method="GET",
                    headers={"User-Agent": USER_AGENT},
                )
                with self.opener.open(page_req, timeout=confirm_timeout) as page_resp:
                    raw_html = page_resp.read(_PROXY_WARNING_PAGE_LIMIT + 1)
                if len(raw_html) > _PROXY_WARNING_PAGE_LIMIT:
                    raise ValueError("proxy warning page exceeds size limit")
                session_id, pid, uid = _parse_proxy_warning_page(
                    raw_html.decode("utf-8", errors="replace"), warning_url
                )
                check_url = _build_proxy_warning_check_url(warning_url, session_id, pid, uid)
                check_req = urllib.request.Request(
                    check_url,
                    method="GET",
                    headers={"User-Agent": USER_AGENT, "Referer": warning_url},
                )
                with self.opener.open(check_req, timeout=confirm_timeout) as check_resp:
                    check_resp.read(_PROXY_WARNING_CHECK_LIMIT)
            except urllib.error.HTTPError as exc:
                status = exc.code
                exc.close()
                LOG.warning("Proxy risk warning confirmation failed for host=%s status=%s", host, status)
                return False
            except (OSError, HTTPException, urllib.error.URLError, ValueError) as exc:
                LOG.warning("Proxy risk warning confirmation failed for host=%s error=%s", host, type(exc).__name__)
                return False
            self._proxy_warning_confirmed_at = time.monotonic()
            LOG.info("Proxy risk warning confirmed for host=%s; retrying Hub request", host)
            return True

    def _open(self, path, method="GET", body=None, headers=None, timeout=None):
        encoded_body = None if body is None else json.dumps(body).encode("utf-8")
        request_headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT, **(headers or {})}
        url = self.base + path
        route_path = path.split("?")[0]
        route = "messages" if route_path.endswith("/messages") else route_path
        if route not in {"auth", "sessions", "events", "messages"}:
            route = "other"
        match = re.fullmatch(r"sessions/([0-9a-fA-F-]{36})/messages", route_path)
        session = match.group(1) if match else "-"
        query = urllib.parse.parse_qs(path.partition("?")[2])
        direction = "after" if "afterSeq" in query else "before" if "beforeSeq" in query else "latest"
        host = urllib.parse.urlsplit(url).hostname
        effective_timeout = timeout or self.timeout
        for attempt in range(2):
            request = urllib.request.Request(
                url,
                data=encoded_body,
                method=method,
                headers=dict(request_headers),
            )
            started = time.monotonic()
            trace = id(request)
            LOG.debug("HTTP begin trace=%s method=%s host=%s route=%s session=%s direction=%s timeout=%s thread=%s",
                      trace, method, host, route, session, direction,
                      effective_timeout, threading.current_thread().name)
            try:
                response = self.opener.open(request, timeout=effective_timeout)
                with self.url_error_lock:
                    self.consecutive_url_errors.pop(route, None)
                LOG.debug("HTTP headers trace=%s response=%s elapsed_ms=%.1f", trace, id(response),
                          (time.monotonic() - started) * 1000)
                return response
            except urllib.error.HTTPError as exc:
                status = exc.code
                location = _header_value(exc.headers, "Location")
                exc.close()
                with self.url_error_lock:
                    self.consecutive_url_errors.pop(route, None)
                if (
                    attempt == 0
                    and status in _REDIRECT_STATUSES
                    and _is_proxy_warning_redirect(location, host)
                    and self._confirm_proxy_warning(location, host, failed_at=started, timeout=effective_timeout)
                ):
                    continue
                LOG.warning("HTTP failed trace=%s host=%s method=%s route=%s status=%s elapsed_ms=%.1f",
                            trace, host, method, route, status,
                            (time.monotonic() - started) * 1000)
                raise HapiError(status, route=route, method=method) from None
            except (OSError, urllib.error.URLError) as exc:
                with self.url_error_lock:
                    streak = self.consecutive_url_errors.get(route, 0) + 1
                    self.consecutive_url_errors[route] = streak
                log = LOG.warning if streak >= TRANSIENT_FAILURE_WARN_THRESHOLD else LOG.debug
                log("HTTP failed trace=%s host=%s method=%s route=%s error=%s consecutive_failures=%s elapsed_ms=%.1f",
                    trace, host, method, route, type(exc).__name__, streak,
                    (time.monotonic() - started) * 1000)
                raise HapiError(consecutive_failures=streak) from None
        raise HapiError()

    @staticmethod
    def _json(response):
        started = time.monotonic()
        LOG.debug("HTTP body begin response=%s thread=%s", id(response), threading.current_thread().name)
        try:
            with response:
                body = response.read(16 * 1024 * 1024 + 1)
        except (OSError, HTTPException) as exc:
            LOG.warning("HTTP body read failed response=%s error=%s elapsed_ms=%.1f",
                        id(response), type(exc).__name__, (time.monotonic() - started) * 1000)
            raise HapiError() from None
        finally:
            LOG.debug("HTTP body end response=%s elapsed_ms=%.1f", id(response),
                      (time.monotonic() - started) * 1000)
        if len(body) > 16 * 1024 * 1024:
            raise HapiError()
        try:
            value = json.loads(body)
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except (ValueError, UnicodeError):
            raise HapiError() from None

    def authenticate(self, force=False):
        with self.auth_lock:
            if self.token and time.monotonic() < self.expires and not force:
                return self.token
            result = self._json(self._open("auth", "POST", {"accessToken": self.access_key}))
            if not isinstance(result.get("token"), str) or not result["token"]:
                raise HapiError()
            self.token = result["token"]
            self.expires = time.monotonic() + 3 * 3600
            return self.token

    def request(self, path, method="GET", body=None):
        for attempt in range(2):
            token = self.authenticate(force=attempt == 1)
            try:
                return self._json(self._open(path, method, body, {"Authorization": "Bearer " + token}))
            except HapiError as exc:
                if exc.status != 401 or attempt:
                    raise
        raise HapiError()

    def sessions(self):
        return self.request("sessions")["sessions"]

    def messages(self, session, **query):
        path = "sessions/" + urllib.parse.quote(session, safe="") + "/messages"
        return self.request(path + "?" + urllib.parse.urlencode(query))

    def send(self, session, text, event_id):
        path = "sessions/" + urllib.parse.quote(session, safe="") + "/messages"
        return self.request(path, "POST", {"text": text, "localId": event_id, "deliveryMode": self.delivery_mode})

    def listen(self, session, wake, stop):
        """SSE is an accelerator only. Durable REST cursors remain authoritative."""
        last_id = None
        delay = 1
        while not stop.is_set():
            connected_at = None
            try:
                token = self.authenticate()
                headers = {"Authorization": "Bearer " + token, "Accept": "text/event-stream"}
                if last_id:
                    headers["Last-Event-ID"] = last_id
                path = "events?" + urllib.parse.urlencode({"sessionId": session})
                with self._open(path, headers=headers, timeout=30) as response:
                    if "text/event-stream" not in response.headers.get("Content-Type", ""):
                        raise HapiError()
                    wake.set()  # REST catch-up on every reconnection, including replay reset.
                    connected_at = time.monotonic()
                    while not stop.is_set():
                        line = response.readline(65537)
                        if not line or len(line) > 65536:
                            break
                        if line.startswith(b"id:"):
                            last_id = line[3:].strip().decode("utf-8")
                        elif line.startswith(b"data:"):
                            wake.set()
            except HapiError as exc:
                if exc.status == 401:
                    self.expires = 0
            except (OSError, ValueError):
                pass
            # Valid headers alone do not prove a healthy stream. Immediate EOFs
            # must back off too, rather than reconnecting once per second forever.
            if connected_at is not None and time.monotonic() - connected_at >= 30:
                delay = 1
            stop.wait(delay)
            delay = min(delay * 2, 30)
