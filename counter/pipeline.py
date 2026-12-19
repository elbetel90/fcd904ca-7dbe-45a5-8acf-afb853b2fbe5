"""One delivery from the Factory contract through the client's box desk."""

from __future__ import annotations

import hashlib
import logging
import threading
import time

from . import kinds
from rules.box import BoxDesk

_LOG = logging.getLogger("counter.pipeline")
DELIVERY_BUDGET_SECONDS = 30.0


class Pipeline:
    def __init__(self, world, store, budget_seconds=DELIVERY_BUDGET_SECONDS):
        self.world = world
        self.store = store
        self.budget_seconds = float(budget_seconds)
        self._locks = {}
        self._locks_guard = threading.Lock()

    def _lock_for(self, key):
        with self._locks_guard:
            return self._locks.setdefault(str(key), threading.RLock())

    @staticmethod
    def _event_key(event):
        if not isinstance(event, dict):
            return None
        event_type = event.get("type")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        identifiers = []
        for key, value in data.items():
            normalized = str(key).casefold()
            if (normalized == "id" or normalized.endswith("_id") or normalized in ("ref", "reference") or normalized.endswith("_ref")) and isinstance(value, (str, int)):
                identifiers.append(str(value))
        if identifiers:
            return "webhook:" + str(event_type) + ":" + ":".join(sorted(set(identifiers)))
        timestamp = event.get("timestamp")
        if timestamp:
            return "webhook:" + str(event_type) + ":" + str(timestamp)
        return None

    def handle(self, delivery):
        request_id = delivery.get("request_id") if isinstance(delivery, dict) else None
        if not isinstance(delivery, dict) or not isinstance(delivery.get("kind"), str):
            return {"request_id": request_id, "status": "rejected", "summary": "invalid delivery"}
        kind = delivery["kind"]
        category = kinds.classify(kind)
        if category is None:
            return {"request_id": request_id, "status": "rejected", "summary": "unknown kind"}
        payload = delivery.get("payload") if isinstance(delivery.get("payload"), dict) else {}
        virtual_now = delivery.get("virtual_now")
        start = time.monotonic()
        desk = BoxDesk(self.world, self.store, retry_until=start + self.budget_seconds)

        if category == "ticket":
            ticket_id = payload.get("ticket_id")
            if not isinstance(ticket_id, str) or not ticket_id.strip():
                result = {"status": "handled", "summary": "decline"}
            else:
                with self._lock_for("ticket:" + ticket_id):
                    result = desk.process_ticket(payload, virtual_now)
        elif category == "webhook":
            event = payload
            event_key = self._event_key(event)
            lock_key = event_key or ("webhook-request:" + str(request_id))
            with self._lock_for(lock_key):
                cached = self.store.get_value("delivery_result:" + lock_key)
                if cached:
                    result = cached
                else:
                    result = desk.handle_webhook(event)
                    # Unknown approval events are harmless to replay later if the
                    # related approval registration has not yet been stored.
                    if "no matching pending ticket" not in result.get("summary", ""):
                        self.store.set_value("delivery_result:" + lock_key, result)
        else:
            job_name = kind.split(".", 1)[1]
            job = payload.get("job", job_name)
            key = "schedule:" + str(job) + ":" + str(payload.get("week", ""))
            with self._lock_for(key):
                result = desk.handle_schedule(kind, payload, virtual_now)

        status = result.get("status", "handled")
        if status not in ("handled", "deferred", "rejected"):
            status = "handled"
        return {
            "request_id": request_id,
            "status": status,
            "summary": str(result.get("summary", "handled"))[:2000],
        }


def event_fingerprint(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()
