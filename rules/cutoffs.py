"""Europe/Dublin delivery-day and ISO-week calculations (Python 3.7 compatible)."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, tzinfo

from . import policy


class UnknownCutoff(ValueError):
    pass


def _last_sunday(year, month):
    if month == 12:
        last = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() + 1) % 7)


class DublinTimezone(tzinfo):
    """Minimal Irish civil-time zone: GMT in winter, IST (UTC+1) in summer."""

    def _is_dst_wall(self, dt):
        if dt is None:
            return False
        start = _last_sunday(dt.year, 3)
        end = _last_sunday(dt.year, 10)
        current = dt.replace(tzinfo=None)
        start_wall = datetime.combine(start, time(2, 0))
        end_wall = datetime.combine(end, time(2, 0))
        return start_wall <= current < end_wall

    def utcoffset(self, dt):
        return timedelta(hours=1) if self._is_dst_wall(dt) else timedelta(0)

    def dst(self, dt):
        return timedelta(hours=1) if self._is_dst_wall(dt) else timedelta(0)

    def tzname(self, dt):
        return "IST" if self._is_dst_wall(dt) else "GMT"

    def fromutc(self, dt):
        if dt.tzinfo is not self:
            raise ValueError("fromutc: dt.tzinfo is not self")
        start = datetime.combine(_last_sunday(dt.year, 3), time(1, 0))
        end = datetime.combine(_last_sunday(dt.year, 10), time(1, 0))
        utc_wall = dt.replace(tzinfo=None)
        summer = start <= utc_wall < end
        return (dt + (timedelta(hours=1) if summer else timedelta(0))).replace(tzinfo=self)


_DUBLIN = DublinTimezone()


def timezone_for(tz_name):
    if tz_name != policy.TIME_ZONE:
        raise UnknownCutoff("unsupported timezone")
    return _DUBLIN


def parse_virtual_now(value, tz_name=policy.TIME_ZONE):
    if not isinstance(value, str) or not value:
        raise UnknownCutoff("virtual_now is missing")
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        zone = timezone_for(tz_name)
    except (ValueError, TypeError) as exc:
        raise UnknownCutoff("virtual_now or timezone is invalid") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    return moment.astimezone(zone)


def change_is_effective(ticket_opened_at):
    """Whether a ticket opened at this virtual time follows change order C2."""
    if not ticket_opened_at:
        return False
    try:
        opened = parse_virtual_now(ticket_opened_at, policy.TIME_ZONE)
        changed = parse_virtual_now(policy.POLICY_CHANGE_EFFECTIVE_AT, policy.TIME_ZONE)
    except (UnknownCutoff, ValueError, TypeError):
        return False
    return opened >= changed


def policy_cutoffs_for(ticket_opened_at):
    """The cutoff values that governed when the ticket was opened."""
    if change_is_effective(ticket_opened_at):
        return policy.CUTOFFS
    return policy.CUTOFFS_BEFORE_CHANGE


def apply_policy_cutoffs(cutoffs, ticket_opened_at):
    """Keep the live kitchen response, but apply the client's dated cutoff values."""
    if not isinstance(cutoffs, dict) or not isinstance(cutoffs.get("cutoffs"), dict):
        return cutoffs
    effective = dict(cutoffs)
    values = dict(cutoffs["cutoffs"])
    for day, (cutoff_day, cutoff_time) in policy_cutoffs_for(ticket_opened_at).items():
        values[day] = "%s %s" % (cutoff_day, cutoff_time)
    effective["cutoffs"] = values
    return effective


def normalize_delivery_day(value):
    if not isinstance(value, str):
        return None
    text = value.strip().casefold()
    aliases = {"tue": "tue", "tues": "tue", "tuesday": "tue",
               "thu": "thu", "thur": "thu", "thurs": "thu", "thursday": "thu",
               "sat": "sat", "saturday": "sat"}
    return aliases.get(text)


def _cutoff_data(cutoffs):
    if not isinstance(cutoffs, dict):
        raise UnknownCutoff("kitchen cutoffs are missing")
    values = cutoffs.get("cutoffs")
    tz_name = cutoffs.get("tz")
    if not isinstance(values, dict) or not isinstance(tz_name, str):
        raise UnknownCutoff("kitchen cutoff fields are missing")
    if tz_name != policy.TIME_ZONE:
        raise UnknownCutoff("kitchen timezone does not match the stated client timezone")
    return values, tz_name


def _parse_cutoff(value):
    if not isinstance(value, str):
        raise UnknownCutoff("cutoff value is missing")
    match = re.fullmatch(r"\s*(mon|tue|wed|thu|fri|sat|sun)\s+(\d{1,2}):(\d{2})\s*", value, re.IGNORECASE)
    if not match:
        raise UnknownCutoff("cutoff value is not understood")
    weekday = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}[match.group(1).lower()]
    hour, minute = int(match.group(2)), int(match.group(3))
    if hour > 23 or minute > 59:
        raise UnknownCutoff("cutoff time is invalid")
    return weekday, time(hour, minute)


def cutoff_for_delivery(delivery_date, delivery_day, cutoffs):
    values, tz_name = _cutoff_data(cutoffs)
    day = normalize_delivery_day(delivery_day)
    if day is None or day not in values:
        raise UnknownCutoff("delivery day has no known cutoff")
    cutoff_weekday, cutoff_time = _parse_cutoff(values[day])
    delivery_date = delivery_date.date() if isinstance(delivery_date, datetime) else delivery_date
    if not isinstance(delivery_date, date):
        raise UnknownCutoff("delivery date is invalid")
    days_back = (delivery_date.weekday() - cutoff_weekday) % 7
    if days_back == 0:
        days_back = 7
    cutoff_date = delivery_date - timedelta(days=days_back)
    return datetime.combine(cutoff_date, cutoff_time, timezone_for(tz_name))


def next_delivery_date(now, delivery_day):
    day = normalize_delivery_day(delivery_day)
    if day is None:
        raise UnknownCutoff("delivery day is missing or unsupported")
    desired = {"tue": 1, "thu": 3, "sat": 5}[day]
    delta = (desired - now.weekday()) % 7
    return now.date() + timedelta(days=delta)


def effective_delivery_date(now, delivery_day, cutoffs):
    """First box not already past its cutoff; equality counts as cutoff passed."""
    candidate = next_delivery_date(now, delivery_day)
    cutoff = cutoff_for_delivery(candidate, delivery_day, cutoffs)
    if now >= cutoff:
        candidate += timedelta(days=7)
    return candidate


def parse_iso_week(value):
    if not isinstance(value, str) or not re.fullmatch(policy.WEEK_ISO_PATTERN, value):
        return None
    try:
        year, week = int(value[:4]), int(value[-2:])
        jan4 = date(year, 1, 4)
        monday = jan4 - timedelta(days=jan4.isoweekday() - 1) + timedelta(weeks=week - 1)
        if monday.isocalendar()[0] != year or monday.isocalendar()[1] != week:
            return None
        return monday
    except (ValueError, OverflowError):
        return None


def week_string(day_value):
    day_value = day_value.date() if isinstance(day_value, datetime) else day_value
    iso = day_value.isocalendar()
    return "%04d-W%02d" % (iso[0], iso[1])


def requested_week_for_box(requested_week, delivery_day, now, cutoffs):
    monday = parse_iso_week(requested_week)
    day = normalize_delivery_day(delivery_day)
    if monday is None or day is None:
        return None
    offset = {"tue": 1, "thu": 3, "sat": 5}[day]
    delivery_date = monday + timedelta(days=offset)
    if delivery_date < now.date():
        return None
    if now >= cutoff_for_delivery(delivery_date, day, cutoffs):
        delivery_date += timedelta(days=7)
    return week_string(delivery_date)


def previous_iso_week(value, tz_name=policy.TIME_ZONE):
    now = parse_virtual_now(value, tz_name)
    previous = now.date() - timedelta(days=7)
    return week_string(previous)
