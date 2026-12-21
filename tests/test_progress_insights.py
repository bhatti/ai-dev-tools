"""Tests for scripts/common/progress/insights.py: weekly per-day counts from dated events.

Spec: columns are Mon..Fri of the current week; days after today are unknown ("—"), not 0; a metric whose source could not be
read is unknown for every day; weekend events are ignored; last week is the previous Mon..Fri.
"""

from datetime import date

from scripts.common.progress import insights

THU = date(2026, 12, 17)   # the week of Mon 14th
KINDS = ["merged", "approved", "reviewed", "authored", "bugs"]


def ev(kind, day, who="Ann", hour=10):
    return {"kind": kind, "who": who, "when": f"2026-12-{day:02d}T{hour:02d}:00:00+00:00", "ref": f"r{day}", "url": "u", "title": "t"}


def row(g, label):
    return dict(g["rows"])[label]


def test_week_start_is_monday():
    assert insights.week_start(THU) == date(2026, 12, 14) and insights.week_start(date(2026, 12, 14)) == date(2026, 12, 14)
    assert insights.week_start(date(2026, 12, 20)) == date(2026, 12, 14)   # Sunday belongs to the week that began Monday


def test_columns_are_the_weekdays_plus_totals():
    g = insights.grid([], THU, KINDS)
    assert g["columns"] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Week", "Last week"]


def test_counts_land_on_their_weekday_and_total():
    g = insights.grid([ev("merged", 14), ev("merged", 14), ev("merged", 16)], THU, KINDS)
    assert row(g, "PRs merged") == [2, 0, 1, 0, None, 3, 0]


def test_days_after_today_are_unknown_not_zero():
    assert row(insights.grid([], THU, KINDS), "Approvals given")[4] is None
    assert row(insights.grid([], date(2026, 12, 14), KINDS), "Approvals given")[:5] == [0, None, None, None, None]


def test_last_week_total():
    g = insights.grid([ev("approved", 8), ev("approved", 10), ev("approved", 15)], THU, KINDS)
    assert row(g, "Approvals given")[5:] == [1, 2]


def test_weekend_events_are_ignored():
    assert row(insights.grid([ev("merged", 13), ev("merged", 12)], THU, KINDS), "PRs merged")[5:] == [0, 0]


def test_unavailable_metric_is_unknown_for_every_column():
    g = insights.grid([ev("merged", 14)], THU, ["merged"])   # only "merged" could be read
    assert row(g, "PRs merged")[0] == 1
    assert row(g, "Bugs filed") == [None] * 7


def test_who_filter_keeps_only_those_people():
    g = insights.grid([ev("merged", 14, "Ann"), ev("merged", 14, "Bob")], THU, KINDS, who={"Ann"})
    assert row(g, "PRs merged")[0] == 1


def test_naive_and_zulu_timestamps_parse():
    events = [{"kind": "merged", "who": "A", "when": "2026-12-14T10:00:00Z"}, {"kind": "merged", "who": "A", "when": "2026-12-14"}]
    assert row(insights.grid(events, THU, KINDS), "PRs merged")[0] == 2


def test_event_with_unreadable_time_is_dropped():
    assert row(insights.grid([{"kind": "merged", "who": "A", "when": "soon"}], THU, KINDS), "PRs merged")[5] == 0
