"""Jira REST API client using basic auth (email + API token).

All operations use the Atlassian Cloud REST API v3.
Auth: base64(email:api_token) in Authorization header.

Required env (passed via config dict):
    JIRA_BASE_URL  — e.g. https://myorg.atlassian.net
    JIRA_EMAIL     — Atlassian account email
    JIRA_API_TOKEN — Jira API token
"""

import json
import re
import sys
from base64 import b64encode

import requests

from scripts.common import adf
from scripts.common.http_retry import Retryable, call_with_retry
from scripts.common.redact import redact

_JIRA_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9_]+-\d+)\b")
_JIRA_URL_RE = re.compile(r"https?://[^/]+/browse/([A-Z][A-Z0-9_]+-\d+)")


def extract_jira_keys(text: str) -> list[str]:
    """Extract all Jira issue keys from free-form text (prose, comma lists, browse URLs).

    Uses finditer so keys embedded anywhere in the text are found, e.g.
    "give tldr for PROJ-123" → ["PROJ-123"].
    """
    found: list[str] = []
    seen: set[str] = set()
    for m in _JIRA_URL_RE.finditer(text):
        k = m.group(1)
        if k not in seen:
            found.append(k)
            seen.add(k)
    for m in _JIRA_KEY_RE.finditer(text):
        k = m.group(1)
        if k not in seen:
            found.append(k)
            seen.add(k)
    return found


def resolve_jira_issues(
    config: dict,
    query: str | None = None,
    issues_arg: str | None = None,
    issue_type: str | None = None,
    max_results: int = 20,
    build_jql_fn=None,
) -> list[dict]:
    """Resolve Jira issues from a query or explicit key list.

    Resolution order:
    1. If ``issues_arg`` is given, extract issue keys and fetch each directly.
    2. If ``query`` contains embedded issue keys, fetch them directly.
    3. Otherwise call ``build_jql_fn(config, query, issue_type)`` and search.

    ``build_jql_fn`` is injected to avoid a circular import with query_issues.py.
    """
    if issues_arg:
        keys = extract_jira_keys(issues_arg)
        if keys:
            return [i for i in (get_issue(config, k) for k in keys) if i]

    if query:
        inline_keys = extract_jira_keys(query)
        if inline_keys:
            print(f"[jira] found issue key(s) in text: {inline_keys}", flush=True)
            return [i for i in (get_issue(config, k) for k in inline_keys) if i]

    if build_jql_fn and (query or issue_type):
        jql = build_jql_fn(config, query or "", issue_type)
        print(f"[jira] JQL: {jql}", flush=True)
        return search_issues(config, jql, max_results=max_results)

    return []


def format_issue_links(issue_links: list) -> list[str]:
    """Return direction-labelled linked issue strings for a Jira issue's issuelinks field.

    Uses Jira's own inward/outward descriptions from the link type (e.g. "is blocked by",
    "blocks", "relates to") rather than generic direction tags so callers get accurate
    relationship semantics. Falls back to the type name if descriptions are absent.

    Format: "KEY (is blocked by): Summary [Status]"  — inward: that ticket is a dependency
            "KEY (blocks): Summary [Status]"          — outward: this ticket is a dependency of that

    Used by both query (compact Slack display) and analyze (Claude prompt context).
    """
    summaries = []
    for link in issue_links:
        link_type = link.get("type") or {}
        type_name = link_type.get("name", "related")
        inward_desc = link_type.get("inward") or type_name
        outward_desc = link_type.get("outward") or type_name
        for direction, rel_desc in (("inwardIssue", inward_desc), ("outwardIssue", outward_desc)):
            linked = link.get(direction)
            if linked:
                lkey = linked.get("key", "?")
                lfields = linked.get("fields") or {}
                lsummary = lfields.get("summary", "")
                lstatus = (lfields.get("status") or {}).get("name", "")
                status_tag = f" [{lstatus}]" if lstatus else ""
                summaries.append(f"{lkey} ({rel_desc}): {lsummary}{status_tag}")
    return summaries


def extract_adf_text(node: "dict | str | None", depth: int = 0) -> str:
    """Recursively extract plain text from Atlassian Document Format (ADF).

    Consolidates _extract_plain_text (query_issues) and _extract_text_from_doc
    (analyze_issues) into a single canonical implementation.
    """
    if node is None or depth > 10:
        return ""
    if isinstance(node, str):
        return node.strip()
    if not isinstance(node, dict):
        return ""
    if node.get("type") == "text":
        return node.get("text", "")
    parts = [extract_adf_text(child, depth + 1) for child in node.get("content", [])]
    return " ".join(p for p in parts if p)


def _auth_headers(config: dict) -> dict[str, str]:
    email = config["JIRA_EMAIL"]
    token = config["JIRA_API_TOKEN"]
    creds = b64encode(f"{email}:{token}".encode()).decode()
    return {
        "Authorization": f"Basic {creds}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _base(config: dict) -> str:
    return config["JIRA_BASE_URL"].rstrip("/")


_field_id_cache: dict[str, str] = {}
_user_team_cache: dict[str, str] = {}


def resolve_field_id(config: dict, field_name: str) -> str | None:
    """Resolve a Jira field name to its customfield ID. Strips whitespace. Cached."""
    norm = field_name.lower().replace(" ", "")
    if norm in _field_id_cache:
        return _field_id_cache[norm]
    try:
        resp = requests.get(
            f"{_base(config)}/rest/api/3/field",
            headers=_auth_headers(config),
            timeout=15,
        )
        if resp.ok:
            for f in resp.json():
                if f.get("name", "").lower().replace(" ", "") == norm:
                    _field_id_cache[norm] = f["id"]
                    return f["id"]
    except Exception:
        pass
    return None


def field_text(value) -> str:
    """Display text of a Jira field value: a select/object (``value``/``name``), a list of them (joined), or a plain value."""
    if isinstance(value, dict):
        return str(value.get("value") or value.get("name") or "")
    if isinstance(value, list):
        return ", ".join(t for t in (field_text(v) for v in value) if t)
    return str(value) if value else ""


def _team_of_recent_assignee(config: dict, assignee: str, cache_key: str) -> str | None:
    """Team (custom field) of the most recent issue assigned in the last 30 days to ``assignee`` (a JQL user expression)."""
    if cache_key and cache_key in _user_team_cache:
        return _user_team_cache[cache_key]

    team_field_name = config.get("JIRA_TEAM_FIELD", "Eng Scrum Team")
    field_id = resolve_field_id(config, team_field_name)
    if not field_id:
        print(f"[jira-api] team field '{team_field_name}' not found — cannot auto-detect team", file=sys.stderr)
        return None

    try:
        resp = requests.post(
            f"{_base(config)}/rest/api/3/search/jql",
            headers=_auth_headers(config),
            json={
                "jql": f"assignee = {assignee} AND updated >= -30d ORDER BY updated DESC",
                "maxResults": 20,
                "fields": [field_id],
            },
            timeout=15,
        )
        if not resp.ok:
            return None
        for issue in resp.json().get("issues", []):
            team_val = issue.get("fields", {}).get(field_id)
            if team_val:
                team_str = field_text(team_val)
                if team_str:
                    print(f"[jira-api] auto-detected team: '{team_str}'", flush=True)
                    if cache_key:
                        _user_team_cache[cache_key] = team_str
                    return team_str
    except Exception as e:
        print(f"[jira-api] team auto-detect error: {e}", file=sys.stderr)
    return None


def resolve_current_user_team(config: dict) -> str | None:
    """Team of the account the Jira credentials belong to (from their recent assignments); cached per JIRA_EMAIL."""
    return _team_of_recent_assignee(config, "currentUser()", (config.get("JIRA_EMAIL") or "").lower())


def resolve_user(config: dict, user_email: str) -> dict | None:
    """The Jira person with this e-mail address (e.g. the Slack user who ran a command): ``{account_id, display_name}``, or None.

    The account is found with the user search; an address Jira hides is accepted only when the search returns exactly one
    candidate, never a guess among several.
    """
    email = (user_email or "").strip().lower()
    if not email:
        return None
    try:
        resp = requests.get(f"{_base(config)}/rest/api/3/user/search", headers=_auth_headers(config), params={"query": email}, timeout=15)
        users = resp.json() if resp.ok else []
    except Exception as e:
        print(f"[jira-api] user lookup error: {e}", file=sys.stderr)
        return None
    exact = [u for u in users if (u.get("emailAddress") or "").lower() == email]
    chosen = exact[0] if exact else (users[0] if len(users) == 1 else None)
    if not chosen or not chosen.get("accountId"):
        return None
    return {"account_id": str(chosen["accountId"]), "display_name": chosen.get("displayName", "")}


def current_user(config: dict) -> dict | None:
    """The account the Jira credentials belong to: ``{account_id, display_name}``, or None when Jira does not answer."""
    try:
        resp = requests.get(f"{_base(config)}/rest/api/3/myself", headers=_auth_headers(config), timeout=15)
        me = resp.json() if resp.ok else {}
    except Exception as e:
        print(f"[jira-api] current user lookup error: {e}", file=sys.stderr)
        return None
    return {"account_id": str(me["accountId"]), "display_name": me.get("displayName", "")} if me.get("accountId") else None


def resolve_user_team(config: dict, user_email: str) -> str | None:
    """Default team of the person with this e-mail address (e.g. the Slack user who ran a command), or None."""
    user = resolve_user(config, user_email)
    if not user:
        return None
    account = user["account_id"].replace("\\", "\\\\").replace('"', '\\"')
    return _team_of_recent_assignee(config, f'"{account}"', f"acct:{account}")


def fetch_board_issue_keys(
    config: dict, board_id: "str | int", max_results: int = 500, days_back: int = 90
) -> set[str]:
    """Return Jira issue keys for recent board sprints (including Done issues).

    Fetches active + recently closed sprints and collects all issue keys from
    each sprint.  Sprint-scoped fetch includes Done issues (unlike the board/issue
    endpoint which excludes Done by default).  This matches how standup's
    'open prs' flow finds sprint-linked PRs.

    Falls back to the board/issue endpoint for Kanban boards (no sprints).
    """
    from datetime import datetime, timezone, timedelta

    base = _base(config)
    headers = _auth_headers(config)
    keys: set[str] = set()
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_back)

    # --- Step 1: get the most recent closed + active sprints for this board ---
    # Jira returns sprints oldest-first, so we must jump to the last page to
    # get recent ones.  First call gets total count, second call fetches the last 50.
    try:
        count_resp = requests.get(
            f"{base}/rest/agile/1.0/board/{board_id}/sprint",
            headers=headers,
            params={"state": "active,closed", "maxResults": 1},
            timeout=30,
        )
        if not count_resp.ok:
            print(f"[jira-api] board/{board_id}/sprint error {count_resp.status_code}", file=sys.stderr)
            return _fetch_board_issues_direct(config, board_id, max_results)
        total_sprints = count_resp.json().get("total", 0)
        start_at = max(0, total_sprints - 50)  # last 50 sprints (most recent)

        sresp = requests.get(
            f"{base}/rest/agile/1.0/board/{board_id}/sprint",
            headers=headers,
            params={"state": "active,closed", "maxResults": 50, "startAt": start_at},
            timeout=30,
        )
    except Exception as e:
        print(f"[jira-api] board/{board_id}/sprint fetch error: {e}", file=sys.stderr)
        return _fetch_board_issues_direct(config, board_id, max_results)

    if not sresp.ok:
        print(f"[jira-api] board/{board_id}/sprint error {sresp.status_code}", file=sys.stderr)
        return _fetch_board_issues_direct(config, board_id, max_results)

    sprints = sresp.json().get("values", [])
    if not sprints:
        # Kanban or API unavailable — fall back to direct board/issue endpoint
        return _fetch_board_issues_direct(config, board_id, max_results)

    # Filter to sprints that are active or ended within days_back
    recent: list[dict] = []
    for sp in sprints:
        if sp.get("state") == "active":
            recent.append(sp)
            continue
        end_str = sp.get("completeDate") or sp.get("endDate", "")
        try:
            end_dt = datetime.fromisoformat(end_str.replace("Z", "+00:00"))
            if end_dt >= cutoff:
                recent.append(sp)
        except (ValueError, TypeError):
            recent.append(sp)  # include on parse failure

    if not recent:
        recent = sprints  # all sprints fetched are old, use them anyway

    # --- Step 2: fetch issues for each recent sprint ---
    for sp in recent:
        sprint_id = sp.get("id")
        if not sprint_id:
            continue
        start = 0
        while len(keys) < max_results:
            try:
                iresp = requests.get(
                    f"{base}/rest/agile/1.0/sprint/{sprint_id}/issue",
                    headers=headers,
                    params={"startAt": start, "maxResults": 100, "fields": "summary"},
                    timeout=30,
                )
            except Exception as e:
                print(f"[jira-api] sprint/{sprint_id}/issue error: {e}", file=sys.stderr)
                break
            if not iresp.ok:
                break
            data = iresp.json()
            for issue in data.get("issues", []):
                keys.add(issue["key"])
            fetched = len(data.get("issues", []))
            start += fetched
            if fetched == 0 or start >= data.get("total", 0):
                break

    if not keys:
        # Sprint API returned nothing — fall back to board/issue endpoint
        keys = _fetch_board_issues_direct(config, board_id, max_results)

    return keys


def _fetch_board_issues_direct(
    config: dict, board_id: "str | int", max_results: int
) -> set[str]:
    """Fallback: board/issue endpoint (excludes Done by default, used for Kanban)."""
    keys: set[str] = set()
    start = 0
    while start < max_results:
        resp = requests.get(
            f"{_base(config)}/rest/agile/1.0/board/{board_id}/issue",
            headers=_auth_headers(config),
            params={"startAt": start, "maxResults": 50, "fields": "summary"},
            timeout=30,
        )
        if not resp.ok:
            print(f"[jira-api] board/{board_id}/issue error {resp.status_code}", file=sys.stderr)
            break
        data = resp.json()
        for issue in data.get("issues", []):
            keys.add(issue["key"])
        fetched = len(data.get("issues", []))
        start += fetched
        if fetched == 0 or start >= data.get("total", 0):
            break
    return keys


def search_issues(
    config: dict,
    jql: str,
    max_results: int = 20,
    fields: "list[str] | None" = None,
) -> list[dict]:
    """Search Jira issues by JQL. Returns list of issue dicts."""
    default_fields = ["summary", "description", "labels", "status", "assignee", "priority", "issuetype", "created"]
    resp = requests.post(
        f"{_base(config)}/rest/api/3/search/jql",
        headers=_auth_headers(config),
        json={"jql": jql, "maxResults": max_results, "fields": fields or default_fields},
        timeout=30,
    )
    if not resp.ok:
        print(f"Jira search error {resp.status_code}: {resp.text}", file=sys.stderr)
        return []
    return resp.json().get("issues", [])


def get_issue(config: dict, issue_key: str) -> dict | None:
    """Fetch a single Jira issue by key."""
    url = f"{_base(config)}/rest/api/3/issue/{issue_key}"
    resp = requests.get(url, headers=_auth_headers(config), timeout=30)
    if not resp.ok:
        return None
    return resp.json()


def get_issue_labels(config: dict, issue_key: str) -> list[str]:
    """Return current labels on a Jira issue."""
    issue = get_issue(config, issue_key)
    if not issue:
        return []
    return issue.get("fields", {}).get("labels", [])


def set_issue_labels(config: dict, issue_key: str, labels: list[str]) -> bool:
    """Overwrite all labels on a Jira issue."""
    url = f"{_base(config)}/rest/api/3/issue/{issue_key}"
    resp = requests.put(
        url,
        headers=_auth_headers(config),
        json={"fields": {"labels": labels}},
        timeout=30,
    )
    if not resp.ok:
        print(f"Jira set_labels error {resp.status_code}: {resp.text}", file=sys.stderr)
        return False
    return True


def add_label(config: dict, issue_key: str, label: str) -> bool:
    """Add a label to a Jira issue (non-destructive)."""
    current = get_issue_labels(config, issue_key)
    if label in current:
        return True
    return set_issue_labels(config, issue_key, current + [label])


def remove_label(config: dict, issue_key: str, label: str) -> bool:
    """Remove a label from a Jira issue."""
    current = get_issue_labels(config, issue_key)
    if label not in current:
        return True
    return set_issue_labels(config, issue_key, [l for l in current if l != label])


def transition_label(config: dict, issue_key: str, from_label: str, to_label: str) -> None:
    """Remove one label and add another atomically (best-effort)."""
    current = get_issue_labels(config, issue_key)
    updated = [l for l in current if l != from_label]
    if to_label not in updated:
        updated.append(to_label)
    set_issue_labels(config, issue_key, updated)


def add_comment(config: dict, issue_key: str, body: str) -> bool:
    """Add a comment to a Jira issue."""
    url = f"{_base(config)}/rest/api/3/issue/{issue_key}/comment"
    resp = requests.post(
        url,
        headers=_auth_headers(config),
        json={"body": {"type": "doc", "version": 1, "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": body}]}
        ]}},
        timeout=30,
    )
    if not resp.ok:
        print(f"Jira add_comment error {resp.status_code}: {resp.text}", file=sys.stderr)
        return False
    return True


class JiraError(RuntimeError):
    """A Jira call failed; ``status`` is the HTTP status (None for connection problems). Unlike the helpers above,
    which return ``[]``/``None``/``False`` on failure, callers that must not mistake an error for "no data" use these."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _retry_after(resp) -> float | None:
    try:
        return max(0.0, float(resp.headers.get("Retry-After", "")))
    except (TypeError, ValueError):
        return None


def _call(config: dict, method: str, path: str, *, only_when_rejected: bool = False, **kwargs) -> "requests.Response":
    """One request with retry on 429/5xx (honouring Retry-After); any other failure raises :class:`JiraError`.

    ``only_when_rejected`` is for requests that must not run twice (posting a comment): a timeout or 5xx may have been applied by the
    server, so only a 429, which means the request was refused, is retried."""
    def attempt():
        try:
            resp = requests.request(method, f"{_base(config)}{path}", headers=_auth_headers(config), timeout=30, **kwargs)
        except requests.RequestException as e:
            if only_when_rejected:
                raise JiraError(f"Jira request to {path} failed ({type(e).__name__}); it may or may not have been applied")
            raise Retryable(f"Jira request to {path} failed: {type(e).__name__}")
        if resp.status_code == 429 or (resp.status_code >= 500 and not only_when_rejected):
            raise Retryable(f"Jira HTTP {resp.status_code} on {path}", _retry_after(resp))
        if not resp.ok:
            raise JiraError(f"Jira HTTP {resp.status_code} on {path}: {redact(resp.text[:200])}", resp.status_code)
        return resp
    try:
        return call_with_retry(attempt)
    except Retryable as e:
        raise JiraError(str(e)) from e


def _json(resp, path: str):
    try:
        return resp.json()
    except ValueError as e:
        raise JiraError(f"Jira answered {path} with a response that is not JSON (a proxy or login page?)", resp.status_code) from e


def search_issues_all(config: dict, jql: str, fields: list[str], limit: int = 500) -> list[dict]:
    """Every issue matching ``jql`` (up to ``limit``), following ``nextPageToken``; raises :class:`JiraError` on failure."""
    issues: list[dict] = []
    token = None
    while len(issues) < limit:
        body = {"jql": jql, "maxResults": min(100, limit - len(issues)), "fields": fields}
        if token:
            body["nextPageToken"] = token
        data = _json(_call(config, "POST", "/rest/api/3/search/jql", json=body), "/search/jql")
        page = data.get("issues", [])
        issues += page
        token = data.get("nextPageToken")
        if not token or not page:  # an empty page must end the loop even if a token is still offered
            break
    return issues[:limit]


def fetch_issue(config: dict, issue_key: str, fields: "list[str] | None" = None) -> dict:
    """One issue (optionally only ``fields``); raises :class:`JiraError` (status 404 when it does not exist or is not visible)."""
    params = {"fields": ",".join(fields)} if fields else None
    return _json(_call(config, "GET", f"/rest/api/3/issue/{issue_key}", params=params), f"/issue/{issue_key}")


def list_fields(config: dict) -> list[dict]:
    """All field definitions (``id``, ``name``); raises :class:`JiraError`."""
    return _json(_call(config, "GET", "/rest/api/3/field"), "/field")


def set_description(config: dict, issue_key: str, document: dict) -> None:
    """Replace a description with a full ADF ``document`` (callers pass the old document with a section added)."""
    _call(config, "PUT", f"/rest/api/3/issue/{issue_key}", json={"fields": {"description": document}})


def list_comments(config: dict, issue_key: str) -> list[dict]:
    """Every comment of an issue, oldest first (the issue payload only embeds a first page); raises :class:`JiraError`."""
    comments: list[dict] = []
    start = 0
    while True:
        data = _json(_call(config, "GET", f"/rest/api/3/issue/{issue_key}/comment", params={"startAt": start, "maxResults": 100}), f"/issue/{issue_key}/comment")
        page = data.get("comments", [])
        comments += page
        start += len(page)
        if not page or start >= data.get("total", 0):
            return comments


def add_comment_markdown(config: dict, issue_key: str, markdown: str) -> None:
    """Post a comment whose formatting survives (headings, lists, marks); retried like every call here, errors redacted."""
    body = {"type": "doc", "version": 1, "content": adf.from_markdown(markdown)}
    _call(config, "POST", f"/rest/api/3/issue/{issue_key}/comment", only_when_rejected=True, json={"body": body})


def whoami(config: dict) -> str:
    """Display name of the authenticated user (a cheap credential check); raises :class:`JiraError`."""
    return _json(_call(config, "GET", "/rest/api/3/myself"), "/myself").get("displayName", "")


def list_board_sprints(config: dict, board_id: int, state: str) -> list[dict]:
    """Sprints of a board in ``state`` (active / future / closed), via the agile API; raises :class:`JiraError`."""
    sprints: list[dict] = []
    start = 0
    while True:
        data = _json(_call(config, "GET", f"/rest/agile/1.0/board/{board_id}/sprint", params={"state": state, "startAt": start, "maxResults": 50}), f"/board/{board_id}/sprint")
        page = data.get("values", [])
        sprints += page
        start += len(page)
        if not page or data.get("isLast", True):
            return sprints
