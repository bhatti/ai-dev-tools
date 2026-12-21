"""``--me``: narrow a report to the requesting person's own tickets and PRs.

Reports are team-wide by default. ``--me`` in the Slack text keeps only the issues assigned to the requester and the PRs they
wrote or were asked to review. The requester is the Slack user's Jira account (found by e-mail); a run with no Slack user
uses the credentials' own account, and on GitHub the token's account. When the person cannot be found the report stays
team-wide and says so (``scope_note``) rather than silently showing someone else's work.
"""

from __future__ import annotations

import json
import re

from scripts.common import jira_api
from scripts.common.shell import run_cmd


def has_flag(text: str | None, flag: str) -> bool:
    """True when ``flag`` (e.g. ``--me``) is a whole whitespace-delimited token of the Slack text."""
    return bool(text) and re.search(rf"(?<!\S){re.escape(flag)}(?!\S)", text) is not None


def wants_me(text: str | None) -> bool:
    """True when ``--me`` is a whole token of the Slack text."""
    return has_flag(text, "--me")


def _github_login() -> str:
    """Login of the account the GitHub token belongs to ('' when ``gh`` cannot say)."""
    try:
        return json.loads(run_cmd(["gh", "api", "user"], timeout=30).stdout).get("login", "")
    except Exception as e:
        print(f"[scope] GitHub account lookup failed: {e}", flush=True)
        return ""


def resolve_me(config: dict, tracker: str) -> dict | None:
    """``{account_id, display_name, login}`` of the requester, or None when they cannot be determined."""
    if tracker == "github":
        login = _github_login()
        return {"account_id": "", "display_name": "", "login": login} if login else None
    tag = (config.get("SLACK_USER_TAG") or "").strip()
    if tag and "@" not in tag:
        print(f"[scope] the Slack user '{tag}' is not an e-mail address, so their Jira account cannot be looked up", flush=True)
        return None
    user = jira_api.resolve_user(config, tag) if tag else jira_api.current_user(config)
    return {"account_id": user["account_id"], "display_name": user["display_name"], "login": ""} if user else None


def slack_requester(config: dict, tracker: str) -> dict | None:
    """The person who asked in Slack, or None for a run with no Slack user (cron, API): the credentials' own account is not 'the requester'."""
    return resolve_me(config, tracker) if (config.get("SLACK_USER_TAG") or "").strip() else None


def _names(me: dict) -> set[str]:
    return {n for n in (me["login"], me["display_name"]) if n}


def reviews(pr: dict, me: dict) -> bool:
    """True when ``me`` is listed as a reviewer of the PR."""
    return bool(_names(me) & set(pr.get("reviewers") or []))


def _mine_issue(issue: dict, me: dict) -> bool:
    if me["account_id"] and issue.get("assignee_account_id") == me["account_id"]:
        return True
    names = {n for n in (me["login"], me["display_name"]) if n}
    return issue.get("assignee") in names


def _mine_pr(pr: dict, me: dict) -> bool:
    return pr.get("author") in _names(me) or reviews(pr, me)


def _name(me: dict) -> str:
    return me["display_name"] or me["login"]


def narrow(signals: dict, me: dict) -> dict:
    """A copy of the standup signals with only ``me``'s issues (open and finished), PRs and work events."""
    out = dict(signals)
    for key in ("issues", "done_issues"):
        if key in signals:
            out[key] = [i for i in signals[key] if _mine_issue(i, me)]
    out["open_prs"] = [p for p in signals.get("open_prs", []) if _mine_pr(p, me)]
    if signals.get("insights"):
        out["insights"] = {**signals["insights"], "events": [e for e in signals["insights"].get("events", []) if e.get("who") in _names(me)]}
    out["team_members"] = [_name(me)]
    out["scope"] = {"me": _name(me)}
    return out


def narrow_queue(result: dict, me: dict) -> dict:
    """A copy of a PR-queue result (``{prs, pr_count, ...}``) with only the PRs ``me`` wrote or was asked to review."""
    prs = [p for p in result.get("prs", []) if _mine_pr(p, me)]
    return {**result, "prs": prs, "pr_count": len(prs), "scope": {"me": _name(me)}}


def _scoped(config: dict, tracker: str, data: dict, narrower) -> dict:
    """``data`` narrowed by ``narrower`` when the Slack text has ``--me``; unresolvable keeps it whole with a visible note."""
    if not wants_me(config.get("SLACK_MESSAGE")):
        return data
    me = resolve_me(config, tracker)
    if me is None:
        return {**data, "scope_note": "--me could not be resolved to your account, so this is the whole team."}
    return narrower(data, me)


def apply(config: dict, signals: dict) -> dict:
    """Standup signals narrowed to the requester when the Slack text has ``--me``."""
    return _scoped(config, signals.get("tracker", ""), signals, narrow)


def apply_queue(config: dict, tracker: str, result: dict) -> dict:
    """A PR-queue result narrowed to the requester when the Slack text has ``--me``."""
    return _scoped(config, tracker, result, narrow_queue)


def describe(signals: dict) -> str:
    """One line for the report header and the Slack message: who the report is limited to, or why ``--me`` was not honoured ('' for a team report)."""
    if signals.get("scope"):
        return f"Scope: {signals['scope']['me']} only (--me)"
    return signals.get("scope_note", "")
