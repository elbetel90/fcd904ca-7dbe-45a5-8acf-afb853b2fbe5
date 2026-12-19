"""Approval-result indexing and decision matching."""

from __future__ import annotations

from . import policy


def collect_id_like_values(value):
    """Find every id/ref-like value at any depth in an approval tool result."""
    found = []

    def walk(node):
        if isinstance(node, dict):
            for key, child in node.items():
                normalized = str(key).casefold()
                id_field = normalized == "id" or normalized.endswith("_id") or normalized in ("ref", "reference") or normalized.endswith("_ref")
                if id_field:
                    values = child if isinstance(child, (list, tuple, set)) else (child,)
                    for item in values:
                        if isinstance(item, (str, int)) and not isinstance(item, bool) and str(item):
                            found.append(str(item))
                walk(child)
        elif isinstance(node, (list, tuple)):
            for child in node:
                walk(child)

    walk(value)
    # Stable order and no accidental repeated alias rows.
    return list(dict.fromkeys(found))


def approval_subject(ticket_id, request_kind):
    # The ticket id is deliberately present so a decision can be matched if the
    # world returns no recognizable approval id.
    return "Ticket %s — %s" % (ticket_id, request_kind.replace("_", " "))


def approval_request_arguments(ticket_id, request_kind, amount_minor, idempotency_key, reason):
    return {
        "amount": amount_minor,
        "channel": policy.APPROVAL_CHANNEL,
        "idempotency_key": idempotency_key,
        "reason": reason,
        "subject": approval_subject(ticket_id, request_kind),
    }


def decision_identifiers(data):
    if not isinstance(data, dict):
        return []
    values = []
    for key, value in data.items():
        normalized = str(key).casefold()
        if normalized == "id" or normalized.endswith("_id") or normalized in ("ref", "reference") or normalized.endswith("_ref"):
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                values.append(str(value))
    return values
