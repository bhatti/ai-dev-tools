"""Gather standup signals from GitHub (via gh CLI) and optionally Slack.

Usage:
    python -m scripts.standup.gather_gh

Required env: GH_ORG, GH_REPO, GH_TOKEN
Optional env:
    SLACK_BOT_TOKEN, SLACK_CHANNEL (default: standup)
    STANDUP_TEAM_MEMBERS  comma-separated GitHub logins to scope brief;
                          default is all assignees with open issues
    STANDUP_LOOKBACK_HOURS   hours of history to consider (default: 26)
    STANDUP_STALE_DAYS       days without update before an issue is stale (default: 2)

Writes:
    /workspace/signals.json         raw gathered data consumed by synthesize.py
    /workspace/gather_result.json   {"status":"DONE",...} or {"status":"ERROR",...}

Exit codes: 0=done, 1=error
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, datetime, timezone, timedelta

from scripts.common.pr_metrics import STANDUP_COLUMNS, enrich_with_signals
from scripts.common.config import load_config, get_workspace_dir
from scripts.common import scope
from scripts.common.progress import events as progress_events
from scripts.common.shell import run_cmd as _run
from scripts.common import sprint_load
from scripts.standup import points
from scripts.standup.slack_client import get_standup_messages


def _parse_team_filter(config: dict) -> list[str]:
    raw = config.get("STANDUP_TEAM_MEMBERS", "").strip()
    if raw in ("<no value>", "{{.StandupTeamMembers}}"):
        return []
    return [m.strip() for m in raw.split(",") if m.strip()]


# ---------------------------------------------------------------------------
# GitHub helpers (gh CLI)
# ---------------------------------------------------------------------------

def get_open_issues(config: dict, state: str = "open") -> list[dict]:
    """Return open (or, with ``state="closed"``, finished) issues scoped to the team's sprint (milestone) or assignees.

    Filtering strategy:
    1. If GH_MILESTONE is set, fetch only issues in that milestone (sprint equivalent)
    2. If STANDUP_TEAM_MEMBERS is set, filter to issues assigned to team members
    3. Both can combine: milestone issues assigned to team members
    """
    org = config["GH_ORG"]
    repo = config["GH_REPO"]
    milestone = config.get("GH_MILESTONE", "").strip()

    cmd = [
        "gh", "issue", "list",
        "-R", f"{org}/{repo}",
        "--state", state,
        "--limit", "200",
        "--json", "number,title,body,url,labels,assignees,updatedAt,createdAt,comments,milestone",
    ]
    if milestone:
        cmd += ["--milestone", milestone]

    try:
        result = _run(cmd)
    except subprocess.CalledProcessError as e:
        print(f"[gather_gh] gh issue list failed (exit {e.returncode}): {e.stderr}", file=sys.stderr, flush=True)
        raise
    if not result.stdout.strip():
        return []
    try:
        issues = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        print(f"[gather_gh] failed to parse gh output: {e}", file=sys.stderr)
        return []

    team_filter = _parse_team_filter(config)
    if team_filter:
        issues = [
            i for i in issues
            if any(a["login"] in team_filter for a in i.get("assignees", []))
        ]

    if milestone:
        print(f"[gather_gh] milestone={milestone}: {len(issues)} issues", flush=True)

    return issues


_CI_FAILURE_STATES = frozenset({"FAILURE", "ERROR", "ACTION_REQUIRED", "CANCELLED", "TIMED_OUT", "STARTUP_FAILURE"})
_CI_PENDING_STATES = frozenset({"IN_PROGRESS", "QUEUED", "PENDING", "WAITING", "REQUESTED"})


def _compute_gh_ci_status(rollup: list) -> str:
    """Compute overall CI status from a GitHub statusCheckRollup array.

    Returns canonical values: "pass", "fail", "pending", or "unknown".
    Checks are a mix of CheckRun (__typename=CheckRun, conclusion/status fields)
    and StatusContext (__typename=StatusContext, state field).
    """
    if not rollup:
        return "unknown"
    for c in rollup:
        s = (c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
        if s in _CI_FAILURE_STATES:
            return "fail"
    for c in rollup:
        s = (c.get("status") or c.get("state") or "").upper()
        if s in _CI_PENDING_STATES:
            return "pending"
    return "pass"


def get_open_prs(config: dict, target_branch: str = "") -> list[dict]:
    """Return open PRs relevant to the team — authored by or requesting review from team members.

    When STANDUP_TEAM_MEMBERS is set, only returns PRs where:
    - The author is a team member, OR
    - A team member is requested as reviewer
    This scopes PRs to the sprint board participants.

    Optional target_branch: when non-empty, passes --base to gh pr list so only PRs
    targeting that branch are returned (server-side filter, reduces API payload).
    """
    org = config["GH_ORG"]
    repo = config["GH_REPO"]
    cmd = [
        "gh", "pr", "list",
        "-R", f"{org}/{repo}",
        "--state", "open",
        "--limit", "100",
        "--json", "number,title,author,createdAt,reviews,reviewRequests,url,headRefName,baseRefName,labels,statusCheckRollup",
    ]
    if target_branch:
        cmd += ["--base", target_branch]
    try:
        result = _run(cmd)
    except subprocess.CalledProcessError as e:
        print(f"[gather_gh] gh pr list failed (exit {e.returncode}): {e.stderr}", file=sys.stderr, flush=True)
        raise
    if not result.stdout.strip():
        return []
    try:
        raw_prs = json.loads(result.stdout)
    except json.JSONDecodeError:
        return []

    team_filter = _parse_team_filter(config)

    prs = []
    for pr in raw_prs:
        author = pr.get("author", {}).get("login", "unknown")
        reviewers = [r["login"] for r in pr.get("reviewRequests", [])]

        # Filter to team-relevant PRs: authored by team or review requested from team
        if team_filter:
            is_team_author = author in team_filter
            is_team_reviewer = any(r in team_filter for r in reviewers)
            if not is_team_author and not is_team_reviewer:
                continue

        created = pr.get("createdAt", "")
        try:
            age_hours = (
                datetime.now(timezone.utc)
                - datetime.fromisoformat(created.replace("Z", "+00:00"))
            ).total_seconds() / 3600
        except (ValueError, AttributeError):
            age_hours = 0

        review_states = [r.get("state", "") for r in pr.get("reviews", [])]
        has_approval = "APPROVED" in review_states

        # Track each reviewer's latest state; later reviews override earlier ones.
        last_state: dict[str, str] = {}
        for r in pr.get("reviews", []):
            login = (r.get("author") or {}).get("login", "")
            if login:
                last_state[login] = r.get("state", "")
        approved_logins = [login for login, state in last_state.items() if state == "APPROVED"]

        prs.append({
            "id": pr["number"],
            "title": pr.get("title", ""),
            "author": author,
            "created": created,
            "age_hours": round(age_hours, 1),
            "reviewers": reviewers,
            "has_approval": has_approval,
            "review_states": review_states,
            "approved_logins": approved_logins,
            "approval_count": len(approved_logins),
            "ci_status": _compute_gh_ci_status(pr.get("statusCheckRollup") or []),
            "url": pr.get("url", ""),
            "branch": pr.get("headRefName", ""),
            "target_branch": pr.get("baseRefName", ""),
            "labels": [lbl["name"] for lbl in pr.get("labels", []) if isinstance(lbl, dict)],
        })
    return prs


# ---------------------------------------------------------------------------
# Issue normalisation
# ---------------------------------------------------------------------------

def _normalise_issue(raw: dict, stale_cutoff: datetime, lookback_cutoff: datetime | None = None, closed: bool = False,
                     lane_overrides: dict | None = None) -> dict:
    if lookback_cutoff is None:
        lookback_cutoff = datetime.now(timezone.utc) - timedelta(hours=26)
    updated_str = raw.get("updatedAt", "")
    try:
        updated = datetime.fromisoformat(updated_str.replace("Z", "+00:00"))
        stale_days_count = (datetime.now(timezone.utc) - updated).days
        is_stale = updated < stale_cutoff
    except (ValueError, AttributeError):
        stale_days_count = 0
        is_stale = False

    label_names = [lbl["name"] for lbl in raw.get("labels", [])]
    is_blocked = any("blocked" in lbl.lower() for lbl in label_names)
    assignees = [a["login"] for a in raw.get("assignees", [])]

    # Filter comments to the lookback window (gh returns all historical comments)
    recent_comments = []
    for c in raw.get("comments", []):
        created_str = c.get("createdAt", "")
        try:
            created = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            continue
        if created >= lookback_cutoff:
            recent_comments.append({
                "author": c.get("author", {}).get("login", "unknown"),
                "text": c.get("body", ""),
                "created": created_str,
            })

    return {
        "key": f"#{raw['number']}",
        "number": raw["number"],
        "summary": raw.get("title", ""),
        "status": "closed" if closed else "open",
        "assignee": assignees[0] if assignees else "unassigned",
        "assignees": assignees,
        "updated": updated_str,
        "stale_days": stale_days_count,
        "is_stale": is_stale,
        "is_blocked": is_blocked,
        "labels": label_names,
        "due_date": (raw.get("milestone") or {}).get("dueOn"),
        "recent_comments": recent_comments,
        "url": raw.get("url", ""),
        **points.github_lane_and_points(label_names, closed, lane_overrides),
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    config = load_config(required=["GH_ORG", "GH_REPO", "GH_TOKEN"])
    workspace_dir = get_workspace_dir(config)
    workspace_dir.mkdir(parents=True, exist_ok=True)

    lookback_hours = int(config.get("STANDUP_LOOKBACK_HOURS", "26"))
    stale_days = int(config.get("STANDUP_STALE_DAYS", "2"))
    stale_cutoff = datetime.now(timezone.utc) - timedelta(days=stale_days)
    lookback_cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
    team_filter = _parse_team_filter(config)

    print(
        f"[gather_gh] org={config['GH_ORG']} repo={config['GH_REPO']} "
        f"lookback={lookback_hours}h stale_after={stale_days}d",
        flush=True,
    )

    raw_issues = get_open_issues(config)
    print(f"[gather_gh] {len(raw_issues)} open issues fetched", flush=True)
    lane_overrides = sprint_load.overrides_from_env()
    issues = [_normalise_issue(r, stale_cutoff, lookback_cutoff, lane_overrides=lane_overrides) for r in raw_issues]

    # Derive team members from actual issue assignees so PR filtering is board-scoped
    team_members = sorted({i["assignee"] for i in issues if i["assignee"] != "unassigned"})
    print(f"[gather_gh] team members from issues: {team_members}", flush=True)

    open_prs = get_open_prs(config)
    # Filter PRs to team members derived from board issues (not all open PRs in the org)
    effective_team = team_filter or team_members
    if effective_team:
        filtered_prs = [
            pr for pr in open_prs
            if pr.get("author", "") in effective_team
            or any(r in effective_team for r in pr.get("reviewers", []))
        ]
        print(
            f"[gather_gh] {len(open_prs)} open PRs → {len(filtered_prs)} after team filter",
            flush=True,
        )
        open_prs = filtered_prs
    else:
        print(f"[gather_gh] {len(open_prs)} open PRs (no team filter)", flush=True)
    enrich_with_signals(open_prs, "github", config, columns=STANDUP_COLUMNS)

    # Finished work counts toward the sprint's points, but only a milestone says which sprint it belongs to.
    closed_issues = [_normalise_issue(r, stale_cutoff, lookback_cutoff, closed=True, lane_overrides=lane_overrides) for r in get_open_issues(config, state="closed")] if config.get("GH_MILESTONE", "").strip() else []

    slack_messages = get_standup_messages(config, lookback_hours)

    signals = {
        "gathered_at": datetime.now(timezone.utc).isoformat(),
        "tracker": "github",
        # current_user omitted — it is the API auth identity only and must not
        # anchor per-person analysis in synthesize.
        "team_members": team_members,
        "sprint": {},
        "all_sprints": [],
        "issues": issues,
        "points_known": points.points_known(issues + closed_issues),
        "done_issues": closed_issues,
        "open_prs": open_prs,
        "insights": progress_events.gather(config, "github", date.today()),
        "slack_messages": slack_messages,
        "config_summary": {
            "gh_org": config["GH_ORG"],
            "gh_repo": config["GH_REPO"],
            "lookback_hours": lookback_hours,
            "stale_days": stale_days,
            "slack_channel": config.get("SLACK_CHANNEL", ""),
            "team_filter": team_filter,
        },
    }

    signals = scope.apply(config, signals)   # --me narrows to the requester; counts below follow the narrowed data
    issues, open_prs, team_members = signals["issues"], signals["open_prs"], signals["team_members"]
    (workspace_dir / "signals.json").write_text(json.dumps(signals, indent=2))
    (workspace_dir / "gather_result.json").write_text(json.dumps({
        "status": "DONE",
        "tracker": "github",
        "issue_count": len(issues),
        "pr_count": len(open_prs),
        "slack_message_count": len(slack_messages),
        "sprint": "",
    }, indent=2))

    print(
        f"[gather_gh] done: {len(issues)} issues, {len(open_prs)} PRs, "
        f"{len(slack_messages)} Slack msgs",
        flush=True,
    )
    print(f"::add-task-context SELECTED_TRACKER::github", flush=True)
    print(f"::add-task-context ISSUE_COUNT::{len(issues)}", flush=True)
    print(f"::add-task-context PR_COUNT::{len(open_prs)}", flush=True)
    print(f"::add-task-context SLACK_MESSAGE_COUNT::{len(slack_messages)}", flush=True)
    print(f"::add-task-context TEAM_MEMBER_COUNT::{len(team_members)}", flush=True)
    sys.exit(0)


if __name__ == "__main__":
    from scripts.common.entrypoint import run_main
    run_main(main, "gather_result.json")
