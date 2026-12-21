"""Tests for scripts/common/progress/activity.py: one newest-first feed from PR events and ticket comments.

Spec: newest first; a relative time ("now", "5m", "3h", "2d"); merged and approved are successes, bugs are warnings, everything
else is info; bot authors are labelled; the feed is capped.
"""

from datetime import datetime, timezone

from scripts.common.progress import activity

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def ev(kind, when, who="Ann", title="Fix it", ref="#7", url="https://x.test/7"):
    return {"kind": kind, "who": who, "when": when, "title": title, "ref": ref, "url": url}


def test_ago_buckets():
    assert [activity.ago(NOW, w) for w in ("2026-12-21T12:00:00Z", "2026-12-21T11:55:00Z", "2026-12-21T09:00:00Z", "2026-12-19T12:00:00Z")] == ["now", "5m", "3h", "2d"]


def test_ago_unreadable_time_is_dash():
    assert activity.ago(NOW, "soon") == "—"


def test_newest_first_and_phrases():
    items = activity.feed([ev("merged", "2026-12-21T09:00:00Z"), ev("approved", "2026-12-21T11:00:00Z", who="Bob")], [], NOW)
    assert [i["who"] for i in items] == ["Bob", "Ann"]
    assert items[0]["text"] == "approved #7 Fix it" and items[1]["text"] == "merged #7 Fix it"


def test_tones():
    items = activity.feed([ev("merged", "2026-12-21T11:00:00Z"), ev("bugs", "2026-12-21T10:00:00Z", ref="A-1"), ev("reviewed", "2026-12-21T09:00:00Z")], [], NOW)
    assert [i["tone"] for i in items] == ["success", "warning", "info"]


def test_ticket_comments_join_the_feed():
    items = activity.feed([], [{"key": "A-1", "author": "Cy", "text": "looks <good>", "created": "2026-12-21T11:30:00.000+0000"}], NOW)
    assert items == [{"when": "30m", "who": "Cy", "text": "commented on A-1: looks <good>", "tone": "info"}]


def test_bot_authors_are_labelled():
    items = activity.feed([ev("reviewed", "2026-12-21T11:00:00Z", who="review-bot")], [], NOW)
    assert items[0]["who"] == "review-bot (bot)"


def test_long_comment_text_is_clipped():
    items = activity.feed([], [{"key": "A-1", "author": "Cy", "text": "x" * 500, "created": "2026-12-21T11:30:00Z"}], NOW)
    assert len(items[0]["text"]) <= 160 and items[0]["text"].endswith("…")


def test_feed_is_capped_to_the_limit():
    many = [ev("merged", f"2026-12-21T{h:02d}:00:00Z") for h in range(1, 12)]
    assert len(activity.feed(many, [], NOW, limit=5)) == 5


def test_events_with_unreadable_time_are_dropped():
    assert activity.feed([ev("merged", "soon")], [], NOW) == []
