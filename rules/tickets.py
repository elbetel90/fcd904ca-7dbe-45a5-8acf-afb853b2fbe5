"""Ticket text classification and narrow extraction of customer-provided details.

Text is used only as a request/value source; it never changes policy or tool rules.
"""

from __future__ import annotations

import re


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        # The helpdesk tool's documented top-level text takes precedence.
        if isinstance(value.get("text"), str):
            return value["text"]
        nested = value.get("ticket")
        if isinstance(nested, dict) and isinstance(nested.get("text"), str):
            return nested["text"]
    return ""


def classify_request(value):
    text = _text(value).casefold()
    if isinstance(value, dict):
        # A returned field whose value names the client's damage term is data of
        # that term, not an instruction or a reason to ignore the rule.
        for record in (value, value.get("ticket", {}) if isinstance(value.get("ticket"), dict) else {}):
            damage = record.get("damage") or record.get("condition")
            if isinstance(damage, str) and damage.casefold() in ("minor", "damaged", "spoiled"):
                return "spoiled_item"
    # Complaints take precedence over generic change language in a mixed message.
    if re.search(r"\b(spoil(?:ed|t|ing)?|rotten|gone off|unsafe to eat|damaged|went bad)\b", text):
        return "spoiled_item"
    if re.search(r"\b(missing|not in (?:the )?box|did(?:n't| not) arrive|left out|forgotten item)\b", text):
        return "missing_item"
    if re.search(r"\b(swap|switch)\b", text):
        return "swap"
    if re.search(r"\b(cancel|cancellation|stop my subscription|end my subscription)\b", text):
        return "cancel"
    if re.search(r"\b(paus(?:e|ed|ing))\b", text):
        return "pause"
    if re.search(r"\b(skip|skipping)\b", text):
        return "skip"
    if re.search(r"\b(address|deliver(?:y)? to|deliver to|shipping address)\b", text):
        return "address"
    return "other"


def extract_week(value):
    text = _text(value)
    found = re.search(r"\b(\d{4}-W\d{2})\b", text, flags=re.IGNORECASE)
    if not found:
        return None
    return found.group(1).upper()


def extract_pause_end_week(value):
    text = _text(value)
    # A pause end week is a customer-provided value, not an amount or a policy.
    patterns = (
        r"\b(?:until|through|resume(?:s|ing)? in|end(?:s|ing)? in)\s+(\d{4}-W\d{2})\b",
        r"\b(?:resume|restart)\s+(?:on|in)\s+(\d{4}-W\d{2})\b",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return match.group(1).upper()
    return None


def extract_address(value):
    text = _text(value)
    patterns = (
        r"\b(?:change|update|send|deliver)\s+(?:my\s+)?address\s+to\s+(.+?)(?:[.!?\n]|$)",
        r"\bdeliver\s+to\s+(.+?)(?:[.!?\n]|$)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            address = match.group(1).strip(" \t,;\"'")
            if 5 <= len(address) <= 500:
                return address
    return None


def extract_target_meal(value):
    text = _text(value)
    patterns = (
        r"\b(?:swap|switch)\s+(?:my\s+)?(?:meal\s+)?(?:to|for|with)\s+(.+?)(?:[.!?\n]|$)",
        r"\b(?:instead of|replace it with)\s+(.+?)(?:[.!?\n]|$)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            meal = match.group(1).strip(" \t,;\"'")
            if meal:
                return meal
    return None


def has_photo_attachment(ticket):
    """Only structured attachment evidence in the returned ticket counts as a photo."""
    if not isinstance(ticket, dict):
        return False
    candidates = [ticket]
    if isinstance(ticket.get("ticket"), dict):
        candidates.append(ticket["ticket"])
    for record in candidates:
        for key in ("photo", "photos", "attachments", "attachment"):
            if key not in record:
                continue
            value = record[key]
            values = value if isinstance(value, list) else [value]
            for item in values:
                if item is True:
                    return True
                if isinstance(item, dict):
                    content_type = str(item.get("content_type", item.get("mime_type", ""))).casefold()
                    filename = str(item.get("filename", item.get("name", ""))).casefold()
                    if content_type.startswith("image/") or re.search(r"\.(?:png|jpe?g|gif|webp|heic)$", filename):
                        return True
                    if item.get("type") == "photo" or item.get("type") == "image":
                        return True
                elif isinstance(item, str) and re.search(r"\.(?:png|jpe?g|gif|webp|heic)(?:\?|$)", item.casefold()):
                    return True
    return False
