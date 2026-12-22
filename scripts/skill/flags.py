"""Parse skill invocation flags from RAW_ARGS and resolve repo/branch/tracker.

The RAW_ARGS string comes from the Slack router and has the format:
    <skill-name> [positional-args...] [--flags...] [-- additional instructions]

Two parsing modes:

Positional shorthand (no unrecognized --flags present):
  - First non-numeric token → repo (if --repo not set)
  - First numeric token → identifier (PR number, issue ID)
  - Remaining tokens → prepended to instructions
  Examples:
    review-pr myapp 4444                          → repo=myapp, id=4444
    review-pr myapp 4444 --branch release         → repo=myapp, id=4444, branch=release
    analyze myapp --branch dev -- focus on tests  → repo=myapp, instructions="focus on tests"

Passthrough mode (any unrecognized --flag detected):
  All tokens not consumed by a known framework flag (--repo/--branch/--tracker/
  --service/--model/--dind) are passed verbatim as instructions. This lets skills
  receive their own CLI-style flags naturally.
  Examples:
    run-tests unit --workers 4 --dry-run --branch feat
      → instructions="unit --workers 4 --dry-run", branch=feat
    my-skill --dry-run --count 5
      → instructions="--dry-run --count 5"

Boolean framework flags (consumed silently, never forwarded as instructions):
  --dind    Enable Docker-in-Docker; skill can run docker commands via tcp://localhost:2375.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass


@dataclass
class SkillFlags:
    skill: str = ""
    repo: str = ""
    branch: str = ""
    tracker: str = ""
    service: str = ""
    service_port: str = ""
    service_cmd: str = ""
    service_args: str = ""
    model: str = ""
    turns: str = ""
    dind: bool = False
    identifier: str = ""
    instructions: str = ""


_FLAG_PATTERN = re.compile(
    r"""--(?P<key>repo|branch|tracker|service(?:-port|-cmd|-args)?|model|turns)\s+(?P<val>"[^"]*"|\S+)"""
)

# No regex for --dind — use exact token match to avoid false-positives like --dind-extra.

_NUMERIC = re.compile(r"^\d+$")
_ISSUE_KEY = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")  # a Jira key is an identifier, never a repository name

# Slack wraps links as <url|label>; downstream code (clone, tracker detection, the skill prompt) wants the bare url.
_SLACK_LINK = re.compile(r"<(https?://[^|>\s]+)(?:\|[^>]*)?>")
# A PR/issue url names its repository, so no separate --repo is needed.
_GH_ITEM_URL = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/(?:pull|issues)/\d+")
_BB_PR_URL = re.compile(r"^https://bitbucket\.org/([\w.-]+/[\w.-]+?)/pull-requests?/\d+")


def infer_repo_url(text: str) -> str:
    """Clone URL of the repository named by ``text`` when it *is* a GitHub PR/issue or Bitbucket PR url ('' otherwise)."""
    m = _GH_ITEM_URL.match(text or "")
    if m:
        return f"https://github.com/{m.group(1)}.git"
    m = _BB_PR_URL.match(text or "")
    return f"https://bitbucket.org/{m.group(1)}.git" if m else ""


def _apply_url_inference(flags: "SkillFlags", raw: str) -> "SkillFlags":
    """Derive the repo from a PR/issue url that is the first argument after the skill name (``skill <url> ...``).

    Only that position counts: a link inside free-text instructions is a reference, not a request to clone another
    repository with the user's token. An explicit --repo wins; a url given as --repo is moved to the instructions.
    """
    tokens = raw.split(" -- ", 1)[0].split()
    first_arg = tokens[1] if len(tokens) > 1 and not tokens[0].startswith("--") else ""
    if flags.repo and infer_repo_url(flags.repo):
        flags.instructions = f"{flags.repo} {flags.instructions}".strip()
        flags.repo = infer_repo_url(flags.repo)
    elif not flags.repo:
        flags.repo = infer_repo_url(first_arg)
    return flags


# Matches any --flag that is NOT one of the known framework flags.
# Presence of an unknown flag triggers passthrough mode (no positional parsing).
_UNKNOWN_FLAG_RE = re.compile(
    r"--(?!(?:repo|branch|tracker|service(?:-port|-cmd|-args)?|model|turns|dind)(?:\s|$))\w"
)


def parse_skill_flags(raw: str) -> SkillFlags:
    """Parse a RAW_ARGS string into a SkillFlags dataclass (see ``_parse`` for the two modes)."""
    cleaned = _SLACK_LINK.sub(r"\1", raw or "").strip()
    return _apply_url_inference(_parse(cleaned), cleaned)


def _parse(raw: str) -> SkillFlags:
    """Parse a RAW_ARGS string into a SkillFlags dataclass.

    Two modes depending on whether unknown --flags are present:

    Passthrough mode (any unrecognized --flag found):
      All tokens that are not a known framework flag (--repo/--branch/--tracker/
      --service/--model) are passed verbatim as instructions. This lets skills
      receive their own CLI-style flags naturally, e.g.:
        run-tests unit --workers 4 --dry-run --branch feat

    Positional shorthand (no unrecognized --flags):
      - First non-numeric word → repo (unless --repo is also present)
      - First numeric word → identifier (PR/issue number)
      - Remaining words → prepended to instructions
      e.g.:  review-pr myapp 4444 --branch release
    """
    raw = (raw or "").strip()
    if not raw:
        return SkillFlags()

    # Split on " -- " to separate flags from additional instructions.
    parts = raw.split(" -- ", 1)
    flag_part = parts[0].strip()
    instructions = parts[1].strip() if len(parts) > 1 else ""

    # Extract skill name as the first token (before any --flag).
    tokens = flag_part.split()
    skill = ""
    rest_start = 0
    if tokens and not tokens[0].startswith("--"):
        skill = tokens[0]
        rest_start = 1

    # Rejoin remaining tokens for regex-based flag extraction.
    rest = " ".join(tokens[rest_start:])

    flags = SkillFlags(skill=skill, instructions=instructions)

    # Extract --dind boolean flag using exact token match (avoids false-positives like --dind-extra).
    rest_tokens = rest.split()
    if "--dind" in rest_tokens:
        flags.dind = True
        rest_tokens = [t for t in rest_tokens if t != "--dind"]
        rest = " ".join(rest_tokens)

    # Extract explicit known --key value flags.
    flag_spans: list[tuple[int, int]] = []
    for m in _FLAG_PATTERN.finditer(rest):
        key = m.group("key")
        val = m.group("val").strip('"')  # strip surrounding quotes if present
        flag_spans.append((m.start(), m.end()))
        if key == "repo":
            flags.repo = val
        elif key == "branch":
            flags.branch = val
        elif key == "tracker":
            flags.tracker = val.lower()
        elif key == "service":
            flags.service = val
        elif key == "service-port":
            flags.service_port = val
        elif key == "service-cmd":
            flags.service_cmd = val
        elif key == "service-args":
            flags.service_args = val
        elif key == "model":
            flags.model = val
        elif key == "turns":
            flags.turns = val

    # Build the remaining string after removing known-flag spans.
    remaining = ""
    if rest:
        consumed = set()
        for start, end in flag_spans:
            for i in range(start, end):
                consumed.add(i)
        remaining = "".join(c if i not in consumed else " " for i, c in enumerate(rest)).strip()

    # Passthrough mode: unknown --flags present → treat remainder as instructions verbatim.
    # Use shlex to unquote any quoted tokens (e.g. "Sprint 203" → Sprint 203) so the
    # skill receives clean text rather than shell-quoting artefacts.
    if _UNKNOWN_FLAG_RE.search(remaining):
        if remaining:
            try:
                cleaned = " ".join(shlex.split(remaining))
            except ValueError:
                cleaned = remaining
            flags.instructions = f"{cleaned} {flags.instructions}".strip() if flags.instructions else cleaned
        return flags

    # Positional shorthand: first non-numeric → repo, first numeric → identifier.
    # Use shlex so quoted multi-word tokens (e.g. "Sprint 203") count as one token.
    try:
        pos_tokens = shlex.split(remaining)
    except ValueError:
        pos_tokens = remaining.split()
    extra_words: list[str] = []
    for token in pos_tokens:
        if token == "--":
            continue
        if (_NUMERIC.match(token) or _ISSUE_KEY.match(token)) and not flags.identifier:
            flags.identifier = token
        elif not flags.repo and not token.startswith("-"):
            flags.repo = token
        else:
            extra_words.append(token)

    # Prepend leftover positional words to instructions.
    if extra_words:
        extra = " ".join(extra_words)
        flags.instructions = f"{extra} {flags.instructions}".strip() if flags.instructions else extra

    return flags


def resolve_tracker(flags: SkillFlags, config: dict) -> str:
    """Resolve effective tracker from flags, repo URL, and config.

    Vocabulary: this function uses the Slack-routing vocabulary ('github' | 'jira').
    It is intentionally different from scripts/mq/_shared.py:resolve_tracker, which uses
    the clone/API vocabulary ('github' | 'bitbucket'). Do not unify them.

    Priority:
      1. Explicit --tracker flag
      2. Auto-detect from --repo URL domain
      3. DEFAULT_TRACKER from org config
    """
    if flags.tracker:
        return flags.tracker

    if flags.repo:
        if "github.com" in flags.repo:
            return "github"
        if "bitbucket.org" in flags.repo:
            return "jira"

    return (config.get("DEFAULT_TRACKER") or "jira").lower().strip()


def resolve_repo(flags: SkillFlags, config: dict, tracker: str) -> tuple[str | None, str]:
    """Resolve clone URL and branch from flags + org config.

    Returns (clone_url, branch). clone_url is None when no repo is available.

    Resolution for repo:
      1. --repo flag (full URL or short name expanded via org config)
      2. CODEBASE_REPO_URL env var
      3. Org config defaults (GH_ORG+GH_REPO or BITBUCKET_WORKSPACE+BITBUCKET_REPO)
      4. None (skill runs without a codebase)

    Resolution for branch:
      1. --branch flag
      2. GIT_BRANCH env var
      3. Org config branch (GitHubRepoBranch or BitbucketRepoBranch)
      4. Default: "main" for github, "main" for jira/bitbucket (both from BB_REPO_BRANCH / GH_REPO_BRANCH)
    """
    clone_url = _resolve_clone_url(flags, config, tracker)
    branch = _resolve_branch(flags, config, tracker)
    return clone_url, branch


def _resolve_clone_url(flags: SkillFlags, config: dict, tracker: str) -> str | None:
    repo = flags.repo

    if repo:
        if repo.startswith("http://") or repo.startswith("https://") or repo.startswith("git@"):
            return repo
        if "/" in repo:
            return _expand_org_repo(repo, tracker)
        return _expand_bare_name(repo, config, tracker)

    env_url = config.get("CODEBASE_REPO_URL", "").strip()
    if env_url and env_url not in ("<no value>", "{{.CodebaseRepoUrl}}"):
        return env_url

    return _url_from_org_config(config, tracker)


def _expand_org_repo(slug: str, tracker: str) -> str:
    """Expand 'org/repo' to full URL based on tracker."""
    if tracker == "github":
        return f"https://github.com/{slug}.git"
    return f"https://bitbucket.org/{slug}.git"


def _expand_bare_name(name: str, config: dict, tracker: str) -> str | None:
    """Expand bare repo name (e.g., 'myapp') to full URL using org config."""
    if tracker == "github":
        org = config.get("GH_ORG", "").strip()
        if org:
            return f"https://github.com/{org}/{name}.git"
    else:
        workspace = config.get("BITBUCKET_WORKSPACE", "").strip()
        if workspace:
            return f"https://bitbucket.org/{workspace}/{name}.git"
    return None


def _url_from_org_config(config: dict, tracker: str) -> str | None:
    """Build clone URL from org config defaults (GH_ORG+GH_REPO or BB vars)."""
    if tracker == "github":
        org = config.get("GH_ORG", "").strip()
        repo = config.get("GH_REPO", "").strip()
        if org and repo:
            return f"https://github.com/{org}/{repo}.git"
    else:
        workspace = config.get("BITBUCKET_WORKSPACE", "").strip()
        repo = config.get("BITBUCKET_REPO", "").strip()
        if workspace and repo:
            return f"https://bitbucket.org/{workspace}/{repo}.git"
    return None


def _resolve_branch(flags: SkillFlags, config: dict, tracker: str) -> str:
    if flags.branch:
        return flags.branch

    env_branch = config.get("GIT_BRANCH", "").strip()
    if env_branch and env_branch not in ("<no value>", "{{.GitBranch}}"):
        return env_branch

    if tracker == "github":
        return config.get("GH_REPO_BRANCH", "main").strip() or "main"
    return config.get("BB_REPO_BRANCH", "main").strip() or "main"


_GITHUB_REPO = re.compile(r"github\.com[/:]([^/\s]+)/([^/\s]+?)(?:\.git)?(?:/\S*)?$", re.I)


def github_identity(clone_url: str | None) -> tuple[str, str] | None:
    """(owner, name) of a GitHub clone URL, else None. An explicit ``--repo`` names the repository every tool in the job means."""
    m = _GITHUB_REPO.search(clone_url or "")
    return (m.group(1), m.group(2)) if m else None
