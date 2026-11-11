# SPDX-License-Identifier: LGPL-2.1-or-later
"""Which team owns a PR: one answer shared by pr-audit, the merge queue, open-PRs and the PR queue.

``attach(prs, config, rules)`` adds to every PR dict:

  * ``team`` / ``team_source``  the owning team and where it came from, first match wins:
        ``jira``        the Jira "Eng Scrum Team" (``JIRA_TEAM_FIELD``) of the issue the PR links to
        ``author``      the PR author's team, from their recent Jira assignments
        ``codeowners``  the CODEOWNERS group owning most of the changed files
        ``label``       a ``team/x`` PR label
        ``area``        the top-level directory
  * ``code_owners``        the CODEOWNERS groups (at most ``MAX_TEAMS``) that own the changed files; always set
                           when CODEOWNERS matched, independent of ``team``
  * ``jira_issue``         ``{key, type, priority, components, summary, status}`` when the issue was found

Jira is asked once per 100 PRs (``key in (...)``) and once per distinct author, both cached; without Jira credentials
or when Jira fails, the CODEOWNERS / label / directory chain answers (and ``team_source`` says so).
"""

from __future__ import annotations

import re
import sys

from scripts.common import codeowners as co
from scripts.common import jira_api
from scripts.common.pr_classify import top_level_module

MAX_TEAMS = 3          # a PR touching many areas is owned by its biggest few; the rest would only add noise to every table
MAX_AUTHORS = 40       # distinct authors looked up per run (one user search + one issue search each)
_BATCH = 100
_TEAM_LABEL = re.compile(r"(?i)^(?:team|squad|owner)[:/ \-]+(.+)$")
_KEY = re.compile(r"^[A-Z][A-Z0-9_]+-\d+$")
_STANDARD_FIELDS = ["summary", "issuetype", "priority", "components", "status"]

_issue_cache: dict[str, dict | None] = {}
_author_cache: dict[str, str | None] = {}


def code_owner_teams(paths: list[tuple[str, int]], labels: list[str], rules: list[co.Rule]) -> tuple[list[str], list[str], str]:
    """``(teams, raw owners, source)`` for ``(path, size)`` pairs: the ``MAX_TEAMS`` CODEOWNERS groups owning the most files,
    else a ``team/x`` label, else the top-level directory of the biggest change."""
    weight: dict[str, int] = {}
    raw: dict[str, int] = {}
    for path, size in paths:
        for owner in co.owners_for(path, rules):
            weight[co.team_name(owner)] = weight.get(co.team_name(owner), 0) + 1
            raw[owner] = raw.get(owner, 0) + size
    if weight:
        return sorted(weight, key=lambda t: (-weight[t], t))[:MAX_TEAMS], sorted(raw), "codeowners"
    for label in labels:
        if m := _TEAM_LABEL.match(label.get("name", "") if isinstance(label, dict) else str(label)):
            return [m.group(1).strip()], [], "label"
    biggest = max(paths, key=lambda p: p[1], default=("", 0))[0]
    return ([f"area:{top_level_module(biggest)}"] if biggest else []), [], "area"


def _has_jira(config: dict) -> bool:
    return all(config.get(k) for k in ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN"))


def pr_issue_key(pr: dict) -> str:
    """The Jira key a PR belongs to: its linked Jira issue, else the first key in title, branch, then description."""
    linked = pr.get("linked_issue") or {}
    if linked.get("source") == "jira" and linked.get("key"):
        return str(linked["key"])
    for text in (pr.get("title"), pr.get("branch") or pr.get("headRefName"), pr.get("body")):
        keys = jira_api.extract_jira_keys(text or "")
        if keys:
            return keys[0]
    return ""


def issue_facts(config: dict, keys: list[str]) -> dict[str, dict]:
    """``{key: {team, type, priority, components, summary, status}}`` for the keys Jira knows (batched, cached, never raises)."""
    keys = [k for k in dict.fromkeys(keys) if _KEY.match(k)]
    if keys and _has_jira(config):
        todo = [k for k in keys if k not in _issue_cache]
        team_field = jira_api.resolve_field_id(config, config.get("JIRA_TEAM_FIELD", "Eng Scrum Team")) if todo else None
        if todo and not team_field:
            print(f"[team] Jira field '{config.get('JIRA_TEAM_FIELD', 'Eng Scrum Team')}' not found; teams fall back to code owners", file=sys.stderr, flush=True)
        for i in range(0, len(todo), _BATCH):
            batch = todo[i:i + _BATCH]
            try:
                issues = jira_api.search_issues_all(config, f"key in ({','.join(batch)})", _STANDARD_FIELDS + ([team_field] if team_field else []), limit=len(batch))
            except jira_api.JiraError as e:
                print(f"[team] Jira lookup of {len(batch)} issues failed ({e}); teams fall back to code owners", file=sys.stderr, flush=True)
                continue
            found = {}
            for issue in issues:
                f = issue.get("fields") or {}
                found[issue.get("key", "")] = {
                    "team": jira_api.field_text(f.get(team_field)) if team_field else "", "type": jira_api.field_text(f.get("issuetype")),
                    "priority": jira_api.field_text(f.get("priority")), "components": jira_api.field_text(f.get("components")),
                    "summary": str(f.get("summary") or ""), "status": jira_api.field_text(f.get("status"))}
            for k in batch:
                _issue_cache[k] = found.get(k)
    return {k: _issue_cache[k] for k in keys if _issue_cache.get(k)}


def author_team(config: dict, author: str) -> str | None:
    """The author's team from their recent Jira assignments (cached; None when unknown or Jira is unavailable)."""
    name = (author or "").strip()
    if not name or not _has_jira(config):
        return None
    if name not in _author_cache:
        _author_cache[name] = jira_api.resolve_user_team(config, name)
    return _author_cache[name]


def attach(prs: list[dict], config: dict, rules: list[co.Rule] | None = None, authors: bool = True, changes_of=None) -> None:
    """Add ``team``, ``team_source``, ``code_owners`` and ``jira_issue`` to every PR (see the module docstring).

    The changed files come from ``changes_of(pr)`` (``[{path, additions, deletions}]``) when the PR dict does not carry them."""
    rules = rules or []
    issues = issue_facts(config, [k for k in (pr_issue_key(p) for p in prs) if k])
    looked_up = 0
    for pr in prs:
        changes = (changes_of(pr) if changes_of else None) or pr.get("file_changes") or [{"path": p, "additions": 0, "deletions": 0} for p in pr.get("file_paths") or []]
        owners, _, owner_source = code_owner_teams([(c["path"], c.get("additions", 0) + c.get("deletions", 0)) for c in changes if c.get("path")],
                                                   pr.get("labels") or [], rules)
        pr["code_owners"] = owners if owner_source == "codeowners" else []
        issue = issues.get(pr_issue_key(pr))
        team, source = (issue or {}).get("team"), "jira"
        if issue:
            pr["jira_issue"] = {"key": pr_issue_key(pr), **issue}
        if not team and authors and _has_jira(config) and pr.get("author"):
            if pr["author"] in _author_cache or looked_up < MAX_AUTHORS:
                looked_up += pr["author"] not in _author_cache
                team, source = author_team(config, pr["author"]), "author"
        if not team:
            team, source = (owners[0] if owners else ""), owner_source
        pr["team"], pr["team_source"] = team, (source if team else "")
