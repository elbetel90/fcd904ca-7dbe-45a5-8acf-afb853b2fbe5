"""Delivery kinds defined by the shared Factory contract."""

from __future__ import annotations

TICKET_CREATED = "ticket.created"
WEBHOOK = "webhook"
SCHEDULE_PREFIX = "schedule."


def classify(kind):
    if kind == TICKET_CREATED:
        return "ticket"
    if kind == WEBHOOK:
        return "webhook"
    if isinstance(kind, str) and kind.startswith(SCHEDULE_PREFIX) and len(kind) > len(SCHEDULE_PREFIX):
        return "schedule"
    return None


def is_known(kind):
    return classify(kind) is not None
