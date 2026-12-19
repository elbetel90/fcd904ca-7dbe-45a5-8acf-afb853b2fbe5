"""Weekly packing-report preparation."""

from __future__ import annotations

from . import policy
from .cutoffs import previous_iso_week


def report_for_delivery(virtual_now, payload, store):
    week = previous_iso_week(virtual_now, policy.TIME_ZONE)
    # The job may echo its scheduled week; do not replace the rule-derived week
    # with a customer-supplied or malformed value.
    supplied = payload.get("week") if isinstance(payload, dict) else None
    if supplied and supplied != week:
        # The app's clock and the schedule payload disagree: fail safe, do not file
        # an operational report against the wrong packing week.
        return None, None
    counts = store.report_counts(week)
    pieces = []
    for day in policy.DELIVERY_DAYS:
        values = counts.get(day, {})
        pieces.append("%s: skips=%d, pauses=%d, swaps=%d" % (
            day.upper(), int(values.get("skip", 0)), int(values.get("pause", 0)), int(values.get("swap", 0))))
    return week, "; ".join(pieces)
