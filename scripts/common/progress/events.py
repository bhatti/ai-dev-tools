"""Dated work events for the weekly insights grid and the activity feed.

An event is ``{kind, who, when, ref, url, title}`` with ``kind`` in merged / approved / reviewed / authored / bugs. PR events come
from the tracker's PR list plus, on Bitbucket, one activity call per PR (bounded and pooled); bugs filed come from Jira. A source
that cannot be read is left out of ``available`` so the grid shows "—" for it instead of 0.
"""

from __future__ import annotations

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

import requests

from scripts.common import jira_api
from scripts.common.progress import insights
from scripts.common.bitbucket_api import api_base, auth
from scripts.common.shell import run_cmd

PR_KINDS = ["merged", "approved", "reviewed", "authored"]
MAX_PRS = 60
MAX_BUGS = 500
PAGELEN = 50           # Bitbucket's maximum page size; a larger value is a 400
MAX_ACTIVITY_PAGES = 5


def _event(kind: str, who: str, when: str, ref: str, url: str, title: str) -> dict:
    return {"kind": kind, "who": who, "when": when, "ref": ref, "url": url, "title": title}


def _since(when: str, since: date) -> bool:
    try:
        return datetime.fromisoformat(when.replace("Z", "+00:00")).date() >= since
    except ValueError:
        return False


def _keep(evs: list[dict], since: date) -> list[dict]:
    return [e for e in evs if _since(e["when"], since)]


def bitbucket_pr_events(pr: dict, activity: list[dict], since: date) -> list[dict]:
    """Events of one Bitbucket PR: authored, merged (author), approved, and one "reviewed" per other person at their first comment or approval."""
    author = pr["author"]["display_name"]
    ref, url, title = f"#{pr['id']}", pr.get("links", {}).get("html", {}).get("href", ""), pr.get("title", "")
    out = [_event("authored", author, pr["created_on"], ref, url, title)]
    first_touch: dict[str, str] = {}
    for a in activity:
        if "update" in a and a["update"].get("state") == "MERGED":
            out.append(_event("merged", author, a["update"]["date"], ref, url, title))
        elif "approval" in a:
            who, when = a["approval"]["user"]["display_name"], a["approval"]["date"]
            out.append(_event("approved", who, when, ref, url, title))
            first_touch[who] = min(first_touch.get(who, when), when)
        elif "comment" in a and not a["comment"].get("deleted"):
            who, when = a["comment"]["user"]["display_name"], a["comment"]["created_on"]
            first_touch[who] = min(first_touch.get(who, when), when)
    out += [_event("reviewed", who, when, ref, url, title) for who, when in first_touch.items() if who != author]
    return _keep(out, since)


def github_pr_events(pr: dict, since: date) -> list[dict]:
    """Events of one ``gh pr list --json ...,reviews`` PR: authored, merged (author), approved, and one "reviewed" per other person."""
    author = (pr.get("author") or {}).get("login", "")
    ref, url, title = f"#{pr['number']}", pr.get("url", ""), pr.get("title", "")
    out = [_event("authored", author, pr["createdAt"], ref, url, title)]
    if pr.get("mergedAt"):
        out.append(_event("merged", author, pr["mergedAt"], ref, url, title))
    first_touch: dict[str, str] = {}
    for r in pr.get("reviews") or []:
        who, when = (r.get("author") or {}).get("login", ""), r.get("submittedAt", "")
        if who and when:
            if r.get("state") == "APPROVED":
                out.append(_event("approved", who, when, ref, url, title))
            first_touch[who] = min(first_touch.get(who, when), when)
    out += [_event("reviewed", who, when, ref, url, title) for who, when in first_touch.items() if who != author]
    return _keep(out, since)


def _pages(url: str, params: dict | None, config: dict, max_pages: int) -> tuple[list[dict], bool]:
    """Values of a paged Bitbucket list, following ``next`` for at most ``max_pages``; the flag says more pages were left."""
    values: list[dict] = []
    for _ in range(max_pages):
        resp = requests.get(url, auth=auth(config), params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        values += data.get("values", [])
        url, params = data.get("next"), None
        if not url:
            return values, False
    return values, True


def bitbucket_events(config: dict, since: date) -> tuple[list[dict], bool]:
    """(events, truncated): PRs updated since ``since`` (at most ``MAX_PRS``), each with its activity; raises when the PR list cannot be read."""
    repo = f"{api_base()}/repositories/{config['BITBUCKET_WORKSPACE']}/{config['BITBUCKET_REPO']}/pullrequests"
    params = {"state": ["OPEN", "MERGED"], "q": f"updated_on>={since.isoformat()}T00:00:00Z", "pagelen": PAGELEN, "sort": "-updated_on",
              "fields": "next,values.id,values.title,values.state,values.author.display_name,values.created_on,values.links.html.href"}
    prs, more = _pages(repo, params, config, max_pages=-(-MAX_PRS // PAGELEN))
    truncated = more or len(prs) > MAX_PRS
    prs = prs[:MAX_PRS]

    def activity(pr: dict) -> tuple[list[dict], bool]:
        return _pages(f"{repo}/{pr['id']}/activity", {"pagelen": PAGELEN}, config, MAX_ACTIVITY_PAGES)

    with ThreadPoolExecutor(max_workers=int(os.environ.get("DIFFSTAT_WORKERS", "8"))) as pool:
        activities = list(pool.map(activity, prs))
    truncated = truncated or any(cut for _, cut in activities)
    return [e for pr, (act, _) in zip(prs, activities) for e in bitbucket_pr_events(pr, act, since)], truncated


def github_events(config: dict, since: date) -> list[dict]:
    """PR events from ``gh pr list`` for PRs updated since ``since``; raises when ``gh`` fails."""
    cmd = ["gh", "pr", "list", "-R", f"{config['GH_ORG']}/{config['GH_REPO']}", "--state", "all", "--limit", str(MAX_PRS),
           "--search", f"updated:>={since.isoformat()}", "--json", "number,title,url,author,createdAt,mergedAt,reviews"]
    return [e for pr in json.loads(run_cmd(cmd, timeout=120).stdout or "[]") for e in github_pr_events(pr, since)]


def jira_bug_events(config: dict, since: date) -> tuple[list[dict], bool]:
    """(events, truncated): one "bugs" event per Bug filed since ``since`` (in ``JIRA_PROJECT`` when set); raises :class:`jira_api.JiraError` when Jira cannot be read."""
    project = f'project = "{config["JIRA_PROJECT"]}" AND ' if config.get("JIRA_PROJECT") else ""
    jql = f"{project}issuetype = Bug AND created >= {since.isoformat()} ORDER BY created DESC"
    base = config["JIRA_BASE_URL"].rstrip("/")
    issues = jira_api.search_issues_all(config, jql, ["summary", "created", "reporter"], limit=MAX_BUGS)
    return [_event("bugs", (i["fields"].get("reporter") or {}).get("displayName", ""), i["fields"]["created"], i["key"], f"{base}/browse/{i['key']}",
                   i["fields"].get("summary", "")) for i in issues], len(issues) >= MAX_BUGS


def collect(config: dict, tracker: str, since: date) -> dict:
    """``{events, available, truncated}``; a source that fails is skipped (and logged), so its metrics are unknown rather than 0."""
    out: dict = {"events": [], "available": [], "truncated": False}

    def attempt(name: str, kinds: list[str], fn) -> None:
        try:
            result = fn()
        except Exception as e:
            print(f"[progress] {name} events unavailable: {e}", file=sys.stderr, flush=True)
            return
        evs, truncated = result if isinstance(result, tuple) else (result, False)
        out["events"] += evs
        out["available"] += kinds
        out["truncated"] = out["truncated"] or truncated

    if tracker == "github":
        attempt("GitHub PR", PR_KINDS, lambda: github_events(config, since))
    else:
        attempt("Bitbucket PR", PR_KINDS, lambda: bitbucket_events(config, since))
        attempt("Jira bug", ["bugs"], lambda: jira_bug_events(config, since))
    return out


def enabled() -> bool:
    """False when ``INSIGHTS=off`` (opt-out: the fetch costs one activity call per recent PR)."""
    return os.environ.get("INSIGHTS", "on").lower() not in ("off", "0", "false")


def gather(config: dict, tracker: str, today: date) -> dict:
    """The events of last week and this week, or ``{}`` when insights are switched off."""
    return collect(config, tracker, insights.window_start(today)) if enabled() else {}
