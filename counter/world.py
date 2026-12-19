"""MCP Streamable HTTP client and world-result unwrapping."""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from typing import Any


class WorldError(RuntimeError):
    pass


class ToolError(WorldError):
    def __init__(self, message="world tool failed", status=502, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


_SESSION_LOCK = threading.RLock()
_SESSION_LOCKS = {}
_SESSIONS = {}
_RPC_IDS = iter(range(1, 2**62))
_ID_LOCK = threading.Lock()
_LOG = logging.getLogger("counter.world")


def _next_id():
    with _ID_LOCK:
        return next(_RPC_IDS)


def _failure_code(value):
    error = value.get("error") if isinstance(value, dict) else None
    if isinstance(error, dict):
        return error.get("code") or error.get("message")
    if isinstance(error, str):
        return error
    data = value.get("data") if isinstance(value, dict) else None
    response = data.get("response") if isinstance(data, dict) else None
    if isinstance(response, dict):
        return response.get("error")
    return None


def unwrap(value: Any):
    """Return data.response from a world envelope; retain refusals as data."""
    if not isinstance(value, dict):
        return value
    data = value.get("data")
    if isinstance(data, dict) and "status" in data and "response" in data:
        status = data.get("status")
        response = data.get("response")
        if status == "error":
            code = _failure_code({"data": data})
            if code == "service_unavailable":
                raise ToolError("world service unavailable", 503, code)
            return {"refused": True, "error": code or "world_error"}
        return response
    # Some tools/relays expose data without the call-record layer.
    if value.get("ok") is False:
        code = _failure_code(value)
        if code == "service_unavailable" or (isinstance(value.get("error"), dict) and value["error"].get("status") == 503):
            raise ToolError("world service unavailable", 503, code or "service_unavailable")
        return {"refused": True, "error": code or "world_error"}
    if "error" in value and value.get("status") == 503 and value.get("error") == "service_unavailable":
        raise ToolError("world service unavailable", 503, "service_unavailable")
    if isinstance(data, dict):
        return data
    return value


def _decode_http(response):
    raw = response.read()
    text = raw.decode("utf-8", "replace")
    content_type = response.headers.get("Content-Type", "")
    if "text/event-stream" in content_type:
        messages = []
        for line in text.splitlines():
            if line.startswith("data:"):
                try:
                    messages.append(json.loads(line[5:].strip()))
                except ValueError:
                    continue
        if not messages:
            raise WorldError("MCP returned an empty event stream")
        message = messages[-1]
    else:
        try:
            message = json.loads(text)
        except ValueError as exc:
            raise WorldError("MCP returned invalid JSON") from exc
    if isinstance(message, dict) and "error" in message and "result" not in message:
        err = message.get("error")
        code = err.get("message") if isinstance(err, dict) else str(err)
        if "503" in str(code) or "unavailable" in str(code).lower():
            raise ToolError("MCP service unavailable", 503, "service_unavailable")
        raise WorldError("MCP JSON-RPC error: " + str(code))
    return message


def _http_post(url, token, body, session_id=None, timeout=15):
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            session = response.headers.get("Mcp-Session-Id")
            if response.status == 202 and response.headers.get("Content-Length") == "0":
                return {}, session
            return _decode_http(response), session
    except urllib.error.HTTPError as exc:
        detail = exc.read(500).decode("utf-8", "replace")
        if exc.code == 503 or "service_unavailable" in detail or "unavailable" in detail.lower():
            raise ToolError("world service unavailable", 503, "service_unavailable") from exc
        raise WorldError("MCP HTTP error %s: %s" % (exc.code, detail)) from exc
    except urllib.error.URLError as exc:
        raise WorldError("MCP connection failed: " + str(exc.reason)) from exc


def mcp_transport(url, token, name, args):
    """Initialize an MCP session once, call one tool, then unwrap its result."""
    key = (url, token)
    with _SESSION_LOCK:
        session_lock = _SESSION_LOCKS.setdefault(key, threading.RLock())
    with session_lock:
        with _SESSION_LOCK:
            has_session = key in _SESSIONS
            session_id = _SESSIONS.get(key)
        if not has_session:
            init_id = _next_id()
            init, returned_session = _http_post(url, token, {
                "jsonrpc": "2.0", "id": init_id, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "larkspur-box-desk", "version": "1.0"},
                },
            })
            if not isinstance(init, dict) or "result" not in init:
                raise WorldError("MCP initialization failed")
            session_id = returned_session
            _http_post(url, token, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session_id)
            with _SESSION_LOCK:
                # Cache even a relay that does not issue MCP-Session-Id, so
                # concurrent deliveries do not repeat initialization.
                _SESSIONS[key] = session_id if session_id else ""
    session_header = session_id or None
    call_id = _next_id()
    try:
        message, _ = _http_post(url, token, {
            "jsonrpc": "2.0", "id": call_id, "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }, session_header)
    except WorldError as exc:
        # A server may restart and invalidate its session; reinitialize on a later call.
        if "HTTP error 400" in str(exc) or "HTTP error 404" in str(exc):
            with _SESSION_LOCK:
                _SESSIONS.pop(key, None)
        raise
    if not isinstance(message, dict):
        raise WorldError("MCP returned an invalid message")
    if "error" in message:
        error = message["error"]
        raise WorldError("MCP tool call error: " + str(error))
    result = message.get("result")
    if not isinstance(result, dict):
        raise WorldError("MCP tool call has no result")
    if result.get("isError"):
        content = result.get("content", [])
        detail = " ".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
        if "service_unavailable" in detail or "unavailable" in detail.lower():
            raise ToolError("world service unavailable", 503, "service_unavailable")
        raise WorldError(detail or "MCP tool call failed")
    contents = result.get("content", [])
    for item in contents:
        if isinstance(item, dict) and item.get("type") == "text":
            text = item.get("text", "")
            try:
                return unwrap(json.loads(text))
            except ValueError:
                return text
    # Some MCP servers return structuredContent instead of text content.
    if "structuredContent" in result:
        return unwrap(result["structuredContent"])
    return result


class WorldClient:
    def __init__(self, url, token, transport=None, logger=None):
        if not isinstance(url, str) or not url.lower().startswith("https://"):
            raise WorldError("WORLD_MCP_URL must use HTTPS")
        self.url = url
        self.token = token
        self.transport = transport or mcp_transport
        self.logger = logger or _LOG

    def call(self, name, args):
        """Make one exact tools/call and audit it without ever logging a token."""
        try:
            result = self.transport(self.url, self.token, name, args)
            # Injected transports can return a full envelope too.
            result = unwrap(result)
            status = "error" if isinstance(result, dict) and result.get("refused") else "ok"
            rendered = json.dumps(result, ensure_ascii=False, default=str)
            self.logger.info("world_call tool=%s arguments=%s data.status=%s response=%s",
                             name, json.dumps(args, ensure_ascii=False, sort_keys=True), status, rendered[:500])
            return result
        except Exception as exc:
            status = "error"
            detail = json.dumps({"error": getattr(exc, "code", None) or type(exc).__name__}, ensure_ascii=False)
            self.logger.info("world_call tool=%s arguments=%s data.status=%s response=%s",
                             name, json.dumps(args, ensure_ascii=False, sort_keys=True), status, detail[:500])
            raise
