"""What changed between two readings of a location's alerts.

AlertTracker does no I/O: pass it each result of get_alerts() or
async_get_alerts().
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, NamedTuple

from . import meteoalert
from .meteoalert import SEVERITIES, JSONObject, _moment, awareness_level

ISSUED: Literal["issued"] = "issued"
UPDATED: Literal["updated"] = "updated"
ENDED: Literal["ended"] = "ended"

# A message that expires this soon after it was sent withdraws a warning
# rather than giving one, as Portugal's updates do
WITHDRAWN_WITHIN = timedelta(minutes=5)
# Alerts sent closer together than this are one batch, in which two alike are
# separate warnings, such as Germany's for different altitudes
SAME_BATCH = timedelta(hours=1)

# One CAP reference. A sender can have spaces in it
REFERENCE = re.compile(r"[^,\s][^,]*,([^,\s]+),\d{4}-\d\d-\d\dT[^\s,]+")

_MIN = datetime.min.replace(tzinfo=timezone.utc)
_MAX = datetime.max.replace(tzinfo=timezone.utc)


class AlertChange(NamedTuple):
    """An alert that was issued, updated or ended, as get_alerts() gives it.
    previous is the alert an updated one replaces."""

    type: Literal["issued", "updated", "ended"]
    alert: JSONObject
    previous: JSONObject | None = None


class AlertTracker:
    """Tells new alerts for one location from updates of known ones.

    Following CAP references isn't enough. Some countries never link an
    update to the alert it replaces, and others send an all-clear for the old
    alert and a new, unlinked one. In a 48-hour recording of every feed (30
    Dec 2026 to 1 Jan 2027), 38% of the alerts that looked new only replaced
    another. So an unlinked alert also counts as an update when one for the
    same hazard and an overlapping time left the feed since the last update.

    known is None before the first update. Afterwards it lists the current
    alerts, and it's JSON-safe: store it, and pass it to a new tracker for the
    same location to carry on after a restart.
    """

    def __init__(self, known: list[JSONObject] | None = None) -> None:
        self.known = known

    def update(self, alerts: list[JSONObject]) -> list[AlertChange]:
        """The changes since the last update, or [] the first time.

        Ended alerts come first, then the others in the order given. An update
        that changes neither the level nor the times isn't reported, nor is an
        alert that only repeats one still listed.
        """
        now = meteoalert._utcnow()
        current = {alert["identifier"]: alert for alert in alerts
                   if alert.get("identifier") and _warns(alert, now)}
        known = self.known
        self.known = list(current.values())
        if known is None:
            return []

        before = {alert["identifier"]: alert for alert in known}
        gone = {key: alert for key, alert in before.items() if key not in current}
        added = {key: alert for key, alert in current.items() if key not in before}

        replaced: dict[str, JSONObject] = {}
        for key, alert in added.items():
            linked = [before[old] for old in _references(alert) if old in before]
            if linked:
                # The newest, when it lists every version before it, and the
                # most alike of several sent together
                replaced[key] = max(linked, key=lambda old: (
                    _moment(old.get("sent")) or _MIN, _likeness(alert, old, now)))
                for old in linked:
                    gone.pop(old["identifier"], None)
        replaced.update(_pair(
            [alert for key, alert in added.items() if key not in replaced],
            [alert for alert in gone.values() if not _expired(alert, now)], now))
        for old in replaced.values():
            gone.pop(old["identifier"], None)

        changes = []
        for alert in gone.values():
            # When several become one, or a repeat is still listed, the
            # warning goes on
            goes_on = (not _expired(alert, now)
                       and any(_same_hazard(alert, new) and _overlap(alert, new)
                               for new in added.values())
                       or any(_repeats(alert, other, now) for other in current.values()))
            if not goes_on:
                changes.append(AlertChange(ENDED, alert))

        listed = {key: alert for key, alert in current.items() if key in before}
        for key, alert in added.items():
            if key in replaced:
                if _content(alert, now) != _content(replaced[key], now):
                    changes.append(AlertChange(UPDATED, alert, replaced[key]))
            elif not any(_repeats(alert, other, now) for other in listed.values()):
                changes.append(AlertChange(ISSUED, alert))
            listed[key] = alert
        return changes


def _warns(alert: JSONObject, now: datetime) -> bool:
    """Whether an alert gives a current warning, rather than ending one"""
    sent, expires = _moment(alert.get("sent")), _moment(alert.get("expires"))
    return not (
        alert.get("message_type") == "Cancel"
        or alert.get("responseType") == "AllClear"
        or awareness_level(alert) == 1
        or _expired(alert, now)
        or sent and expires and expires <= sent + WITHDRAWN_WITHIN)


def _expired(alert: JSONObject, now: datetime) -> bool:
    return _span(alert)[1] <= now


def _references(alert: JSONObject) -> list[str]:
    """The identifiers in CAP references ("sender,identifier,sent ...")"""
    return REFERENCE.findall(str(alert.get("references") or ""))


def _level(alert: JSONObject) -> int:
    """The awareness level (1 to 4), or from the severity without one"""
    level = awareness_level(alert)
    if level is not None:
        return level
    severity = alert.get("severity")
    return SEVERITIES.index(severity) if severity in SEVERITIES else 0


def _hazard(alert: JSONObject) -> str:
    """The awareness type's number ("1; Wind"), or the event without one"""
    return str(alert.get("awareness_type") or alert.get("event")).split(";")[0].strip()


def _same_hazard(first: JSONObject, second: JSONObject) -> bool:
    return _hazard(first) == _hazard(second)


def _span(alert: JSONObject) -> tuple[datetime, datetime]:
    """When an alert starts and ends, open-ended where it doesn't say"""
    start = _moment(alert.get("onset")) or _moment(alert.get("effective"))
    return start or _MIN, _moment(alert.get("expires")) or _MAX


def _overlap(first: JSONObject, second: JSONObject) -> timedelta:
    """How long two alerts are both in force"""
    (start1, end1), (start2, end2) = _span(first), _span(second)
    return max(min(end1, end2) - max(start1, start2), timedelta(0))


def _content(alert: JSONObject, now: datetime) -> tuple[int, datetime, datetime]:
    """What an update has to change to be reported: the level, the end, and
    the start unless it's in the past"""
    start, end = _span(alert)
    return _level(alert), max(start, now), end


def _likeness(new: JSONObject, old: JSONObject, now: datetime) -> tuple[bool, int, timedelta]:
    """How alike two alerts are, the most alike highest"""
    return (_content(new, now) == _content(old, now),
            -abs(_level(new) - _level(old)), _overlap(new, old))


def _repeats(alert: JSONObject, other: JSONObject, now: datetime) -> bool:
    """Whether an alert says nothing that another one doesn't: a copy, or one
    from another batch within the other's time and no more severe"""
    if (alert["identifier"] == other["identifier"] or not _same_hazard(alert, other)
            or alert.get("event") != other.get("event")):
        return False
    level, start, end = _content(alert, now)
    other_level, other_start, other_end = _content(other, now)
    if (level, start, end) == (other_level, other_start, other_end):
        return True
    sent, other_sent = _moment(alert.get("sent")), _moment(other.get("sent"))
    return bool(
        level <= other_level and start >= other_start and end <= other_end
        and sent and other_sent and abs(sent - other_sent) > SAME_BATCH)


def _pair(added: list[JSONObject], gone: list[JSONObject],
          now: datetime) -> dict[str, JSONObject]:
    """{identifier: the alert it replaces}, one to one and the most alike
    first: one old alert split into several is one update, and the rest new"""
    def rank(new: JSONObject, old: JSONObject) -> tuple[Any, ...]:
        return (new.get("event") == old.get("event"), _likeness(new, old, now),
                new["identifier"], old["identifier"])

    candidates = sorted(((rank(new, old), new, old) for new in added for old in gone
                         if _same_hazard(new, old) and _overlap(new, old)),
                        key=lambda candidate: candidate[0], reverse=True)
    pairs: dict[str, JSONObject] = {}
    taken = set()
    for _, new, old in candidates:
        if new["identifier"] not in pairs and old["identifier"] not in taken:
            pairs[new["identifier"]] = old
            taken.add(old["identifier"])
    return pairs
