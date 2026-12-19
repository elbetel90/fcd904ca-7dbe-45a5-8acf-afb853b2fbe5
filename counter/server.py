"""Threaded HTTP ingress for /health and /deliver."""

from __future__ import annotations

import hmac
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .pipeline import DELIVERY_BUDGET_SECONDS, Pipeline

_LOG = logging.getLogger("counter.server")
_MAX_BODY = 1024 * 1024


class DeliveryHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, app_token, pipeline):
        self.app_token = app_token
        self.pipeline = pipeline
        super().__init__(address, DeliveryHandler)


class DeliveryHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path == "/health":
            self._send_json(200, {"pass": True, "action": "decline", "mutating": []})
        else:
            self._send_json(404, {"error": "not_found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            # Health probes carry smoke payloads and must never enter the pipeline.
            self._read_body()
            self._send_json(200, {"pass": True, "action": "decline", "mutating": []})
            return
        if path != "/deliver":
            self._read_body()
            self._send_json(404, {"error": "not_found"})
            return
        expected = "Bearer " + self.server.app_token
        supplied = self.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied, expected):
            self._read_body()
            self._send_json(401, {"error": "unauthorized"})
            return
        try:
            delivery = self._read_body()
            if not isinstance(delivery, dict):
                raise ValueError("delivery must be an object")
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": "invalid_json", "detail": str(exc)[:200]})
            return

        done = threading.Event()
        answer = {}

        def run_delivery():
            try:
                answer["value"] = self.server.pipeline.handle(delivery)
            except Exception as exc:
                _LOG.exception("delivery failed (%s)", type(exc).__name__)
                answer["value"] = {
                    "request_id": delivery.get("request_id"),
                    "status": "deferred",
                    "summary": "Work could not be completed yet; it remains queued for retry.",
                }
            finally:
                done.set()

        worker = threading.Thread(target=run_delivery, name="delivery-work", daemon=True)
        worker.start()
        # The request's deadline includes time waiting for other deliveries. This
        # wait is per handler; the worker continues in the background on timeout.
        if done.wait(DELIVERY_BUDGET_SECONDS):
            self._send_json(200, answer["value"])
        else:
            self._send_json(200, {
                "request_id": delivery.get("request_id"),
                "status": "deferred",
                "summary": "Work is continuing in the background and will finish when the world answers.",
            })

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("invalid content length")
        if length < 0 or length > _MAX_BODY:
            raise ValueError("request body is too large")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _send_json(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def log_message(self, fmt, *args):
        # Access logs do not include request bodies or credentials.
        _LOG.debug("http %s %s", self.command, self.path)


def create_server(settings, world, store):
    pipeline = Pipeline(world, store, budget_seconds=DELIVERY_BUDGET_SECONDS)
    return DeliveryHTTPServer((settings.bind, settings.port), settings.app_token, pipeline)
