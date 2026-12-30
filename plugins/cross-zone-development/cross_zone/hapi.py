"""Prefix-preserving HTTP/2 and HTTP/1.1 Keep-Alive client. Credentials are never placed in URLs or logs."""

import base64
from contextlib import closing
from html.parser import HTMLParser
from http.client import HTTPException
import json
import logging
import os
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request

try:
    import httpx
except ImportError:  # pragma: no cover - verified via unit test patching httpx=None
    httpx = None

try:
    import h2.exceptions as _h2_exceptions
except ImportError:  # pragma: no cover
    _h2_exceptions = None

from . import USER_AGENT

LOG = logging.getLogger(__name__)
TRANSIENT_FAILURE_WARN_THRESHOLD = 3
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_PROXY_WARNING_PREFIX = "/proxycontrolwarn/"
_PROXY_WARNING_CHECK_PATH = "/proxycontrolwarn/check"
_PROXY_WARNING_PAGE_LIMIT = 256 * 1024
_PROXY_WARNING_CHECK_LIMIT = 64 * 1024
_JSON_BODY_LIMIT = 16 * 1024 * 1024
_SSE_LINE_LIMIT = 65536
_MISSING_HTTPX_MESSAGE = 'Missing required dependency httpx[http2]; run: python -m pip install "httpx[http2]"'


def _silence_dependency_loggers():
    # httpx logs full request URLs (including query strings) at INFO by default,
    # and httpcore/h2/hpack log headers and frames at DEBUG. Keep diagnostics strictly in LOG.
    for name in ("httpx", "httpcore", "h2", "hpack"):
        dep_logger = logging.getLogger(name)
        dep_logger.setLevel(logging.CRITICAL + 1)
        dep_logger.propagate = False


_silence_dependency_loggers()


def _transport_errors():
    errors = [OSError, HTTPException]
    if httpx is not None:
        errors.extend((httpx.HTTPError, httpx.StreamError))
    if _h2_exceptions is not None:
        errors.append(_h2_exceptions.H2Error)
    return tuple(errors)


def close_response_quietly(response):
    try:
        response.close()
    except _transport_errors():
        pass


def _should_bypass_proxy(url):
    host = url.host
    if not host:
        return False
    target = f"{host}:{url.port}" if url.port and ":" not in host else host
    try:
        return bool(urllib.request.proxy_bypass(target))
    except OSError:
        return False


def _build_ssl_context():
    # Load OS/system trust anchors first (including Windows Root/CA certificate
    # stores for enterprise TLS gateways, matching stdlib urllib.request), then
    # layer any valid SSL_CERT_FILE/SSL_CERT_DIR paths and Mozilla certifi roots.
    ctx = ssl.create_default_context()
    cert_file = os.environ.get("SSL_CERT_FILE")
    cert_dir = os.environ.get("SSL_CERT_DIR")
    cafile = cert_file if cert_file and os.path.isfile(cert_file) else None
    capath = cert_dir if cert_dir and os.path.isdir(cert_dir) else None
    if cafile or capath:
        ctx.load_verify_locations(cafile=cafile, capath=capath)
    try:
        import certifi
    except ImportError:  # pragma: no cover
        certifi = None
    if certifi is not None:
        try:
            ctx.load_verify_locations(cafile=certifi.where())
        except OSError:
            pass
    return ctx


def _transport_error_label(exc):
    names = []
    seen = set()
    current = exc
    while current is not None and id(current) not in seen and len(seen) < 8:
        seen.add(id(current))
        name = type(current).__name__
        if name not in names:
            names.append(name)
        current = current.__cause__ if current.__cause__ is not None else current.__context__
    return ": ".join(names)


def build_http_client(*, timeout=20, transport=None):
    if httpx is None:
        raise RuntimeError(_MISSING_HTTPX_MESSAGE)
    _silence_dependency_loggers()

    class _HttpClient(httpx.Client):
        def _transport_for_url(self, url):
            # Honor platform proxy bypass rules (such as Windows Internet Settings
            # ProxyOverride) that urllib.request.getproxies() omits from 'no'.
            if self.trust_env and _should_bypass_proxy(url):
                return self._transport
            return super()._transport_for_url(url)

    try:
        return _HttpClient(
            http2=True,
            verify=True if transport is not None else _build_ssl_context(),
            follow_redirects=False,
            timeout=httpx.Timeout(timeout),
            headers={"User-Agent": USER_AGENT},
            transport=transport,
        )
    except ImportError as exc:
        raise RuntimeError(_MISSING_HTTPX_MESSAGE) from exc


def read_response_bytes(response, limit, *, allow_truncate=False):
    chunks = []
    total = 0
    with closing(response):
        for chunk in response.iter_bytes():
            if not chunk:
                continue
            remaining = limit - total
            if len(chunk) > remaining:
                if not allow_truncate:
                    raise ValueError("response_limit")
                if remaining > 0:
                    chunks.append(chunk[:remaining])
                break
            chunks.append(chunk)
            total += len(chunk)
    return b"".join(chunks)


def _iter_sse_lines(response, limit=_SSE_LINE_LIMIT):
    pending = bytearray()
    for chunk in response.iter_bytes():
        if not chunk:
            continue
        offset = 0
        while offset < len(chunk):
            newline = chunk.find(b"\n", offset)
            if newline == -1:
                pending.extend(chunk[offset:])
                if len(pending) > limit:
                    return
                break
            line_len = len(pending) + (newline - offset) + 1
            if line_len > limit:
                return
            if pending:
                pending.extend(chunk[offset : newline + 1])
                line = bytes(pending)
                pending.clear()
            else:
                line = chunk[offset : newline + 1]
            yield line
            offset = newline + 1
    if pending and len(pending) <= limit:
        yield bytes(pending)


class HapiError(RuntimeError):
    def __init__(self, status=None, *, consecutive_failures=None, route=None, method=None, error_label=None):
        self.status = status
        self.consecutive_failures = consecutive_failures
        self.route, self.method = route, method
        self.error_label = error_label
        if status:
            message = f"HAPI HTTP {status}"
        elif error_label:
            message = f"HAPI connection/protocol failure ({error_label})"
        else:
            message = "HAPI connection/protocol failure"
        super().__init__(message)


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
    def __init__(self, base_url, access_key, timeout=20, *, delivery_mode="queue", transport=None):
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
        self._transport = transport
        self._sse_http = None
        self._sse_lock = threading.Lock()
        self.http = build_http_client(timeout=timeout, transport=transport)
        LOG.info("Hub endpoint: host=%s", urllib.parse.urlsplit(self.base).hostname)

    def _get_sse_http(self):
        # Isolate the long-lived SSE stream on its own HTTP/2 connection so a 30s
        # idle SSE ReadTimeout in httpcore never poisons concurrent REST streams.
        with self._sse_lock:
            if self._sse_http is None:
                self._sse_http = build_http_client(timeout=self.timeout, transport=self._transport)
            return self._sse_http

    def close(self):
        with self._sse_lock:
            sse_http, self._sse_http = self._sse_http, None
        if sse_http is not None:
            sse_http.close()
        self.http.close()

    def _confirm_proxy_warning(self, warning_url, host, *, failed_at, timeout, http=None):
        client = self.http if http is None else http
        with self.proxy_warning_lock:
            if self._proxy_warning_confirmed_at >= failed_at:
                LOG.debug("Proxy risk warning already confirmed concurrently for host=%s; retrying", host)
                return True
            confirm_timeout = min(timeout, 20)
            LOG.warning("Proxy risk warning intercepted Hub request for host=%s; confirming automatically", host)
            transport_errors = _transport_errors()
            try:
                page_req = client.build_request(
                    "GET",
                    warning_url,
                    headers={"User-Agent": USER_AGENT},
                    timeout=confirm_timeout,
                )
                page_resp = client.send(page_req, stream=True)
                if not 200 <= page_resp.status_code < 300:
                    status = page_resp.status_code
                    close_response_quietly(page_resp)
                    LOG.warning("Proxy risk warning confirmation failed for host=%s status=%s", host, status)
                    return False
                raw_html = read_response_bytes(page_resp, _PROXY_WARNING_PAGE_LIMIT)
                session_id, pid, uid = _parse_proxy_warning_page(
                    raw_html.decode("utf-8", errors="replace"), warning_url
                )
                check_url = _build_proxy_warning_check_url(warning_url, session_id, pid, uid)
                check_req = client.build_request(
                    "GET",
                    check_url,
                    headers={"User-Agent": USER_AGENT, "Referer": warning_url},
                    timeout=confirm_timeout,
                )
                check_resp = client.send(check_req, stream=True)
                if not 200 <= check_resp.status_code < 300:
                    status = check_resp.status_code
                    close_response_quietly(check_resp)
                    LOG.warning("Proxy risk warning confirmation failed for host=%s status=%s", host, status)
                    return False
                read_response_bytes(check_resp, _PROXY_WARNING_CHECK_LIMIT, allow_truncate=True)
            except (*transport_errors, ValueError) as exc:
                LOG.warning("Proxy risk warning confirmation failed for host=%s error=%s", host, type(exc).__name__)
                return False
            self._proxy_warning_confirmed_at = time.monotonic()
            LOG.info("Proxy risk warning confirmed for host=%s; retrying Hub request", host)
            return True

    def _open(self, path, method="GET", body=None, headers=None, timeout=None, *, http=None):
        client = self.http if http is None else http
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
        transport_errors = _transport_errors()
        for attempt in range(2):
            request = client.build_request(
                method,
                url,
                content=encoded_body,
                headers=dict(request_headers),
                timeout=effective_timeout,
            )
            started = time.monotonic()
            trace = id(request)
            LOG.debug("HTTP begin trace=%s method=%s host=%s route=%s session=%s direction=%s timeout=%s thread=%s",
                      trace, method, host, route, session, direction,
                      effective_timeout, threading.current_thread().name)
            try:
                response = client.send(request, stream=True)
            except transport_errors as exc:
                with self.url_error_lock:
                    streak = self.consecutive_url_errors.get(route, 0) + 1
                    self.consecutive_url_errors[route] = streak
                label = _transport_error_label(exc)
                log = LOG.warning if streak >= TRANSIENT_FAILURE_WARN_THRESHOLD else LOG.debug
                log("HTTP failed trace=%s host=%s method=%s route=%s error=%s consecutive_failures=%s elapsed_ms=%.1f",
                    trace, host, method, route, label, streak,
                    (time.monotonic() - started) * 1000)
                raise HapiError(consecutive_failures=streak, error_label=label) from None
            with self.url_error_lock:
                self.consecutive_url_errors.pop(route, None)
            status = response.status_code
            if 200 <= status < 300:
                LOG.debug("HTTP headers trace=%s response=%s protocol=%s elapsed_ms=%.1f",
                          trace, id(response), response.http_version or "-",
                          (time.monotonic() - started) * 1000)
                return response
            location = response.headers.get("Location")
            close_response_quietly(response)
            if (
                attempt == 0
                and status in _REDIRECT_STATUSES
                and _is_proxy_warning_redirect(location, host)
                and self._confirm_proxy_warning(
                    location, host, failed_at=started, timeout=effective_timeout, http=client
                )
            ):
                continue
            LOG.warning("HTTP failed trace=%s host=%s method=%s route=%s status=%s elapsed_ms=%.1f",
                        trace, host, method, route, status,
                        (time.monotonic() - started) * 1000)
            raise HapiError(status, route=route, method=method)
        raise HapiError()

    @staticmethod
    def _json(response):
        started = time.monotonic()
        LOG.debug("HTTP body begin response=%s thread=%s", id(response), threading.current_thread().name)
        transport_errors = _transport_errors()
        try:
            body = read_response_bytes(response, _JSON_BODY_LIMIT)
        except ValueError:
            raise HapiError() from None
        except transport_errors as exc:
            label = _transport_error_label(exc)
            LOG.warning("HTTP body read failed response=%s error=%s elapsed_ms=%.1f",
                        id(response), label, (time.monotonic() - started) * 1000)
            raise HapiError(error_label=label) from None
        finally:
            LOG.debug("HTTP body end response=%s elapsed_ms=%.1f", id(response),
                      (time.monotonic() - started) * 1000)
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
        transport_errors = _transport_errors()
        while not stop.is_set():
            connected_at = None
            try:
                token = self.authenticate()
                headers = {"Authorization": "Bearer " + token, "Accept": "text/event-stream"}
                if last_id:
                    headers["Last-Event-ID"] = last_id
                path = "events?" + urllib.parse.urlencode({"sessionId": session})
                with closing(self._open(path, headers=headers, timeout=30, http=self._get_sse_http())) as response:
                    if "text/event-stream" not in response.headers.get("Content-Type", ""):
                        raise HapiError()
                    wake.set()  # REST catch-up on every reconnection, including replay reset.
                    connected_at = time.monotonic()
                    for line in _iter_sse_lines(response):
                        if stop.is_set():
                            break
                        if line.startswith(b"id:"):
                            last_id = line[3:].strip().decode("utf-8")
                        elif line.startswith(b"data:"):
                            wake.set()
                        if stop.is_set():
                            break
            except HapiError as exc:
                if exc.status == 401:
                    self.expires = 0
            except (*transport_errors, UnicodeError, ValueError):
                pass
            except RuntimeError:
                if not stop.is_set():
                    raise
            if stop.is_set():
                return
            # Valid headers alone do not prove a healthy stream. Immediate EOFs
            # must back off too, rather than reconnecting once per second forever.
            if connected_at is not None and time.monotonic() - connected_at >= 30:
                delay = 1
            stop.wait(delay)
            delay = min(delay * 2, 30)
