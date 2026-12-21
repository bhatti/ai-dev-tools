"""Weekly insights: how much each kind of work happened on each weekday, from dated events.

An event is ``{kind, who, when, ref, url, title}``; ``kind`` is one of ``METRICS``. The grid shows Mon..Fri of the current
week, the week's total and last week's total. A day that has not happened yet, and a metric whose source could not be read
(``available`` lists the readable kinds), is unknown (``None``, shown "—"), never 0.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta

METRICS = [("merged", "PRs merged"), ("approved", "Approvals given"), ("reviewed", "PRs reviewed"),
           ("authored", "PRs authored"), ("bugs", "Bugs filed")]
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri"]


def week_start(day: date) -> date:
    """The Monday of ``day``'s week."""
    return day - timedelta(days=day.weekday())


def window_start(today: date) -> date:
    """First day whose events the grid needs: the Monday of last week."""
    return week_start(today) - timedelta(days=7)


def _day_of(event: dict) -> date | None:
    try:
        return datetime.fromisoformat(str(event["when"]).replace("Z", "+00:00")).date()
    except (KeyError, ValueError):
        return None


def grid(events: Iterable[dict], today: date, available: Iterable[str], who: set[str] | None = None) -> dict:
    """``{columns, rows: [(label, values)]}``; values are Mon..Fri counts, then this week's and last week's totals."""
    monday = week_start(today)
    readable = set(available)
    counts: dict[tuple[str, date], int] = {}
    for e in events:
        day = _day_of(e)
        if day is None or day.weekday() > 4 or (who is not None and e.get("who") not in who):
            continue
        counts[(e.get("kind", ""), day)] = counts.get((e.get("kind", ""), day), 0) + 1

    rows = []
    for kind, label in METRICS:
        if kind not in readable:
            rows.append((label, [None] * (len(DAYS) + 2)))
            continue
        week = [counts.get((kind, monday + timedelta(days=i)), 0) if monday + timedelta(days=i) <= today else None for i in range(len(DAYS))]
        last = sum(counts.get((kind, monday - timedelta(days=7) + timedelta(days=i)), 0) for i in range(len(DAYS)))
        rows.append((label, [*week, sum(v for v in week if v), last]))
    return {"columns": [*DAYS, "Week", "Last week"], "rows": rows}
