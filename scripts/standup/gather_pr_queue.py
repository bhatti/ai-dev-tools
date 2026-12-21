"""Gather sprint PRs for the PR queue skill.

Approach (Jira/Bitbucket):
  1. Fetch the active sprint issues for the current user from Jira
  2. For each issue, query the Jira dev-status API to get linked Bitbucket PRs
     (GET /rest/dev-status/latest/issue/detail?issueId={id}&applicationType=bitbucket&dataType=pullrequest)
  3. Filter to OPEN PRs only, deduplicate across issues
  4. Add the open PRs whose title or branch names a sprint ticket (bot PRs have no dev-status link)
  5. Only with --reviewing in the Slack text: add the open non-draft PRs the requester is a listed reviewer of
     and that saw activity in the last REVIEW_RECENT_DAYS days (a bot lists the whole team as reviewers)
  6. Write /workspace/pr_queue.json (with --me: only the PRs the requester wrote or reviews)

  Steps 4-5 are Bitbucket server-side queries (q=): a busy repo has far more open PRs than the 250 its plain
  listing returns. The Jira dev-status API returns the PRs that developers linked to each Jira issue via commits
  or branch names, with reviewer/approval state included.

Approach (GitHub):
  1. Fetch all open PRs via gh CLI
  2. Write /workspace/pr_queue.json with reviewer/approval state

Tracker is selected by DEFAULT_TRACKER env var ("jira" or "github").
Fallback inference: Jira when JIRA_BASE_URL+JIRA_PROJECT are set, else GitHub.

Exit codes: 0=success, 1=error
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

from scripts.common.config import get_workspace_dir, load_config, worker_count
from scripts.common.pr_signals import tracker_name
from scripts.common import scope, team_resolver
from scripts.common.pr_metrics import QUEUE_COLUMNS, enrich_with_signals
from scripts.standup.gather_jira import (
    get_active_sprints,
    get_sprint_issues,
    search_open_issues,
    _jira_headers,
    _jira_base,
)
from scripts.standup.gather_gh import _parse_team_filter
from scripts.standup.bb_helpers import get_open_prs as bb_get_open_prs

_JIRA_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9_]+-\d+)\b")

# Jira statuses that indicate a PR is actively in code review.
_IN_REVIEW_STATUSES = {
    "in review",
    "code review",
    "review",
    "in code review",
    "ready for review",
    "peer review",
}


def _get_sprint_issues_with_ids(config: dict, workspace_dir: Path | None = None) -> tuple[list[dict], str]:
    """Return (list_of_issue_dicts, sprint_name) for the active sprint.

    Each issue dict has at minimum: key, id (numeric), summary, status.

    Fast path: reuse signals.json if already written by gather_jira.
    Falls back to Jira API when signals.json is absent or lacks numeric IDs.
    """
    if workspace_dir is None:
        workspace_dir = Path(config.get("WORKSPACE_DIR", "/workspace"))

    signals_path = workspace_dir / "signals.json"
    if signals_path.exists():
        try:
            signals = json.loads(signals_path.read_text())
            sprint_name = (signals.get("sprint") or {}).get("name", "") or ""
            issues = [
                i for i in signals.get("issues", [])
                if i.get("key") and i.get("id")
            ]
            if issues:
                print(
                    f"[gather_pr_queue] loaded {len(issues)} sprint issues from signals.json "
                    f"(sprint={sprint_name!r})",
                    flush=True,
                )
                return issues, sprint_name
        except Exception as e:
            print(f"[gather_pr_queue] warn: could not read signals.json: {e}", flush=True)

    active_sprints = get_active_sprints(config)
    sprint_name = ""
    issues: list[dict] = []

    if active_sprints:
        sprint = active_sprints[0]
        sprint_name = sprint.get("name", "")
        sprint_id = sprint["id"]
        team_filter = _parse_team_filter(config)
        print(f"[gather_pr_queue] active sprint: {sprint_name!r} (id={sprint_id})", flush=True)
        for raw in get_sprint_issues(config, sprint_id, team_filter or None):
            key = raw.get("key", "")
            numeric_id = str(raw.get("id", ""))
            if key and numeric_id:
                fields = raw.get("fields", {}) or {}
                issues.append({
                    "key": key,
                    "id": numeric_id,
                    "summary": (fields.get("summary") or "")[:80],
                    "status": ((fields.get("status") or {}).get("name") or ""),
                    "priority": ((fields.get("priority") or {}).get("name") or ""),
                    "labels": fields.get("labels") or [],
                })

    if not issues:
        print("[gather_pr_queue] no sprint issues found, falling back to open issues", flush=True)
        for raw in search_open_issues(config):
            key = raw.get("key", "")
            numeric_id = str(raw.get("id", ""))
            if key and numeric_id:
                fields = raw.get("fields", {}) or {}
                issues.append({
                    "key": key,
                    "id": numeric_id,
                    "summary": (fields.get("summary") or "")[:80],
                    "status": ((fields.get("status") or {}).get("name") or ""),
                    "priority": ((fields.get("priority") or {}).get("name") or ""),
                    "labels": fields.get("labels") or [],
                })

    return issues, sprint_name


def _get_prs_for_issue(config: dict, issue_id: str) -> list[dict]:
    """Query Jira dev-status API for Bitbucket PRs linked to a single issue.

    Returns a list of PR dicts with id, name, url, status, author, reviewers.
    """
    base = _jira_base(config)
    headers = _jira_headers(config)
    try:
        resp = requests.get(
            f"{base}/rest/dev-status/latest/issue/detail",
            headers=headers,
            params={
                "issueId": issue_id,
                "applicationType": "bitbucket",
                "dataType": "pullrequest",
            },
            timeout=15,
        )
        if not resp.ok:
            return []
        data = resp.json()
        prs: list[dict] = []
        for detail in data.get("detail", []):
            for pr in detail.get("pullRequests", []):
                prs.append(pr)
        return prs
    except Exception as e:
        print(f"[gather_pr_queue] warn: dev-status for issue {issue_id}: {e}", flush=True)
        return []


def _build_pr_entry_from_devstatus(pr: dict, issue: dict, config: dict) -> dict:
    """Convert a dev-status PR dict into the canonical pr_queue entry shape."""
    pr_id = str(pr.get("id", ""))
    issue_key = issue["key"]

    age_days: float = 0.0
    for ts_field in ("created", "lastUpdate"):
        ts = pr.get(ts_field, "")
        if ts:
            try:
                age_days = (
                    datetime.now(timezone.utc)
                    - datetime.fromisoformat(ts.replace("Z", "+00:00"))
                ).total_seconds() / 86400
                break
            except (ValueError, AttributeError):
                pass

    reviewers_raw = pr.get("reviewers", [])
    approved_by: list[str] = [r.get("name", "") for r in reviewers_raw if r.get("approved")]
    pending_reviewers: list[str] = [r.get("name", "") for r in reviewers_raw if not r.get("approved")]

    pr_url = pr.get("url", "")
    if re.search(r"\{[0-9a-f-]{36}\}", pr_url, re.IGNORECASE):
        bb_ws = config.get("BITBUCKET_WORKSPACE", "")
        bb_repo = config.get("BITBUCKET_REPO", "")
        if bb_ws and bb_repo:
            pr_url = f"https://bitbucket.org/{bb_ws}/{bb_repo}/pull-requests/{pr_id}"

    jira_base = _jira_base(config).rstrip("/")
    jira_url_link = f"{jira_base}/browse/{issue_key}" if jira_base and issue_key else ""

    return {
        "id": pr_id,
        "title": pr.get("name", ""),
        "author": (pr.get("author") or {}).get("name", "unknown"),
        "url": pr_url,
        "jira_url": jira_url_link,
        "age_days": round(age_days, 1),
        "jira_key": issue_key,
        "jira_summary": issue.get("summary", ""),
        "jira_status": issue.get("status", ""),
        "priority": issue.get("priority", ""),
        "labels": issue.get("labels") or [],
        "reviewers": pending_reviewers,
        "approved_by": approved_by,
        "changes_requested_by": [],
        "approval_count": len(approved_by),
        "ci_status": "unknown",  # BB CI status requires per-commit lookup; deferred
    }


def _gather_jira(config: dict, workspace_dir: Path | None = None) -> dict:
    """Gather PR queue from Jira dev-status API with BB REST fallback.

    Strategy:
    1. Fetch sprint issues, prioritise those in "In Review" (or similar) status.
    2. For each issue, query Jira dev-status API for linked Bitbucket PRs.
    3. If dev-status returns 0 PRs across all issues, fall back to bb_helpers
       (BB REST API) and match PRs to issues by Jira key in branch name or title.
    """
    jira_url = config.get("JIRA_BASE_URL", "")
    jira_project = config.get("JIRA_PROJECT", "")
    if not jira_url or not jira_project:
        print(
            "[gather_pr_queue] ERROR: JIRA_BASE_URL and JIRA_PROJECT required for jira tracker",
            file=sys.stderr,
        )
        sys.exit(1)

    print("[gather_pr_queue] fetching sprint issues ...", flush=True)
    sprint_issues, sprint_name = _get_sprint_issues_with_ids(config, workspace_dir)
    print(f"[gather_pr_queue] sprint: {sprint_name!r}, {len(sprint_issues)} issues", flush=True)

    # Separate "In Review" issues from everything else — they are the primary signal.
    in_review_issues = [
        i for i in sprint_issues
        if i.get("status", "").lower() in _IN_REVIEW_STATUSES
    ]
    other_issues = [i for i in sprint_issues if i not in in_review_issues]
    if in_review_issues:
        print(
            f"[gather_pr_queue] {len(in_review_issues)} 'In Review' issues, "
            f"{len(other_issues)} others",
            flush=True,
        )
    else:
        print(
            f"[gather_pr_queue] no 'In Review' issues found — querying all {len(sprint_issues)} sprint issues",
            flush=True,
        )

    # Order: In Review first so the output is sorted by priority.
    ordered_issues = in_review_issues + other_issues

    # --- Phase 1: try Jira dev-status API ---
    print("[gather_pr_queue] querying Jira dev-status API for linked PRs ...", flush=True)
    seen_pr_ids: set[str] = set()
    output_prs: list[dict] = []

    for issue in ordered_issues:
        raw_prs = _get_prs_for_issue(config, issue["id"])
        for pr in raw_prs:
            pr_id = str(pr.get("id", ""))
            if (pr.get("status") or "").upper() != "OPEN":
                continue
            if pr_id in seen_pr_ids:
                continue
            seen_pr_ids.add(pr_id)
            output_prs.append(_build_pr_entry_from_devstatus(pr, issue, config))

    print(f"[gather_pr_queue] {len(output_prs)} open PRs via dev-status API", flush=True)

    # The queue is the sprint's PRs: those dev-status links, plus any other open PR that names a sprint ticket (bot PRs have
    # no dev-status link) — and, only when the Slack text has --reviewing, the PRs where the requester is a reviewer. Bitbucket filters on the
    # server: a busy repo has far more open PRs than the 250 the plain listing returns.
    issue_by_key: dict[str, dict] = {i["key"]: i for i in sprint_issues}
    me = scope.slack_requester(config, "jira") if scope.has_flag(config.get("SLACK_MESSAGE"), "--reviewing") else None
    found = _prs_naming_tickets(config, list(issue_by_key))
    if me and me["account_id"]:
        found += bb_get_open_prs(config, query=review_query(me["account_id"], date.today()))
    added = 0
    for pr in found:
        pr_id = str(pr.get("id", ""))
        if pr_id in seen_pr_ids:
            continue
        seen_pr_ids.add(pr_id)
        output_prs.append(_entry_from_open_pr(pr, issue_by_key, config))
        added += 1
    print(f"[gather_pr_queue] +{added} open PRs (naming a sprint ticket{', or you review' if me else ''}); {len(output_prs)} total", flush=True)
    return {"sprint": sprint_name, "pr_count": len(output_prs), "prs": output_prs}


REVIEW_RECENT_DAYS = 14   # a bot adds the whole team as reviewers: only PRs with recent activity are a review queue


def review_query(account_id: str, today: date) -> str:
    """Bitbucket ``q`` for the open, non-draft PRs where ``account_id`` is a listed reviewer and that saw activity recently."""
    since = (today - timedelta(days=REVIEW_RECENT_DAYS)).isoformat()
    return f'reviewers.account_id="{account_id}" AND draft = false AND updated_on > {since}'


TICKETS_PER_QUERY = 15   # keeps the q parameter well inside URL limits


def _prs_naming_tickets(config: dict, keys: list[str]) -> list[dict]:
    """Open Bitbucket PRs whose title or branch names one of ``keys`` (the server does a substring match, so re-check whole tokens)."""
    found: list[dict] = []
    for i in range(0, len(keys), TICKETS_PER_QUERY):
        chunk = keys[i:i + TICKETS_PER_QUERY]
        query = " OR ".join(f'title ~ "{k}" OR source.branch.name ~ "{k}"' for k in chunk)
        found += [pr for pr in bb_get_open_prs(config, query=query) if _names_ticket(pr, keys)]
    return found


def _names_ticket(pr: dict, keys) -> bool:
    found = _JIRA_KEY_RE.findall(pr.get("branch", "")) + _JIRA_KEY_RE.findall(pr.get("title", ""))
    return any(k in keys for k in found)


def _entry_from_open_pr(pr: dict, issue_by_key: dict[str, dict], config: dict) -> dict:
    """A queue entry for a Bitbucket PR; the ticket is the first Jira key in its branch or title (sprint data when known)."""
    keys = _JIRA_KEY_RE.findall(pr.get("branch", "")) + _JIRA_KEY_RE.findall(pr.get("title", ""))
    key = next((k for k in keys if k in issue_by_key), keys[0] if keys else "")
    issue = issue_by_key.get(key, {})
    base = _jira_base(config).rstrip("/")
    return {
        "id": str(pr.get("id", "")),
        "title": pr.get("title", ""),
        "author": pr.get("author", "unknown"),
        "url": pr.get("url", ""),
        "jira_url": f"{base}/browse/{key}" if base and key else "",
        "age_days": round(pr.get("age_hours", 0) / 24, 1),
        "jira_key": key,
        "jira_summary": issue.get("summary", ""),
        "jira_status": issue.get("status", ""),
        "priority": issue.get("priority", ""),
        "labels": issue.get("labels") or [],
        "reviewers": pr.get("reviewers", []),
        "approved_by": [],
        "changes_requested_by": [],
        "approval_count": 0,
        "ci_status": "unknown",
    }


def _gather_github(config: dict) -> dict:
    """Gather PR queue from GitHub via gh CLI. Returns result dict.

    Uses gather_gh.get_open_prs which already filters by team members.
    """
    from scripts.standup.gather_gh import get_open_prs as gh_get_open_prs

    gh_org = config.get("GH_ORG", "")
    gh_repo = config.get("GH_REPO", "")
    if not gh_org or not gh_repo:
        print("[gather_pr_queue] ERROR: GH_ORG and GH_REPO required for github tracker", file=sys.stderr)
        sys.exit(1)

    print(f"[gather_pr_queue] fetching open GitHub PRs for {gh_org}/{gh_repo} ...", flush=True)
    raw_prs = gh_get_open_prs(config)
    print(f"[gather_pr_queue] {len(raw_prs)} team-relevant open PRs", flush=True)

    output_prs = []
    for pr in raw_prs:
        age_days = round(pr["age_hours"] / 24, 1)

        review_states = pr.get("review_states", [])
        approved_by: list[str] = []
        changes_requested_by: list[str] = []
        pending_reviewers: list[str] = pr.get("reviewers", [])

        # Use actual approver logins when available (from gather_gh); fall back to count string.
        approved_logins = pr.get("approved_logins") or []
        if approved_logins:
            approved_by = approved_logins
        elif "APPROVED" in review_states:
            approved_by = [f"{review_states.count('APPROVED')} approved"]
        if "CHANGES_REQUESTED" in review_states:
            changes_requested_by = ["changes requested"]

        branch = pr.get("branch", "")
        jira_keys = _JIRA_KEY_RE.findall(pr.get("title", "")) + _JIRA_KEY_RE.findall(branch)
        jira_key = jira_keys[0] if jira_keys else ""
        jira_base_url = (config.get("JIRA_BASE_URL") or "").rstrip("/")
        jira_url_link = f"{jira_base_url}/browse/{jira_key}" if jira_base_url and jira_key else ""

        output_prs.append({
            "id": pr["id"],
            "title": pr["title"],
            "author": pr["author"],
            "url": pr["url"],
            "jira_url": jira_url_link,
            "age_days": age_days,
            "jira_key": jira_key,
            "jira_summary": "",
            "jira_status": "",
            "priority": "",
            "labels": pr.get("labels") or [],
            "reviewers": pending_reviewers,
            "approved_by": approved_by,
            "changes_requested_by": changes_requested_by,
            "approval_count": pr.get("approval_count", len(approved_by) if approved_by else 0),
            "ci_status": pr.get("ci_status", "unknown"),
        })

    return {
        "sprint": f"{gh_org}/{gh_repo}",
        "pr_count": len(output_prs),
        "prs": output_prs,
    }


def _enrich_prs_with_metrics(prs: list[dict], config: dict, tracker: str) -> None:
    """Concurrently fetch diffstat and classify each PR in-place.

    BB/Jira: uses fetch_pr_files (BB diffstat REST API).
    GitHub: uses gh CLI to fetch per-PR file data.
    """
    import os
    import time
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from scripts.common.pr_classify import enrich_pr_with_metrics

    if not prs:
        return

    max_workers = worker_count()
    total = len(prs)
    print(f"[gather_pr_queue] enriching {total} PRs with metrics (workers={max_workers})...", flush=True)
    t0 = time.monotonic()

    files_by_id: dict[str, list[dict]] = {}

    if tracker == "jira":
        from scripts.mq._shared import fetch_pr_files

        def _fetch_bb(pr: dict) -> tuple[str, list[dict]]:
            pr_id = str(pr.get("id", ""))
            try:
                return pr_id, fetch_pr_files(config, pr_id)
            except Exception as exc:
                print(f"[gather_pr_queue] warn: diffstat failed PR#{pr_id}: {exc}", flush=True)
                return pr_id, []

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for pr_id, files in pool.map(_fetch_bb, prs):
                files_by_id[pr_id] = files
    else:
        from scripts.common.gh_api import fetch_pr_files as gh_fetch_pr_files

        gh_org = config.get("GH_ORG", "")
        gh_repo = config.get("GH_REPO", "")

        def _fetch_gh(pr: dict) -> tuple[str, list[dict]]:
            pr_id = str(pr.get("id", ""))
            try:
                return pr_id, gh_fetch_pr_files(gh_org, gh_repo, pr_id)
            except Exception as exc:
                print(f"[gather_pr_queue] warn: GH files failed PR#{pr_id}: {exc}", flush=True)
                return pr_id, []

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for pr_id, files in pool.map(_fetch_gh, prs):
                files_by_id[pr_id] = files

    elapsed = time.monotonic() - t0
    print(f"[gather_pr_queue] diffstat fetch complete: {total} PRs in {elapsed:.1f}s", flush=True)

    for pr in prs:
        files = files_by_id.get(str(pr.get("id", "")), [])
        enrich_pr_with_metrics(pr, files=files or None)
    team_resolver.attach(prs, config, changes_of=lambda pr: files_by_id.get(str(pr.get("id", "")), []))


def main() -> None:
    config = load_config(required=[])
    workspace_dir = get_workspace_dir(config)
    workspace_dir.mkdir(parents=True, exist_ok=True)

    default_tracker = config.get("DEFAULT_TRACKER", "").lower().strip()
    if default_tracker not in ("jira", "github"):
        if config.get("JIRA_BASE_URL") and config.get("JIRA_PROJECT"):
            default_tracker = "jira"
        elif config.get("GH_ORG") and config.get("GH_REPO"):
            default_tracker = "github"
        else:
            print(
                "[gather_pr_queue] ERROR: cannot determine tracker — set DEFAULT_TRACKER=jira or DEFAULT_TRACKER=github",
                file=sys.stderr,
            )
            sys.exit(1)

    print(f"[gather_pr_queue] tracker={default_tracker}", flush=True)

    if default_tracker == "jira":
        result = _gather_jira(config, workspace_dir)
    else:
        result = _gather_github(config)

    _enrich_prs_with_metrics(result.get("prs", []), config, default_tracker)
    enrich_with_signals(result.get("prs", []), tracker_name(default_tracker), config, columns=QUEUE_COLUMNS, workspace=workspace_dir)
    result = scope.apply_queue(config, default_tracker, result)

    out_path = workspace_dir / "pr_queue.json"
    out_path.write_text(json.dumps(result, indent=2))
    print(f"[gather_pr_queue] wrote {out_path} ({result['pr_count']} PRs)", flush=True)


if __name__ == "__main__":
    main()
