"""Ticket stage model: where each ticket is on its way from planned to done.

The stage comes from facts the tools already gather (the lane from ``sprint_load``, the PR linked by key in its title or
branch, that PR's human review activity). It is computed here, never by the model; an unknown lane is ``None`` ("—").
"""

from __future__ import annotations

import re

STAGES = ["Planned", "In progress", "PR open", "In review", "Done"]


def _mentions(key: str, text: str) -> bool:
    """Whole-token match: ``A-1`` is not in ``A-12`` but is in ``bugfix/A-1-thing``; ``#42`` is not in ``#421``."""
    return re.search(rf"(?<![\w#]){re.escape(key)}(?!\w)", text, re.I) is not None


def _linked(key: str, prs: list[dict]) -> list[dict]:
    return [p for p in prs if _mentions(key, f"{p.get('title', '')} {p.get('branch', '')}")]


def _reviewed(pr: dict) -> bool:
    s = pr.get("signals") or {}
    return bool(s.get("reviewers_human") or s.get("comments_human"))


def stage_of(issue: dict, prs: list[dict]) -> str | None:
    """Stage of one ticket given the open PRs; ``None`` when its lane is unknown."""
    lane = issue.get("lane")
    if lane == "done":
        return "Done"
    linked = _linked(issue.get("key", ""), prs)
    if lane == "review" or any(_reviewed(p) for p in linked):
        return "In review"
    if linked:
        return "PR open"
    return {"in_progress": "In progress", "pending": "Planned"}.get(lane)


def tracker_rows(issues: list[dict], prs: list[dict]) -> list[dict]:
    """Rows for ``components.stage_tracker``: sub-tasks left out (their points live on the parent), open work before finished."""
    rows = [{"key": i["key"], "title": i.get("summary", ""), "stage": stage_of(i, prs), "blocked": bool(i.get("is_blocked")), "url": i.get("url", "")}
            for i in issues if not i.get("is_subtask")]
    return sorted(rows, key=lambda r: (r["stage"] == "Done", r["key"]))


def _approvals(pr: dict) -> tuple[list[str], int | None]:
    """(approvers by name, approval count); the count is ``None`` when the tracker's list call did not say (never 0)."""
    signals = pr.get("signals") or {}
    if "approvers" in signals:
        return list(signals["approvers"]), len(signals["approvers"])
    if "has_approval" in pr:
        return list(pr.get("approved_logins") or []), pr.get("approval_count")
    return [], None


def needs_review_rows(prs: list[dict]) -> list[dict]:
    """Open PRs, longest waiting first, with CI state, approval count and the reviewers who have not approved."""
    rows = []
    for p in prs:
        approvers, approvals = _approvals(p)
        reviewers = p.get("reviewers") or []
        rows.append({
            "id": p.get("id"), "title": p.get("title", ""), "author": p.get("author", ""), "age_hours": p.get("age_hours"),
            "waiting_on": [r for r in reviewers if r not in approvers], "ci": p.get("ci_status"),
            "approvals": approvals, "url": p.get("url", ""),
        })
    return sorted(rows, key=lambda r: -(r["age_hours"] or 0))
