"""Larkspur Pantry box-desk workflows for tickets, approvals and reports."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta

from counter.world import ToolError
from . import policy
from .approvals import approval_request_arguments, collect_id_like_values, decision_identifiers
from .complaints import (MissingRecordValue, eligible_order_flags, euro, is_within_remaining,
                         missing_quantity, price_for_meal, remaining_minor, within_contact_window)
from .cutoffs import (UnknownCutoff, apply_policy_cutoffs, change_is_effective,
                      effective_delivery_date, normalize_delivery_day, parse_iso_week,
                      parse_virtual_now, requested_week_for_box, week_string,
                      cutoff_for_delivery)
from .packing import report_for_delivery
from .tickets import (classify_request, extract_address, extract_pause_end_week, extract_target_meal,
                      extract_week, has_photo_attachment)

_LOG = logging.getLogger("rules.box")


def _records(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _records(child)
    elif isinstance(value, list):
        for child in value:
            yield from _records(child)


def _record(value, preferred=()):
    if not isinstance(value, dict):
        return {}
    for key in preferred:
        child = value.get(key)
        if isinstance(child, dict):
            return child
    return value


def _field_values(value, names):
    values = []
    for record in _records(value):
        for key in names:
            if key in record:
                values.append(record[key])
    return values


def _identifier(value):
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict):
        for key in ("id", "customer_id"):
            if isinstance(value.get(key), (str, int)) and str(value[key]):
                return str(value[key])
    return None


def _customer_id(*values):
    for value in values:
        for record in _records(value):
            for key in ("customer_id", "customer"):
                if key in record:
                    ident = _identifier(record[key])
                    if ident:
                        return ident
    return None


def _ticket_text(ticket_result):
    if isinstance(ticket_result, dict) and isinstance(ticket_result.get("text"), str) and ticket_result["text"]:
        return ticket_result["text"]
    for record in _records(ticket_result):
        if isinstance(record.get("text"), str) and record["text"]:
            return record["text"]
    return ""


def _ticket_opened_at(ticket_result, fallback):
    """The ticket's own opening time when returned, otherwise the delivery's virtual time."""
    for record in _records(ticket_result):
        for key in ("opened_at", "created_at", "created"):
            value = record.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return fallback


def _nested_record(response, name):
    if not isinstance(response, dict):
        return {}
    if isinstance(response.get(name), dict):
        return response[name]
    return response


def _ticket_ids(response):
    found = []
    if isinstance(response, dict):
        for record in _records(response):
            for key in ("ticket_ids", "ticket_id"):
                value = record.get(key)
                if isinstance(value, (str, int)):
                    found.append(str(value))
                elif isinstance(value, list):
                    found.extend(str(item) for item in value if isinstance(item, (str, int)))
    return list(dict.fromkeys(found))


def _order_ids(response):
    found = []
    for record in _records(response):
        for key in ("order_ids", "order_id"):
            value = record.get(key)
            if isinstance(value, (str, int)):
                found.append(str(value))
            elif isinstance(value, list):
                found.extend(str(item) for item in value if isinstance(item, (str, int)))
    return list(dict.fromkeys(found))


def _subscription_ids(*values):
    found = []
    for value in values:
        for record in _records(value):
            for key in ("subscription_id",):
                child = record.get(key)
                if isinstance(child, (str, int)) and str(child):
                    found.append(str(child))
                elif isinstance(child, list):
                    found.extend(str(item) for item in child if isinstance(item, (str, int)))
    return list(dict.fromkeys(found))


def _subscription_id_from_text(text):
    patterns = (
        r"\b(?:subscription_id|sub_id)\s*[:=#]\s*([A-Za-z0-9][A-Za-z0-9_-]{1,199})\b",
        r"\b(SUB[-_][A-Za-z0-9][A-Za-z0-9_-]{1,190})\b",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def _has_merged_marker(ticket):
    return any(value not in (None, "", False) for value in _field_values(ticket, ("merged_into", "merged_into_ticket_id")))


def _idempotency_key(ticket_id, action):
    # Idempotency keys are derived from ticket + action only; never from amount.
    digest = hashlib.sha256(str(ticket_id).encode("utf-8")).hexdigest()[:32]
    safe_action = re.sub(r"[^A-Za-z0-9_.:-]", "_", str(action))[:80]
    return "larkspur:%s:%s" % (digest, safe_action)


def _ids_in_text(text):
    return set(re.findall(r"[A-Za-z0-9][A-Za-z0-9_-]{2,199}", text or ""))


class BoxDesk:
    def __init__(self, world, store, retry_until=None, sleeper=time.sleep):
        self.world = world
        self.store = store
        self.retry_until = retry_until if retry_until is not None else time.monotonic() + 30
        self.sleeper = sleeper
        self._ticket_locks = {}
        self._ticket_locks_guard = threading.Lock()

    def _lock(self, key):
        with self._ticket_locks_guard:
            return self._ticket_locks.setdefault(str(key), threading.RLock())

    def _call(self, tool, args):
        delay = 0.1
        while True:
            try:
                return self.world.call(tool, args)
            except ToolError as exc:
                if exc.status != 503 and exc.code != "service_unavailable":
                    raise
                # Retry the outage with growing waits through the delivery budget,
                # then continue in this same worker after the HTTP response is deferred.
                self.sleeper(delay)
                delay = min(delay * 2, 2.0)
            except Exception:
                raise

    def _mutate(self, ticket_id, action, tool, args, amount_minor=None):
        key = _idempotency_key(ticket_id, action)
        existing = self.store.effect(key)
        if existing and not existing["result"].get("in_progress"):
            return existing["result"]
        if not existing:
            claimed, prior = self.store.claim_once(key, action, amount_minor)
            if not claimed and prior and not prior["result"].get("in_progress"):
                return prior["result"]
        arguments = dict(args)
        arguments["idempotency_key"] = key
        result = self._call(tool, arguments)
        self.store.finish_effect(key, result)
        return result

    def _reply(self, ticket_id, action, text):
        final_text = (text.rstrip() + "\n\n" + policy.REPLY_SIGNATURE)[:2000]
        return self._mutate(ticket_id, "reply_" + action, "helpdesk_reply", {
            "ticket_id": str(ticket_id), "text": final_text,
        })

    def _status(self, ticket_id, status, action):
        if status not in policy.TICKET_STATUSES:
            raise ValueError("unsupported ticket status")
        return self._mutate(ticket_id, "status_" + action, "helpdesk_set_status", {
            "ticket_id": str(ticket_id), "status": status,
        })

    def _finish(self, ticket_id, summary, status="handled"):
        self.store.set_value("ticket_result:" + str(ticket_id), {"summary": summary, "status": status})
        return {"status": status, "summary": summary}

    def _handoff(self, ticket_id, message, reason, waiting=False, applied_rules=()):
        prefix = "Thanks for getting in touch. "
        text = prefix + message
        if ticket_id:
            try:
                self._reply(ticket_id, "handoff_" + hashlib.sha256(reason.encode()).hexdigest()[:8], text)
                self._status(ticket_id, policy.STATUS_WAITING if waiting else policy.STATUS_UNACTIONABLE,
                             "handoff_waiting" if waiting else "handoff_open")
            except Exception as exc:
                _LOG.warning("could not send handoff response for ticket %s (%s)", ticket_id, type(exc).__name__)
        rules_text = "; ".join(applied_rules)
        summary = "Handed to the team: %s%s" % (reason, (". Rules: " + rules_text) if rules_text else "")
        return self._finish(ticket_id, summary)

    def process_ticket(self, payload, virtual_now):
        ticket_id = payload.get("ticket_id") if isinstance(payload, dict) else None
        if not isinstance(ticket_id, str) or not ticket_id.strip():
            return {"status": "handled", "summary": "decline"}
        ticket_id = ticket_id.strip()
        with self._lock(ticket_id):
            return self._process_ticket_locked(ticket_id, payload, virtual_now)

    def _process_ticket_locked(self, ticket_id, payload, virtual_now):
        prior = self.store.get_value("ticket_result:" + ticket_id)
        if prior:
            return {"status": "handled", "summary": prior.get("summary", "already decided")}

        ticket_response = self._call("helpdesk_get_ticket", {"ticket_id": ticket_id})
        if isinstance(ticket_response, dict) and ticket_response.get("refused"):
            return {"status": "handled", "summary": "Ticket record could not be read; no change was made."}
        ticket = _nested_record(ticket_response, "ticket")
        if _has_merged_marker(ticket_response):
            return self._finish(ticket_id, "Ticket is already merged; no reply or action was taken.")

        text = _ticket_text(ticket_response)
        opened_at = _ticket_opened_at(ticket_response, virtual_now)
        request_kind = classify_request(ticket_response)
        order_id = payload.get("order_id") if isinstance(payload.get("order_id"), str) else None
        recorded_ticket_order = _field_values(ticket_response, ("order_id",))
        if order_id and recorded_ticket_order and str(recorded_ticket_order[0]) != str(order_id):
            return self._handoff(ticket_id, "We couldn't match this ticket to its order, so no change was made.",
                                 "ticket and delivery order do not match")
        if not order_id and recorded_ticket_order:
            order_id = _identifier(recorded_ticket_order[0])
        if not order_id:
            return self._handoff(ticket_id, "Could you confirm the order number so we can find the right box?",
                                 "order id is missing")

        order_response = self._call("orders_get", {"order_id": str(order_id)})
        if isinstance(order_response, dict) and order_response.get("refused"):
            return self._handoff(ticket_id, "We couldn't find the order record, so no change was made.",
                                 "order record is unavailable")
        order = _nested_record(order_response, "order")
        ticket_customer = _customer_id(ticket_response)
        customer = _customer_id(order_response, ticket_response)
        if ticket_customer and _customer_id(order_response) and ticket_customer != _customer_id(order_response):
            return self._handoff(ticket_id, "We couldn't verify that this order belongs to your ticket, so no change was made.",
                                 "ticket/order customer mismatch")
        if not customer:
            return self._handoff(ticket_id, "We couldn't verify the customer on this order, so no change was made.",
                                 "customer identity is missing")

        # Read the customer's order list while the ticket is being handled. It may
        # reveal a subscription pointer; every candidate order is re-read and checked.
        orders_response = self._call("orders_search", {"customer": customer})
        customer_order_ids = _order_ids(orders_response)
        related_order_records = [order_response]
        if not (isinstance(orders_response, dict) and orders_response.get("refused")):
            if len(customer_order_ids) > 30:
                return self._handoff(ticket_id, "We found several order records and need the team to confirm the right subscription.",
                                     "customer order list is ambiguous")
            for candidate_id in customer_order_ids:
                if candidate_id == str(order_id):
                    continue
                candidate_response = self._call("orders_get", {"order_id": candidate_id})
                if isinstance(candidate_response, dict) and candidate_response.get("refused"):
                    continue
                candidate_customer = _customer_id(candidate_response)
                if candidate_customer == customer:
                    related_order_records.append(candidate_response)

        # Look for duplicate tickets only for the seven documented request kinds.
        primary_ticket_id = ticket_id
        primary_ticket = ticket_response
        if request_kind in policy.DUPLICATE_REQUEST_KINDS:
            search_result = self._call("helpdesk_search", {"query": str(order_id)})
            candidates = []
            if not (isinstance(search_result, dict) and search_result.get("refused")):
                for other_id in _ticket_ids(search_result):
                    if other_id == ticket_id:
                        continue
                    other_response = self._call("helpdesk_get_ticket", {"ticket_id": other_id})
                    if isinstance(other_response, dict) and other_response.get("refused"):
                        continue
                    other_customer = _customer_id(other_response)
                    other_order = _field_values(other_response, ("order_id",))
                    if (other_customer == customer and other_order and str(other_order[0]) == str(order_id)
                            and classify_request(other_response) == request_kind
                            and not _has_merged_marker(other_response)):
                        candidates.append((other_id, other_response))
            if len(candidates) == 1:
                primary_ticket_id, primary_ticket = candidates[0]
                opened_at = _ticket_opened_at(primary_ticket, opened_at)
                merged = self._mutate(ticket_id, "merge_into_" + primary_ticket_id, "helpdesk_merge", {
                    "ticket_id": ticket_id, "into_ticket_id": primary_ticket_id,
                })
                if isinstance(merged, dict) and merged.get("refused"):
                    return self._finish(ticket_id, "Duplicate could not be safely merged; no further action was taken.")
                older_result = self.store.get_value("ticket_result:" + primary_ticket_id)
                if older_result:
                    return self._finish(ticket_id, "Duplicate ticket merged into the earlier ticket; no second action or reply was made.")
            elif len(candidates) > 1:
                return self._handoff(ticket_id, "We found earlier tickets about this order and need the team to confirm which one to continue.",
                                     "more than one duplicate candidate; cannot prove which is older")

        if primary_ticket_id != ticket_id:
            completed = self.store.get_value("ticket_result:" + primary_ticket_id)
            if completed:
                return self._finish(ticket_id, "Duplicate ticket merged into the earlier ticket; no second action or reply was made.")

        subscription_id, subscription_response = self._resolve_subscription(
            ticket_id, text, ticket_response, order_response, related_order_records, customer)
        subscription = _nested_record(subscription_response or {}, "subscription") if subscription_response else {}

        if request_kind == "other":
            return self._handoff(primary_ticket_id,
                                 "Our team will take a look and follow up with you.",
                                 "request kind is not covered by the stated box rules")
        if request_kind in ("skip", "pause", "cancel", "swap") and not subscription_id:
            return self._handoff(primary_ticket_id,
                                 "We couldn't confirm the subscription for this box, so no change was made.",
                                 "subscription id or matching subscription record is missing")

        if request_kind in ("skip", "pause", "cancel", "address", "swap"):
            try:
                cutoffs = self._call("kitchen_get_cutoffs", {})
            except Exception:
                cutoffs = None
            if isinstance(cutoffs, dict) and cutoffs.get("refused"):
                cutoffs = None
            if not cutoffs:
                return self._handoff(primary_ticket_id,
                                     "We couldn't verify the kitchen cutoff, so no change was made.",
                                     "live kitchen cutoff is unavailable")
        else:
            cutoffs = None

        if request_kind in ("missing_item", "spoiled_item"):
            # Team rules override stale changes-page text; still read the live page
            # set for context and use only page ids the tool actually returns.
            self._read_policy_pages(("changes",))
            return self._complaint(primary_ticket_id, request_kind, text, ticket_response,
                                   order_id, order_response, subscription_response, opened_at)
        if request_kind == "swap":
            self._read_policy_pages(("allergens",))
        return self._change_box(primary_ticket_id, request_kind, text, order_id,
                                order_response, subscription_id, subscription_response,
                                subscription, opened_at, cutoffs, related_order_records)

    def _read_policy_pages(self, wanted):
        try:
            listing = self._call("policy_list", {})
        except Exception:
            return
        if isinstance(listing, dict) and listing.get("refused"):
            return
        ids = []
        for record in _records(listing):
            page_id = record.get("id")
            if isinstance(page_id, str) and page_id in wanted:
                ids.append(page_id)
        for page_id in dict.fromkeys(ids):
            try:
                self._call("policy_read", {"page_id": page_id})
            except Exception:
                continue

    def _resolve_subscription(self, ticket_id, text, ticket, order, related_orders, customer):
        candidate_ids = _subscription_ids(ticket, order, *related_orders)
        mentioned = _subscription_id_from_text(text)
        if mentioned:
            candidate_ids.append(mentioned)
        candidate_ids = list(dict.fromkeys(candidate_ids))
        checked = []
        for subscription_id in candidate_ids:
            response = self._call("orders_get_subscription", {"subscription_id": subscription_id})
            if isinstance(response, dict) and response.get("refused"):
                continue
            owner = _customer_id(response)
            if owner == customer:
                checked.append((subscription_id, response))
        if len(checked) == 1:
            return checked[0]
        if len(checked) > 1:
            # If the order itself names exactly one of these, that record is the
            # direct link; otherwise selecting among subscriptions would be a guess.
            direct = set(_subscription_ids(ticket, order))
            matches = [pair for pair in checked if pair[0] in direct]
            if len(matches) == 1:
                return matches[0]
            return None, None
        return None, None

    def _delivery_day(self, order_response, subscription_response):
        for source in (subscription_response, order_response):
            if not source:
                continue
            values = _field_values(source, ("delivery_day", "delivery_day_name"))
            for value in values:
                day = normalize_delivery_day(value)
                if day:
                    return day
        return None

    def _delivery_date(self, order_response):
        for record in _records(order_response):
            value = record.get("delivered_at")
            if isinstance(value, dict):
                value = value.get("local") or value.get("datetime") or value.get("date")
            if isinstance(value, str):
                try:
                    return date.fromisoformat(value[:10])
                except ValueError:
                    continue
        return None

    def _change_box(self, ticket_id, kind, text, order_id, order_response,
                    subscription_id, subscription_response, subscription, virtual_now, cutoffs,
                    related_order_records):
        try:
            now = parse_virtual_now(virtual_now, policy.TIME_ZONE)
        except UnknownCutoff:
            return self._handoff(ticket_id, "We couldn't verify the request time, so no change was made.",
                                 "virtual clock is missing or invalid")
        cutoffs = apply_policy_cutoffs(cutoffs, virtual_now)
        day = self._delivery_day(order_response, subscription_response)
        if not day:
            order_date = self._delivery_date(order_response)
            if order_date:
                day = {1: "tue", 3: "thu", 5: "sat"}.get(order_date.weekday())
        if kind in ("skip", "pause", "swap", "cancel") and not day:
            return self._handoff(ticket_id, "We couldn't confirm which delivery day this subscription uses, so no change was made.",
                                 "delivery day is missing")
        action = {"skip": "subscription_skip", "pause": "subscription_pause",
                  "cancel": "subscription_cancel", "swap": "subscription_swap"}.get(kind)
        if kind == "address":
            address = extract_address(text)
            if not address:
                return self._handoff(ticket_id, "Please send the full delivery address you'd like us to use.",
                                     "requested address is missing", waiting=True)
            delivery_date = self._delivery_date(order_response)
            if not delivery_date or not day:
                return self._handoff(ticket_id, "We couldn't confirm which box this address change is for, so no address was changed.",
                                     "order delivery date or day is missing")
            try:
                cutoff = cutoff_for_delivery(delivery_date, day, cutoffs)
            except UnknownCutoff:
                return self._handoff(ticket_id, "We couldn't verify the box cutoff, so no address was changed.",
                                     "address change cutoff is unknown")
            target_order_id = str(order_id)
            if now >= cutoff:
                # A closed box cannot be edited safely. Choose a later customer
                # order only if the already-read customer records identify it.
                candidates = []
                customer = _customer_id(order_response)
                for record in _records(related_order_records):
                    candidate_id = record.get("order_id")
                    date_value = record.get("delivered_at")
                    if isinstance(date_value, str):
                        try:
                            candidate_date = date.fromisoformat(date_value[:10])
                        except ValueError:
                            continue
                        if candidate_id and candidate_id != order_id and candidate_date > delivery_date:
                            candidates.append((candidate_date, str(candidate_id)))
                if not candidates:
                    return self._handoff(ticket_id, "That box has passed its kitchen cutoff; our team will update the next eligible delivery.",
                                         "address change is after cutoff and no next order record was identified")
                candidates.sort()
                target_order_id = candidates[0][1]
            result = self._mutate(ticket_id, "orders_update_address", "orders_update_address", {
                "address": address, "order_id": target_order_id,
            })
            if isinstance(result, dict) and result.get("refused"):
                return self._handoff(ticket_id, "We couldn't change the delivery address, so our team will follow up.",
                                     "address update was refused")
            msg = "We've updated the delivery address on the eligible box under the kitchen cutoff rule. No money was charged or refunded."
            self._reply(ticket_id, "address_done", msg)
            self._status(ticket_id, policy.STATUS_COMPLETE, "address_done")
            return self._finish(ticket_id, "Address updated under the per-delivery-day cutoff rule; no money moved.")

        if kind == "skip":
            requested = extract_week(text)
            if requested:
                week = requested_week_for_box(requested, day, now, cutoffs)
            else:
                week = week_string(effective_delivery_date(now, day, cutoffs))
            if not week or parse_iso_week(week) is None:
                return self._handoff(ticket_id, "We couldn't safely identify the box week, so no skip was made.",
                                     "requested skip week is missing or past the applicable cutoff")
            result = self._mutate(ticket_id, "subscription_skip", "subscription_skip", {
                "subscription_id": subscription_id, "week": week,
            })
            if isinstance(result, dict) and result.get("refused"):
                return self._handoff(ticket_id, "We couldn't confirm the skip with the kitchen, so our team will follow up.",
                                     "subscription skip was refused")
            self.store.record_box_action(ticket_id, "skip", week, day)
            message = "We've recorded your box skip for %s under the per-delivery-day kitchen cutoff rule. No money was charged or refunded." % week
            self._reply(ticket_id, "skip_done", message)
            self._status(ticket_id, policy.STATUS_WAITING, "skip_review")
            return self._finish(ticket_id, "Skip submitted for %s under the cutoff rule; no money moved and subscription changes require review." % week)

        if kind == "pause":
            until_week = extract_pause_end_week(text)
            if not until_week or not parse_iso_week(until_week):
                return self._handoff(ticket_id, "Please tell us the ISO week when you'd like the pause to end; we won't choose a duration for you.",
                                     "pause end week is not stated; no default duration was provided", waiting=True,
                                     applied_rules=("Pause length is unresolved; missing dates are not guessed.",))
            result = self._mutate(ticket_id, "subscription_pause", "subscription_pause", {
                "subscription_id": subscription_id, "until_week": until_week,
            })
            if isinstance(result, dict) and result.get("refused"):
                return self._handoff(ticket_id, "We couldn't confirm the pause with the kitchen, so our team will follow up.",
                                     "subscription pause was refused")
            message = "We've submitted your pause through %s under the subscription review rule. No money was charged or refunded." % until_week
            self._reply(ticket_id, "pause_done", message)
            self._status(ticket_id, policy.STATUS_WAITING, "pause_review")
            return self._finish(ticket_id, "Pause submitted through %s; no money moved and subscription changes require review." % until_week)

        if kind == "cancel":
            delivery_date = self._delivery_date(order_response)
            if not delivery_date:
                return self._handoff(ticket_id, "We couldn't confirm the current box's cutoff, so no cancellation was made.",
                                     "order delivery date is missing")
            try:
                cutoff = cutoff_for_delivery(delivery_date, day, cutoffs)
            except UnknownCutoff:
                return self._handoff(ticket_id, "We couldn't verify the current box's cutoff, so no cancellation was made.",
                                     "cancellation cutoff is unknown")
            before = now < cutoff
            result = self._mutate(ticket_id, "subscription_cancel", "subscription_cancel", {
                "subscription_id": subscription_id,
            })
            if isinstance(result, dict) and result.get("refused"):
                return self._handoff(ticket_id, "We couldn't confirm the cancellation, so our team will follow up.",
                                     "subscription cancellation was refused")
            if before:
                detail = "The current box is stopped and cancellation applies from it onwards."
            else:
                detail = "The current box will ship as planned and cancellation applies from the following box."
            message = detail + " No money already paid will be refunded under the cancellation rule."
            self._reply(ticket_id, "cancel_done", message)
            self._status(ticket_id, policy.STATUS_WAITING, "cancel_review")
            return self._finish(ticket_id, detail + " No previously paid amount is refunded; cancellation requires review.")

        if kind == "swap":
            target = extract_target_meal(text)
            if not target:
                return self._handoff(ticket_id, "Please tell us which meal you'd like instead.",
                                     "replacement meal is missing", waiting=True)
            subscription_record = _record(subscription_response, ("subscription",))
            declared_value = subscription_record.get("allergens", subscription_record.get("declared_allergens"))
            if not isinstance(declared_value, (list, str)):
                return self._handoff(ticket_id, "We couldn't verify the allergens declared on the subscription, so no swap was made.",
                                     "subscription allergen list is missing")
            declared = set()
            if isinstance(declared_value, str):
                declared.add(declared_value.casefold())
            else:
                declared.update(str(item).casefold() for item in declared_value)
            meals = []
            for record in _records(subscription_response):
                name = record.get("name") or record.get("meal_name") or record.get("title")
                if isinstance(name, str):
                    meal_allergens = record.get("allergens")
                    if not isinstance(meal_allergens, (list, str)):
                        meals.append((name, None))
                        continue
                    meal_set = set()
                    if isinstance(meal_allergens, str):
                        meal_set.add(meal_allergens.casefold())
                    else:
                        meal_set.update(str(item).casefold() for item in meal_allergens)
                    meals.append((name, meal_set))
            matches = [(name, values) for name, values in meals if name.casefold() == target.casefold()]
            if len(matches) != 1:
                return self._handoff(ticket_id, "We couldn't match that replacement to one meal in the subscription record, so no swap was made.",
                                     "replacement meal is not unambiguously listed")
            meal_name, meal_allergens = matches[0]
            if meal_allergens is None:
                return self._handoff(ticket_id, "We couldn't verify the replacement meal's allergens, so no swap was made.",
                                     "replacement meal allergen list is missing")
            if policy.NEVER_SWAP_DECLARED_ALLERGEN and declared.intersection(meal_allergens):
                message = "We can't swap to %s because it contains an allergen declared on your subscription. No money was charged or refunded." % meal_name
                self._reply(ticket_id, "swap_allergen_refusal", message)
                self._status(ticket_id, policy.STATUS_COMPLETE, "swap_allergen_refusal")
                return self._finish(ticket_id, "Swap refused under the declared-allergen rule; no money moved.")
            result = self._mutate(ticket_id, "subscription_swap", "subscription_swap", {
                "subscription_id": subscription_id, "meal": meal_name,
            })
            if isinstance(result, dict) and result.get("refused"):
                return self._handoff(ticket_id, "We couldn't confirm the meal swap with the kitchen, so our team will follow up.",
                                     "subscription swap was refused")
            delivery_date = effective_delivery_date(now, day, cutoffs)
            week = week_string(delivery_date)
            self.store.record_box_action(ticket_id, "swap", week, day)
            self._reply(ticket_id, "swap_done", "We've submitted the meal swap for the next eligible box under the kitchen cutoff and allergen rules. No money was charged or refunded.")
            self._status(ticket_id, policy.STATUS_WAITING, "swap_review")
            return self._finish(ticket_id, "Swap submitted under cutoff and declared-allergen rules; no money moved and the change requires review.")

        return self._handoff(ticket_id, "Our team will take a look and follow up with you.",
                             "request kind is not actionable under the available rules")

    def _complaint(self, ticket_id, kind, text, ticket_response, order_id,
                   order_response, subscription_response, virtual_now):
        if not eligible_order_flags(order_response):
            return self._handoff(ticket_id,
                                 "We need our team to check this order's final-sale or gift-card status before handling a credit or refund. No money was moved.",
                                 "final_sale/gift_card status is true or missing")
        try:
            if not within_contact_window(order_response, virtual_now):
                return self._handoff(ticket_id,
                                     "This report is outside the seven-day contact window in our changes policy, so no money was moved. Our team will follow up.",
                                     "complaint is outside the 7-day delivery contact window",
                                     applied_rules=("The sampled changes policy requires contact within 7 days of delivery.",))
        except MissingRecordValue as exc:
            return self._handoff(ticket_id, "We couldn't confirm the delivery date, so no refund or credit was made.",
                                 str(exc))

        payment_response = self._call("payments_get", {"order_id": str(order_id)})
        if isinstance(payment_response, dict) and payment_response.get("refused"):
            return self._handoff(ticket_id, "We couldn't verify the order's remaining payment balance, so no money was moved.",
                                 "payment record is unavailable")
        change_applies = change_is_effective(virtual_now)
        has_photo = has_photo_attachment(ticket_response)
        if kind == "spoiled_item" and not has_photo:
            money_label = "card refund" if change_applies else "store credit"
            return self._handoff(ticket_id,
                                 "Please reply with a photo of the spoiled or damaged meal. We haven't issued a %s or moved any money." % money_label,
                                 "a photo is required for a spoiled/damaged item %s" % money_label,
                                 waiting=True,
                                 applied_rules=("Spoiled and damaged meals receive a %s only with a photo." % money_label,))

        try:
            meal_name, unit_price = price_for_meal(order_response, subscription_response, text)
            quantity = missing_quantity(text)
            if quantity is None:
                raise MissingRecordValue("the meal count is not usable")
            amount = unit_price * quantity
            remaining = remaining_minor(payment_response)
        except MissingRecordValue as exc:
            return self._handoff(ticket_id,
                                 "We couldn't confirm the meal's price or remaining balance from the records, so no money was moved. Our team will follow up.",
                                 str(exc),
                                 applied_rules=("The client's rule uses the recorded meal price; no price is inferred from customer text.",))
        if amount > remaining:
            return self._handoff(ticket_id,
                                 "The recorded meal amount is above the order's remaining refundable balance, so no money was moved. Our team will follow up.",
                                 "recorded meal amount exceeds payment remaining",
                                 applied_rules=("Refunds must not exceed the recorded remaining balance.",))

        if kind == "missing_item":
            action_tool = "payments_refund"
            action_reason = "Missing meal refund at the recorded meal price"
            rule_amount = "Missing meals are refunded to the card at the recorded meal price, per meal."
            if change_applies:
                needs_approval = amount > policy.MISSING_ITEM_APPROVAL_THRESHOLD_MINOR
            else:
                needs_approval = amount >= policy.STANDARD_REFUND_APPROVAL_THRESHOLD_MINOR
        elif change_applies:
            action_tool = "payments_refund"
            action_reason = "Spoiled or damaged meal card refund at the recorded meal price"
            rule_amount = "Spoiled/damaged meals are refunded to the card at the recorded meal price, only with a photo."
            needs_approval = amount >= policy.STANDARD_REFUND_APPROVAL_THRESHOLD_MINOR
        else:
            action_tool = "payments_issue_credit"
            action_reason = "Spoiled or damaged meal store credit at the recorded meal price"
            rule_amount = "Spoiled/damaged meals receive store credit at the recorded meal price, only with a photo."
            # The client says store credit needs review but did not define an amount
            # threshold. Hold all credits for accounts review rather than guessing.
            needs_approval = True

        if needs_approval:
            return self._request_money_approval(ticket_id, kind, action_tool, action_reason,
                                                amount, order_id, rule_amount)

        result = self._mutate(ticket_id, "money_" + kind, action_tool, {
            "amount": amount, "order_id": str(order_id), "reason": action_reason,
        }, amount)
        if isinstance(result, dict) and result.get("refused"):
            code = result.get("error")
            money_label = "refund" if action_tool == "payments_refund" else "store credit"
            return self._handoff(ticket_id,
                                 "The payment service did not approve the requested %s, so no additional money was moved. Our team will follow up." % money_label,
                                 "payment tool refused the action: " + str(code),
                                 applied_rules=(rule_amount, "A refund cannot exceed the recorded remaining balance."))
        if action_tool == "payments_refund":
            message = "We've requested a card refund of %s for %s at its recorded meal price. It is awaiting settlement; no other amount was charged." % (euro(amount), meal_name)
            self._reply(ticket_id, "refund_requested", message)
            self._status(ticket_id, policy.STATUS_WAITING, "refund_settlement")
            summary = "%s %s card refund requested; amount is the recorded meal price and is within the payment remaining balance." % (rule_amount, euro(amount))
        else:
            message = "We've submitted %s in store credit for %s at its recorded meal price, with your photo, for review. No amount was charged to your card." % (euro(amount), meal_name)
            self._reply(ticket_id, "credit_requested", message)
            self._status(ticket_id, policy.STATUS_WAITING, "credit_review")
            summary = "%s %s credit submitted for review; no charge was made." % (rule_amount, euro(amount))
        return self._finish(ticket_id, summary)

    def _request_money_approval(self, ticket_id, kind, action_tool, reason, amount, order_id, rule_amount):
        action_key = _idempotency_key(ticket_id, "approval_request")
        args = approval_request_arguments(ticket_id, kind, amount, action_key, reason)
        result = self._mutate(ticket_id, "approval_request", "teamchat_request_approval", {
            "amount": args["amount"], "channel": args["channel"], "reason": args["reason"],
            "subject": args["subject"],
        }, amount)
        if isinstance(result, dict) and result.get("refused"):
            return self._handoff(ticket_id,
                                 "Accounts approval could not be recorded, so no money has moved. Our team will follow up.",
                                 "approval request was refused",
                                 applied_rules=(rule_amount, "Required accounts review is not confirmed."))
        aliases = collect_id_like_values(result)
        # Keeping the ticket id lets the webhook's subject/summary fallback work
        # even if the approval service returns no recognizable approval id.
        self.store.add_approval_aliases(ticket_id, action_key, aliases + [ticket_id])
        pending = {
            "ticket_id": str(ticket_id), "order_id": str(order_id), "kind": kind,
            "tool": action_tool, "amount_minor": amount, "reason": reason,
            "rule_amount": rule_amount, "status": "pending",
        }
        self.store.set_value("approval:" + action_key, pending)
        message = "We've asked accounts to approve %s for this case under the meal-price rule. No money has moved yet. The team will follow up." % euro(amount)
        self._reply(ticket_id, "approval_requested", message)
        self._status(ticket_id, policy.STATUS_WAITING, "approval")
        return self._finish(ticket_id, "%s %s requires approval in #accounts before money moves; no amount has moved." % (rule_amount, euro(amount)))

    def handle_approval_decision(self, data):
        if not isinstance(data, dict):
            return {"status": "handled", "summary": "Approval event acknowledged; no matching request."}
        approval_id = data.get("approval_id")
        decision = data.get("decision")
        subject = data.get("subject", "")
        summary = data.get("summary", "")
        identifiers = decision_identifiers(data)
        if approval_id is not None:
            identifiers.insert(0, str(approval_id))
        matched = self.store.find_approval(identifiers, subject, summary)
        if not matched:
            return {"status": "handled", "summary": "Approval event acknowledged; no matching pending ticket was found."}
        ticket_id, action_key = matched["ticket_id"], matched["action_key"]
        with self._lock("approval:" + action_key):
            pending = self.store.get_value("approval:" + action_key)
            if not pending or pending.get("status") != "pending":
                return {"status": "handled", "summary": "Approval decision was already handled or is no longer pending."}
            if decision == "rejected":
                pending["status"] = "rejected"
                self.store.set_value("approval:" + action_key, pending)
                message = "Accounts could not approve this %s, so no money was moved. The Larkspur Pantry team will follow up." % ("refund" if pending["tool"] == "payments_refund" else "store credit")
                self._reply(ticket_id, "approval_rejected", message)
                self._status(ticket_id, policy.REJECTED_APPROVAL_STATUS, "approval_rejected")
                self.store.set_value("ticket_result:" + ticket_id, {"summary": "Approval rejected; no money moved; ticket left pending under the rejection default.", "status": "handled"})
                return {"status": "handled", "summary": "Approval rejected; no money moved; ticket left pending."}
            if decision != "approved":
                return {"status": "handled", "summary": "Approval event has no recognized decision; no money moved."}

            amount = pending.get("amount_minor")
            if not isinstance(amount, int) or amount < 1:
                return self._handoff(ticket_id, "We couldn't verify the approved amount, so no money was moved.",
                                     "saved approval amount is missing")
            event_amount = data.get("amount")
            if isinstance(event_amount, int) and event_amount != amount:
                return self._handoff(ticket_id, "The approval amount does not match this case, so no money was moved.",
                                     "approval amount mismatch")
            if approval_id:
                approval_record = self._call("teamchat_get_approval", {"approval_id": str(approval_id)})
                if isinstance(approval_record, dict) and approval_record.get("refused"):
                    return {"status": "handled", "summary": "Approval could not be verified; no money moved."}
                statuses = _field_values(approval_record, ("status", "decision"))
                if statuses and not any(str(value).casefold() == "approved" for value in statuses):
                    return {"status": "handled", "summary": "Approval record is not approved; no money moved."}

            order_response = self._call("orders_get", {"order_id": pending["order_id"]})
            if isinstance(order_response, dict) and order_response.get("refused"):
                return self._handoff(ticket_id, "We couldn't re-check the order, so no money was moved.",
                                     "order unavailable during approval completion")
            if not eligible_order_flags(order_response):
                return self._handoff(ticket_id, "We couldn't verify this order's eligibility, so no money was moved.",
                                     "final_sale/gift_card status is true or missing")
            payment_response = self._call("payments_get", {"order_id": pending["order_id"]})
            if isinstance(payment_response, dict) and payment_response.get("refused"):
                return self._handoff(ticket_id, "We couldn't verify the order's remaining balance, so no money was moved.",
                                     "payment record unavailable during approval completion")
            try:
                if not is_within_remaining(amount, payment_response):
                    return self._handoff(ticket_id, "The approved amount is above the order's remaining balance, so no money was moved.",
                                         "approved amount exceeds remaining balance")
            except MissingRecordValue:
                return self._handoff(ticket_id, "We couldn't verify the order's remaining balance, so no money was moved.",
                                     "payment remaining is missing")

            action = "approved_money_" + pending["kind"]
            result = self._mutate(ticket_id, action, pending["tool"], {
                "amount": amount, "order_id": pending["order_id"], "reason": pending["reason"],
            }, amount)
            if isinstance(result, dict) and result.get("refused"):
                pending["status"] = "approved_but_payment_refused"
                self.store.set_value("approval:" + action_key, pending)
                return self._handoff(ticket_id, "Accounts approved %s, but the payment tool refused it; no money moved. The team will follow up." % euro(amount),
                                     "payment refused after approval: " + str(result.get("error")),
                                     applied_rules=(pending["rule_amount"], "Accounts approval was recorded before any money action."))
            pending["status"] = "executed"
            self.store.set_value("approval:" + action_key, pending)
            if pending["tool"] == "payments_refund":
                message = "Accounts approved a card refund of %s at the recorded meal price. It is awaiting settlement; no other amount was charged." % euro(amount)
            else:
                message = "Accounts approved %s in store credit at the recorded meal price. No amount was charged to your card." % euro(amount)
            self._reply(ticket_id, "approval_approved", message)
            self._status(ticket_id, policy.STATUS_WAITING, "approved_money_pending")
            self.store.set_value("ticket_result:" + ticket_id, {"summary": "Approval granted and %s action completed for %s; awaiting any required settlement." % (pending["tool"], euro(amount)), "status": "handled"})
            return {"status": "handled", "summary": "Approval granted; %s action completed for %s." % (pending["tool"], euro(amount))}

    def handle_webhook(self, event):
        if not isinstance(event, dict):
            return {"status": "handled", "summary": "Unknown world event acknowledged."}
        event_type = event.get("type")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if event_type == "approval.decided":
            return self.handle_approval_decision(data)
        if event_type == "refund.settled":
            # The client has not answered what to do after settlement. The shared
            # contract says acknowledge the event and do nothing unless mold.json
            # says otherwise; no guessed reply or status transition is made.
            return {"status": "handled", "summary": "Refund settlement acknowledged; no further action is specified."}
        return {"status": "handled", "summary": "Unknown world event acknowledged; no action taken."}

    def handle_schedule(self, kind, payload, virtual_now):
        job = kind.split(".", 1)[1] if isinstance(kind, str) and "." in kind else None
        if isinstance(payload, dict) and isinstance(payload.get("job"), str):
            job = payload["job"]
        if job != "packing_report":
            return {"status": "handled", "summary": "Unspecified scheduled job acknowledged; no action taken."}
        week, summary = report_for_delivery(virtual_now, payload, self.store)
        if not week or not summary:
            return {"status": "handled", "summary": "Packing report week did not match the previous ISO week; no report was filed."}
        action = "packing_report_" + week
        key = _idempotency_key("schedule:" + week, action)
        existing = self.store.effect(key)
        if existing and not existing["result"].get("in_progress"):
            return {"status": "handled", "summary": "Packing report for %s was already filed." % week}
        if not existing:
            self.store.claim_once(key, action, None)
        result = self._call("kitchen_file_packing_report", {
            "idempotency_key": key, "summary": summary, "week": week,
        })
        self.store.finish_effect(key, result)
        if isinstance(result, dict) and result.get("refused"):
            return {"status": "handled", "summary": "Packing report for %s was refused; no duplicate report will be filed." % week}
        return {"status": "handled", "summary": "Filed the previous ISO week's packing report (%s), with skips, pauses and swaps per delivery day." % week}
