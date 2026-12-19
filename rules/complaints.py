"""Safe price, evidence and payment-record checks for item complaints."""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from . import policy
from .cutoffs import parse_virtual_now


class MissingRecordValue(ValueError):
    pass


def records(value):
    """Yield actual dictionaries in a returned record, without synthesizing fields."""
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from records(child)
    elif isinstance(value, list):
        for child in value:
            yield from records(child)


def _meal_name(record):
    for key in ("meal_name", "name", "title", "meal", "item_name"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _minor_price(record):
    for key in ("price_minor", "price_cents", "unit_price_minor", "unit_price_cents", "unit_price", "price"):
        if key not in record:
            continue
        value = record[key]
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value > 0:
            # All amounts used by payment tools are minor units (decision U22).
            return value
        if isinstance(value, str):
            text = value.strip().replace("€", "").replace("EUR", "").strip()
            try:
                amount = Decimal(text)
            except InvalidOperation:
                continue
            if amount > 0 and "." in text and len(text.rsplit(".", 1)[1]) == 2:
                return int(amount * policy.MINOR_UNITS_PER_EURO)
            if amount == amount.to_integral_value() and amount > 0:
                return int(amount)
    return None


def price_for_meal(order, subscription, requested_text):
    candidates = []
    for source in (order, subscription):
        for record in records(source):
            name = _meal_name(record)
            price = _minor_price(record)
            if name and price:
                candidates.append((name, price))
    # De-duplicate the same menu line copied across related records.
    unique = {}
    for name, price in candidates:
        unique[(name.casefold(), price)] = (name, price)
    candidates = list(unique.values())
    requested = (requested_text or "").casefold()
    matches = [(name, price) for name, price in candidates if requested and name.casefold() in requested]
    if not matches and len(candidates) == 1:
        matches = candidates
    if len(matches) != 1:
        raise MissingRecordValue("the records do not identify one meal and its price")
    return matches[0]


def missing_quantity(text):
    if not isinstance(text, str):
        return 1
    patterns = (
        r"\b(\d{1,3})\s+(?:missing|spoiled|damaged)\s+(?:meals?|items?)\b",
        r"\b(?:missing|spoiled|damaged)\s+(\d{1,3})\s+(?:meals?|items?)\b",
        r"\b(\d{1,3})\s*(?:x|×)\s+",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            amount = int(match.group(1))
            return amount if 1 <= amount <= 100 else None
    return 1


def remaining_minor(payment_record):
    for record in records(payment_record):
        for key in ("remaining", "remaining_amount", "remaining_minor", "remaining_cents"):
            if key in record:
                value = record[key]
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    return value
    raise MissingRecordValue("payment record has no usable remaining amount")


def delivered_date(order_record):
    for record in records(order_record):
        if "delivered_at" not in record:
            continue
        value = record["delivered_at"]
        if isinstance(value, dict):
            value = value.get("local") or value.get("datetime") or value.get("date")
        if not isinstance(value, str):
            continue
        try:
            # The policy window is calendar days from the order's delivered local date.
            return date.fromisoformat(value[:10])
        except ValueError:
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
            except ValueError:
                continue
    raise MissingRecordValue("order record has no delivered_at date")


def within_contact_window(order_record, virtual_now):
    delivery = delivered_date(order_record)
    try:
        now = parse_virtual_now(virtual_now, policy.TIME_ZONE)
    except (ValueError, AttributeError) as exc:
        raise MissingRecordValue("virtual_now is not a usable date") from exc
    age_days = (now.date() - delivery).days
    return 0 <= age_days <= policy.COMPLAINT_WINDOW_DAYS


def eligible_order_flags(order_record):
    """Only a record explicitly saying both flags are false clears this guard."""
    for record in records(order_record):
        if "final_sale" in record and "gift_card" in record:
            return record["final_sale"] is False and record["gift_card"] is False
    return False


def is_within_remaining(amount_minor, payment_record):
    return amount_minor <= remaining_minor(payment_record)


def euro(amount_minor):
    return "%s%d.%02d" % (policy.CURRENCY_SYMBOL, amount_minor // 100, amount_minor % 100)
