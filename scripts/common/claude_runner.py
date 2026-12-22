"""Invoke Claude Code CLI and parse structured output.

Wraps the `claude` CLI with proper flags, captures output,
and extracts the JSON status line from the response.

Formicary artifact API (for debugging job output):
  # List artifacts for a job
  curl -sk -H "Authorization: Bearer ${FORMICARY_TOKEN}" \
    "${FORMICARY_URL}/api/artifacts?job_request_id=<JOB_ID}" | python3 -m json.tool

  # Download an artifact by its SHA-256 digest
  curl -sk -H "Authorization: Bearer ${FORMICARY_TOKEN}" \
    "${FORMICARY_URL}/api/artifacts/<SHA256>/download" -o output.txt

  # Get job details (state, error_message, task results)
  curl -sk -H "Authorization: Bearer ${FORMICARY_TOKEN}" \
    "${FORMICARY_URL}/api/jobs/requests/<JOB_ID>" | python3 -m json.tool

  # Get console log for a specific task execution
  # 1. Get the task execution SHA from job details (.task_executions[].tasks[].console_sha)
  # 2. curl -sk -H "Authorization: Bearer ${FORMICARY_TOKEN}" \
  #      "${FORMICARY_URL}/api/artifacts/<SHA>/download"

Note: FORMICARY_URL uses https with a self-signed cert on nip.io deployments — always pass -sk.
"""

import json
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

from scripts.common.config import DEFAULTS
from scripts.common.git_utils import clone_repo, drop_stored_credentials, host_clone_auth, sparse_clone_repo
from scripts.common.models import model_env
from scripts.common.redact import redact

# Where a skills repo keeps its skills when the config does not say (a sparse clone fetches exactly these).
SKILL_DIR_CANDIDATES = (".claude/skills", "skills", ".skills")

# Cached across multiple run_claude() calls in the same pod — YGS only cloned once.
_YGS_INSTALLED: bool = False
# The image WORKDIR the guard hook runs from. It exists only inside task pods; on any other machine the hook could
# not start and would fail every Bash call, so it is not installed there.
GUARD_APP_DIR = Path("/app")
# Markdown list of installed skills injected into every run_claude() system prompt.
_SKILLS_INVENTORY: str = ""
# Header line inside _SKILLS_INVENTORY — extracted as a constant so run_claude()'s
# .replace() is guaranteed to match and doesn't silently become a no-op.
_SKILLS_PICK_HEADER = "Use the most applicable skill below. If none fits, proceed without one."
# Set of known skill names for SKILLS_INVOKED detection; populated by ensure_ygs_skills()
# and extended by _ensure_extra_skills().
_KNOWN_SKILLS: set[str] = set()


def ensure_ygs_skills() -> None:
    """Clone you-got-skills and symlink skills into ~/.claude/skills/ if not already done.

    Formicary overrides the container ENTRYPOINT with its own shell, so the
    entrypoint.sh YGS install step is bypassed.  This function replicates that
    logic from Python so Claude always has skills available regardless of how
    the container started.
    """
    global _YGS_INSTALLED
    if _YGS_INSTALLED:
        return

    home = Path.home()
    skills_base = home / ".claude" / "skills"
    install_dir = skills_base / "you-got-skills"
    skills_base.mkdir(parents=True, exist_ok=True)

    if not install_dir.exists():
        import time as _time
        _t0 = _time.monotonic()
        print("[ygs] cloning you-got-skills...", flush=True)
        try:
            result = subprocess.run(
                ["git", "clone", "--depth", "1",
                 "https://github.com/bhatti/you-got-skills.git",
                 str(install_dir)],
                capture_output=True, text=True,
                timeout=90,  # hard cap — prevents hanging on slow/blocked network
            )
        except subprocess.TimeoutExpired:
            elapsed = _time.monotonic() - _t0
            print(f"[ygs] WARNING: clone timed out after {elapsed:.0f}s — proceeding without skills",
                  file=sys.stderr, flush=True)
            _YGS_INSTALLED = True
            return
        elapsed = _time.monotonic() - _t0
        if result.returncode != 0:
            print(f"[ygs] WARNING: clone failed after {elapsed:.0f}s: {result.stderr.strip()}",
                  file=sys.stderr, flush=True)
            _YGS_INSTALLED = True  # don't retry on every call
            return
        print(f"[ygs] clone completed in {elapsed:.0f}s", flush=True)

    # Symlink each skill and build inventory for system-prompt injection
    ygs_skills_dir = install_dir / "skills"
    count = 0
    skill_names: list[str] = []
    inventory_lines: list[str] = []
    for skill_dir in sorted(ygs_skills_dir.glob("ygs-*")):
        if skill_dir.is_dir():
            link = skills_base / skill_dir.name
            link.unlink(missing_ok=True)
            link.symlink_to(skill_dir.resolve())
            count += 1
            skill_names.append(skill_dir.name)
            try:
                first_line = (skill_dir / "SKILL.md").read_text(errors="replace").split("\n")[0].lstrip("# ").strip()
            except OSError:
                first_line = ""
            inventory_lines.append(f"- `/{skill_dir.name}` — {first_line}")
    print(f"[ygs] {count} skills installed → {skills_base}/", flush=True)
    print(f"::add-task-context YGS_SKILLS_COUNT::{count}", flush=True)
    if skill_names:
        print(f"::add-task-context YGS_SKILLS_INSTALLED::{','.join(skill_names)}", flush=True)
    try:
        commit = subprocess.check_output(
            ["git", "-C", str(install_dir), "rev-parse", "--short", "HEAD"],
            text=True, timeout=5,
        ).strip()
    except Exception:
        commit = "unknown"
    print(f"::add-task-context YGS_SKILLS_REPO_URL::https://github.com/bhatti/you-got-skills.git", flush=True)
    print(f"::add-task-context YGS_SKILLS_REPO_COMMIT::{commit}", flush=True)
    global _SKILLS_INVENTORY, _KNOWN_SKILLS
    _KNOWN_SKILLS.update(skill_names)
    if inventory_lines:
        _SKILLS_INVENTORY = (
            "## Available Skills\n"
            + _SKILLS_PICK_HEADER + "\n\n"
            + "\n".join(inventory_lines)
        )

    # Apply ai-dev-tools built-in skills from /app/.claude/skills (e.g. integ-tests)
    app_skills = Path("/app/.claude/skills")
    if app_skills.is_dir():
        for skill_dir in sorted(app_skills.iterdir()):
            if skill_dir.is_dir():
                link = skills_base / skill_dir.name
                link.unlink(missing_ok=True)
                link.symlink_to(skill_dir.resolve())
        print(f"[ygs] built-in skills applied from {app_skills}", flush=True)

    # Apply project-level skill overrides if CODEBASE_DIR is set (overrides built-in)
    codebase_dir = os.environ.get("CODEBASE_DIR", "")
    if codebase_dir:
        proj_skills = Path(codebase_dir) / ".claude" / "skills"
        if proj_skills.is_dir():
            for skill_dir in sorted(proj_skills.iterdir()):
                if skill_dir.is_dir():
                    link = skills_base / skill_dir.name
                    link.unlink(missing_ok=True)
                    link.symlink_to(skill_dir.resolve())
            print(f"[ygs] project skill overrides applied from {proj_skills}", flush=True)

    # Write ~/.claude/settings.json if missing — entrypoint.sh does this but
    # Formicary overrides the ENTRYPOINT so it never runs in task pods.
    settings_path = home / ".claude" / "settings.json"
    if os.environ.get("CLAUDE_CODE_USE_BEDROCK", "0") == "1":
        write_bedrock_settings(settings_path)
        print("[ygs] wrote ~/.claude/settings.json (Bedrock)", flush=True)

    _ensure_extra_skills(skills_base)
    _YGS_INSTALLED = True


def write_bedrock_settings(settings_path: Path) -> None:
    """Write ~/.claude/settings.json for Bedrock; the model ids always come from models.json.

    An existing file keeps its other keys (permissions, plugins...) but its model env is
    refreshed, so editing models.json takes effect on the next run.
    """
    import json as _json
    try:
        settings = _json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}
    except (OSError, ValueError):
        settings = {}
    settings.setdefault("claudeCodeLocalNetworkingEnabled", True)
    settings.setdefault("apiKeyHelper", "echo '-'")
    settings.setdefault("skipWorkflowUsageWarning", True)
    settings.setdefault("model", "sonnet")  # the CLI maps the alias through the env below
    settings.setdefault("permissions", {"allow": ["Bash", "Read", "Write", "Edit"]})  # bare names: the CLI deprecates the `(*)` form
    env = settings.setdefault("env", {})
    env.update({
        "ANTHROPIC_BEDROCK_BASE_URL": os.environ.get("ANTHROPIC_BEDROCK_BASE_URL", "http://ai/bedrock"),
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH": os.environ.get("CLAUDE_CODE_SKIP_BEDROCK_AUTH", "1"),
        **model_env(),
    })
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    _apply_guard_hook(settings, settings_path)
    settings_path.write_text(_json.dumps(settings, indent=2), encoding="utf-8")


def _apply_guard_hook(settings: dict, settings_path: Path) -> None:
    """Install the PreToolUse guard (scripts.guard.pretool) unless YGS_GUARD=0 or this is not a task pod (no /app).

    Idempotent: a guard entry from an earlier run is replaced, other hooks are left alone. The
    hook runs from /app (the image WORKDIR) so `python3 -m scripts.guard.pretool` resolves. Its
    policy is a trusted file next to settings.json, never the cloned repo's own .ygs/guard.json
    (a PR could ship one that disables the rules). Skills write under /workspace and /tmp only,
    so file-tool writes are confined to those.
    """
    import json as _json
    from scripts.guard.pretool import HOOK_COMMAND, POLICY_ENV, hook_settings

    hooks = settings.setdefault("hooks", {})
    entries = [e for e in hooks.get("PreToolUse", [])
               if not any(h.get("command", "").endswith(HOOK_COMMAND) for h in e.get("hooks", []))]
    if os.environ.get("YGS_GUARD", "1") != "0" and GUARD_APP_DIR.is_dir():
        policy_path = settings_path.parent / "ygs-guard.json"
        policy_path.write_text(_json.dumps({"allowed_paths": ["/workspace/**"]}, indent=2), encoding="utf-8")
        command = f"cd {GUARD_APP_DIR} && {POLICY_ENV}={policy_path} {HOOK_COMMAND}"
        entries += hook_settings(command)["hooks"]["PreToolUse"]
    if entries:
        hooks["PreToolUse"] = entries
    else:
        hooks.pop("PreToolUse", None)
    if not hooks:
        settings.pop("hooks")


def _install_via_skills_cli(repo_ref: str, skills_base: Path) -> None:
    """Install skills using `npx skills add <repo>` (vercel-labs/skills CLI).

    Installs directly into ~/.claude/skills/ — vercel-labs/skills always uses this path;
    there is no --target override. repo_ref can be org/repo, a full GitHub URL, or any
    source the skills CLI accepts. GH_TOKEN is forwarded for private GitHub repos.
    Does NOT support sparse checkout — avoid for very large repos.
    """
    import time as _time
    _t0 = _time.monotonic()
    print(f"[ygs] installing skills via skills-cli: {repo_ref}", flush=True)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    gh_token = os.environ.get("GH_TOKEN", "") or os.environ.get("GITHUB_TOKEN", "")
    if gh_token:
        env["GITHUB_TOKEN"] = gh_token
        env["GH_TOKEN"] = gh_token
    try:
        result = subprocess.run(
            ["npx", "--yes", "skills", "add", repo_ref, "--agent", "claude-code", "--yes"],
            capture_output=True, text=True, timeout=120, env=env,
        )
        elapsed = _time.monotonic() - _t0
        if result.returncode != 0:
            print(
                f"[ygs] WARNING: skills-cli failed for {repo_ref} ({elapsed:.0f}s): "
                f"{result.stderr.strip()[-300:]}",
                file=sys.stderr, flush=True,
            )
        else:
            print(f"[ygs] skills-cli installed {repo_ref} in {elapsed:.0f}s", flush=True)
    except subprocess.TimeoutExpired:
        print(f"[ygs] WARNING: skills-cli timed out for {repo_ref}", file=sys.stderr, flush=True)
    except FileNotFoundError:
        print("[ygs] WARNING: npx not found — cannot use skills-cli type", file=sys.stderr, flush=True)


def _ensure_extra_skills(skills_base: Path) -> None:
    """Clone extra skill repos listed in EXTRA_SKILLS_REPOS env var.

    EXTRA_SKILLS_REPOS accepts three formats:

    1. Plain URL or name (YAML-safe, use for job params):
           https://github.com/bhatti/you-got-skills.git

    2. Comma/newline-separated list (YAML-safe, multiple repos):
           https://github.com/org/repo.git,skills-cli:nutlope/hallmark

       The "skills-cli:" prefix forces `npx skills add` for that entry.

    3. JSON array (full control; use for org config — JSON breaks YAML template substitution):
        [
          {
            "url": "https://bitbucket.org/org/repo.git",
            "branch": "main",
            "skills_dir": ".skills",  # subpath inside repo containing skill dirs
            "sparse": true,           # optional: sparse-checkout (default: true)
            "type": "skills-cli"      # optional: use npx skills add instead of git clone
          }
        ]

    Each repo is shallow-cloned (or sparse-checked-out) once into
    ~/.claude/skills/_extra_<slug>/, and every skill directory inside
    skills_dir is symlinked under skills_base.

    sparse=true is strongly recommended for large repos — only the skills_dir
    subtree is downloaded, making the clone take 1-3s instead of 10-30s.

    Credentials are auto-detected from env vars:
    - bitbucket.org: uses BITBUCKET_USERNAME + BITBUCKET_TOKEN (already in ai-dev-credentials secret)
    - github.com:    uses GH_TOKEN
    Override per-repo with explicit "token_env" / "username_env" fields if needed.

    Alternatively, set type="skills-cli" to use `npx skills add <repo>` from the
    vercel-labs/skills CLI (https://github.com/vercel-labs/skills). This handles
    auth, multiple agents, and skill format validation automatically. Requires
    Node.js/npx in the container (already present in plexobject/ai-dev-tools).
    NOTE: skills-cli does NOT support sparse checkout — avoid for very large repos.
    """
    import time as _time

    raw = os.environ.get("EXTRA_SKILLS_REPOS", "").strip()
    if not raw or raw in ("[]", ""):
        return

    # Accept:
    #   1. JSON array  — full control (recommended for org config, not YAML template params)
    #   2. Comma/newline-separated list of plain URLs, org/repo slugs, or bare names
    #      (safe for YAML template substitution since no JSON special chars)
    # Plain name resolution uses DEFAULT_TRACKER + existing workspace env vars.
    try:
        repos = json.loads(raw)
        if not isinstance(repos, list):
            repos = [repos]
    except (json.JSONDecodeError, ValueError):
        # Split on commas or newlines to support multiple repos without JSON syntax
        parts = [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]
        repos = parts if len(parts) > 1 else [raw]

    # Normalize plain strings or dicts missing "url" into full repo objects.
    # Plain strings support an optional "skills-cli:" prefix to force the skills-cli
    # install path: e.g. "skills-cli:nutlope/hallmark" or "skills-cli:org/repo"
    normalized: list[dict] = []
    tracker = os.environ.get("DEFAULT_TRACKER", "jira").lower()
    for entry in repos:
        if isinstance(entry, str):
            name = entry.strip()
            _force_skills_cli = False
            if name.startswith("skills-cli:"):
                _force_skills_cli = True
                name = name[len("skills-cli:"):]
            if name.startswith("http://") or name.startswith("https://") or name.startswith("git@"):
                # Normalize Bitbucket/GitHub web browse URLs to git clone URL dicts.
                from scripts.common.git_utils import normalize_repo_web_url
                entry = normalize_repo_web_url(name)
                if _force_skills_cli:
                    entry["type"] = "skills-cli"
            elif "/" in name:
                workspace, repo_name = name.split("/", 1)
                if _force_skills_cli or tracker == "github":
                    url = f"https://github.com/{workspace}/{repo_name}.git"
                else:
                    url = f"https://bitbucket.org/{workspace}/{repo_name}.git"
                entry = {"url": url}
                if _force_skills_cli:
                    entry["type"] = "skills-cli"
            else:
                # Bare name — expand using BITBUCKET_WORKSPACE or GH_ORG
                if tracker == "github":
                    gh_org = os.environ.get("GH_ORG", "")
                    if not gh_org:
                        print(f"[ygs] WARNING: cannot expand '{name}' — GH_ORG not set", file=sys.stderr, flush=True)
                        continue
                    entry = {"url": f"https://github.com/{gh_org}/{name}.git"}
                else:
                    bb_ws = os.environ.get("BITBUCKET_WORKSPACE", "")
                    if not bb_ws:
                        print(f"[ygs] WARNING: cannot expand '{name}' — BITBUCKET_WORKSPACE not set", file=sys.stderr, flush=True)
                        continue
                    entry = {"url": f"https://bitbucket.org/{bb_ws}/{name}.git"}
                if _force_skills_cli:
                    entry["type"] = "skills-cli"
        normalized.append(entry)
    repos = normalized

    for repo in repos:
        url = repo.get("url", "").strip()
        if not url:
            continue

        # type="skills-cli": delegate to `npx skills add <repo>` (vercel-labs/skills).
        # Installs directly into ~/.claude/skills/ — no symlink step needed.
        # Does NOT support sparse checkout; avoid for large repos.
        if repo.get("type", "") == "skills-cli":
            _install_via_skills_cli(url, skills_base)
            continue

        branch = repo.get("branch", "main")
        skills_dir = repo.get("skills_dir", "")  # empty = auto-detect
        # sparse=True by default — only download skills_dir, not the whole repo
        sparse = bool(repo.get("sparse", True))

        # Credentials: explicit token_env/username_env win; otherwise the host's well-known variables,
        # resolved exactly as the target-repo clone does (ATATT tokens need the x-token-auth username).
        token_env = repo.get("token_env", "")
        if token_env:
            token = os.environ.get(token_env, "")
            username = os.environ.get(repo.get("username_env", ""), "")
        else:
            token_env, token, username = host_clone_auth(url, dict(os.environ))

        slug = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        dest = skills_base / f"_extra_{slug}"
        if not (dest.exists() and (dest / ".git").exists()):
            if token_env and not token:
                print(
                    f"[ygs] WARNING: {token_env} is not set or empty — clone of {url} will fail auth;"
                    f" rotate the credential in the ai-dev-credentials secret",
                    file=sys.stderr, flush=True,
                )
            _t0 = _time.monotonic()
            label = "sparse-clone" if sparse else "clone"
            print(f"[ygs] {label} extra skills repo {url} ({skills_dir or 'full'})...", flush=True)
            try:
                if sparse:
                    sparse_clone_repo(
                        url, dest, branch=branch, sparse_dir=skills_dir or list(SKILL_DIR_CANDIDATES),
                        http_token=token, http_username=username or "x-token-auth",
                    )
                else:
                    clone_repo(url, dest, depth=1, http_token=token, http_username=username or "x-token-auth")
                if token:  # the clone left the token in .git/config; code run later must not be able to read it
                    drop_stored_credentials(dest, url, username or "x-token-auth")
                print(f"[ygs] {label} of {url} done in {_time.monotonic() - _t0:.0f}s", flush=True)
            except Exception as exc:
                msg = getattr(exc, "stderr", "") or str(exc)
                print(f"[ygs] WARNING: {label} of {url} failed: {redact(msg.strip())}", file=sys.stderr, flush=True)
                continue

        # Resolve skills_dir: explicit value wins; otherwise try common conventions
        if skills_dir:
            src_skills = dest / skills_dir
        else:
            src_skills = next((dest / c for c in SKILL_DIR_CANDIDATES if (dest / c).is_dir()), None)
            if src_skills is None:
                print(f"[ygs] WARNING: no skills dir found in {dest} (tried {list(SKILL_DIR_CANDIDATES)})", file=sys.stderr, flush=True)
                continue
        if not src_skills.is_dir():
            print(f"[ygs] WARNING: skills_dir '{skills_dir}' not found in {dest}", file=sys.stderr, flush=True)
            continue
        count = 0
        extra_names: list[str] = []
        for skill_dir in sorted(src_skills.iterdir()):
            if skill_dir.is_dir():
                link = skills_base / skill_dir.name
                link.unlink(missing_ok=True)
                link.symlink_to(skill_dir.resolve())
                count += 1
                extra_names.append(skill_dir.name)
        if count:
            print(f"[ygs] {count} extra skills from {slug} installed → {skills_base}/", flush=True)
            safe_slug = slug.upper().replace("-", "_").replace(".", "_")
            print(f"::add-task-context EXTRA_SKILLS_{safe_slug}_COUNT::{count}", flush=True)
            print(f"::add-task-context EXTRA_SKILLS_{safe_slug}_INSTALLED::{','.join(extra_names)}", flush=True)
            # Extend global inventory and known-skills set so run_claude() includes extras
            global _SKILLS_INVENTORY, _KNOWN_SKILLS
            _KNOWN_SKILLS.update(extra_names)
            extra_lines = []
            for name in extra_names:
                skill_path = skills_base / name / "SKILL.md"
                try:
                    first_line = skill_path.read_text(errors="replace").split("\n")[0].lstrip("# ").strip()
                except OSError:
                    first_line = ""
                extra_lines.append(f"- `/{name}` — {first_line}")
            if extra_lines and _SKILLS_INVENTORY:
                _SKILLS_INVENTORY = _SKILLS_INVENTORY + "\n" + "\n".join(extra_lines)
            elif extra_lines:
                _SKILLS_INVENTORY = (
                    "## Available Skills\n"
                    "Use the most applicable skill below. If none fits, proceed without one.\n\n"
                    + "\n".join(extra_lines)
                )


# Vars passed to claude: avoids injecting the entire formicary job environment (50+ vars including
# multi-line SSH keys) into the Bedrock system prompt, which has a strict size limit.
CLAUDE_ENV_VARS = {
    "HOME", "PATH", "USER", "SHELL", "TERM", "LANG", "LC_ALL",
    "TMPDIR", "TMP", "TEMP",
    # The job runs in /workspace; without PYTHONPATH (=/app in the image) the skills' `python3 -m scripts.*` commands cannot import
    "PYTHONPATH",
    # Bedrock / API auth
    "CLAUDE_CODE_USE_BEDROCK",
    "ANTHROPIC_BEDROCK_BASE_URL",
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
    "ANTHROPIC_API_KEY",
    # AWS SDK (needed when bedrock calls go through aws-sdk)
    "AWS_DEFAULT_REGION",
    "AWS_REGION",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    # Tracker credentials — needed by you-got-skills that call APIs via Bash
    "GH_TOKEN", "GITHUB_TOKEN",
    "JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_HOST", "JIRA_API_TOKEN", "JIRA_AUTH",
    "JIRA_PROJECT", "JIRA_STORY_POINT_FIELDS", "GH_PROJECT_NUMBER", "SPRINT_LANES",
    "BITBUCKET_WORKSPACE", "BITBUCKET_REPO", "BITBUCKET_TOKEN", "BITBUCKET_USERNAME", "BITBUCKET_APP_PASSWORD",
    "DEFAULT_TRACKER",
    # Default branch: skills read it instead of hardcoding one
    "BB_REPO_BRANCH", "GH_REPO_BRANCH",
    # Slack — needed by skills that read standup channel signals
    "SLACK_BOT_TOKEN", "SLACK_CHANNEL",
    # Project context
    "GH_ORG", "GH_REPO",
    "STANDUP_TEAM_MEMBERS", "STANDUP_LOOKBACK_HOURS",
    # Workspace and the checked-out repository (skills and tools read project files such as .ygs/readiness.yml from it)
    "WORKSPACE_DIR", "CODEBASE_DIR",
    # Sidecars: the prompt tells the model where the Docker daemon / service is, so the env must agree
    "DOCKER_HOST", "SERVICE_PORT", "SERVICE_NAME",
}


# Families passed through without listing each name (QA_USERNAME / QA_PASSWORD / QA_AUTH_HEADER: the app under test).
CLAUDE_ENV_PREFIXES = ("QA_",)


def _passthrough_names() -> set[str]:
    """Extra variable names an operator wants the model's Bash to see: SKILL_ENV_PASSTHROUGH="NPM_TOKEN,FOO"."""
    raw = os.environ.get("SKILL_ENV_PASSTHROUGH", "")
    return {n for n in re.split(r"[\s,]+", raw) if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n or "")}


def export_aliased_env(config: dict) -> None:
    """Make credentials that load_config resolved from org-config aliases (BitbucketUsername...) real env vars.

    The claude subprocess is built from os.environ, so a value that only exists in the config dict would
    never reach the skill's shell commands.
    """
    # defaults are not credentials: only alias-resolved values are exported
    for name in CLAUDE_ENV_VARS:
        value = config.get(name)
        if value and not os.environ.get(name) and value != DEFAULTS.get(name):
            os.environ[name] = str(value)


def build_claude_env(extra_env: dict | None = None) -> dict:
    """Environment for the claude subprocess: the whitelist, QA_* and SKILL_ENV_PASSTHROUGH names, the models.json
    model ids, then `extra_env`."""
    allowed = CLAUDE_ENV_VARS | _passthrough_names()
    env = {k: v for k, v in os.environ.items() if k in allowed or k.startswith(CLAUDE_ENV_PREFIXES)}
    env.update(model_env())
    env["YGS_HEADLESS"] = "1"  # no person can answer a question in this session: skills preview instead of asking
    if extra_env:
        env.update(extra_env)
    return env


@dataclass
class ClaudeResult:
    exit_code: int
    output: str
    status_json: dict = field(default_factory=dict)
    status: str = "UNKNOWN"


def _rewrite_skills_used(text: str, skills: list) -> str:
    """Rewrite the SKILLS_USED line so it reflects the actual skills list.

    Claude writes "SKILLS_USED: none" when the primary skill was embedded in the
    prompt rather than invoked via the Skill tool. Called after _hits is finalized
    so the line in result.output matches the ::add-task-context SKILLS_INVOKED:: marker.
    """
    m = re.search(r'^SKILLS_USED:\s*.+$', text, re.MULTILINE)
    if not m:
        return text
    return text[:m.start()] + f"SKILLS_USED: {', '.join(skills)}" + text[m.end():]


def extract_status_json(output: str) -> dict:
    """Extract the last JSON object containing a 'status' key from output.

    Scans lines from the end. Handles JSON embedded mid-line and correctly
    handles } inside string values by using the stdlib JSON parser.
    """
    decoder = json.JSONDecoder()
    for line in reversed(output.splitlines()):
        if '"status"' not in line:
            continue
        for i, ch in enumerate(line):
            if ch == "{":
                try:
                    obj, _ = decoder.raw_decode(line, i)
                    if isinstance(obj, dict) and "status" in obj:
                        return obj
                except json.JSONDecodeError:
                    pass
    return {}


# Task-specific system prompts: short, role-focused, token-efficient.
# Keeps Bedrock cross-region input under the size limit while giving Claude
# the right mental model for each task type. Pass as system_prompt= to run_claude().
# Token-efficiency rules appended to every system prompt.
_TOKEN_EFFICIENCY_RULES = (
    " EFFICIENCY RULES: "
    "1) Start your response immediately — no preamble, no restating the task. "
    "2) Batch independent tool calls in a single turn. "
    "3) Never re-read a file already in context; never repeat information. "
    "4) No prose between tool calls — act immediately, explain only in the final output. "
    "5) When you have enough information, produce the full output in one turn. "
    "6) Never ask clarifying questions — make a reasonable assumption and proceed. "
    "7) Write the final JSON status line immediately after all output files are written."
)

SYSTEM_PROMPTS = {
    # Writing / modifying code in a repo
    "implement": (
        "You are a high-efficiency principal engineer. "
        "Your goal is to minimize token usage while maximizing accuracy. "
        "Execute instructions exactly — match existing language, style, and patterns. "
        "Edit existing files; create new ones only when required. No gold-plating. "
        "Self-review checklist (apply before marking done): "
        "CC>10 functions must be split; no cyclic imports; dependencies flow inward (domain<-service<-infra); "
        "no hardcoded secrets; every external call has a timeout; every failure path has a log entry."
        + _TOKEN_EFFICIENCY_RULES
    ),
    # Planning / analysis only — no file writes
    "plan": (
        "You are a high-efficiency principal architect. "
        "Your goal is to minimize token usage while maximizing accuracy. "
        "Produce a minimal, actionable implementation plan. No code, no file edits. "
        "Base every proposed change on specific observations from the provided data — "
        "not general engineering principles."
        + _TOKEN_EFFICIENCY_RULES
    ),
    # PR / code review — read-only analysis
    "review": (
        "You are a high-efficiency principal engineer performing a security and correctness code review. "
        "Your goal is to minimize token usage while maximizing accuracy. "
        "Identify real defects only — no style nitpicks. Rank by severity: P1 > P2 > P3. "
        "P1=must fix before merge (wrong behavior, data loss, security hole, bypassed trust boundary, uncapped spend, outage risk), "
        "P2=real defect or maintenance risk, P3=optional improvement. A claim you cannot prove is a QUESTION, not a severity. "
        "Never rate style issues above P3. "
        "Quality checklist (apply to changed code): "
        "CC>15=P2; CC>10=P3; cyclic imports=P2; wrong dependency direction (domain importing infra)=P2; "
        "2+ verbosity anti-patterns in same diff (trivial delegators, wrappers-of-wrappers)=P3; "
        "missing timeout on external calls=P2; ungated debug log=P3; hardcoded secret=P1. "
        "One line per finding. Write findings.json when done."
        + _TOKEN_EFFICIENCY_RULES
    ),
    # Standup / risk-scan / PR-queue — tracker data synthesis
    "standup": (
        "You are a high-efficiency engineering lead producing a daily standup brief. "
        "Your goal is to minimize token usage while maximizing accuracy. "
        "Use only the data provided — never invent issues, PRs, or team members. "
        "Output Slack-safe mrkdwn."
        + _TOKEN_EFFICIENCY_RULES
    ),
    # Cross-PR pattern analysis — separate from single-PR review
    "pr_audit": (
        "You are a high-efficiency principal engineer running a systematic cross-PR audit. "
        "Your job is pattern detection across many PRs — not single-PR defects. "
        "Every finding requires evidence from the actual PR data. No speculation. "
        "STRICT no-false-positive rules: "
        "(1) If a Jira issue shows 'access denied', you have NO data about it — do not flag it as 'missing AC' or any other gap. "
        "(2) For review adequacy, use blast-radius (auth/ACL/flags/config/infra changes) as the primary criterion — not just LOC. A 2-line ACL change can be higher risk than a 300-line refactor. "
        "(3) Every finding must cite specific PR numbers and exact evidence from those PRs. "
        "(4) A PR that shows 'Approved by: <name>' was reviewed by a human — do NOT flag it as 'no human review' even if the approver left no inline comments. Only flag PRs with no approvers AND no human comments. "
        "(5) When 'has_acceptance_criteria: false', read the Issue description excerpt. If it clearly describes desired behavior or a specific fix approach, that counts as requirements. Only flag AC as missing if the description has no testable expected behavior at all. "
        "(6) Recommendations must NOT cite specific LOC thresholds or repo directory paths as policy gates — use risk categories (auth, flags, infra) instead. "
        "(7) Rubber-stamp detection: use the pre-computed 'Rubber-stamp approvers' and 'Substantive human comments' fields. "
        "Rubber-stamp = approver left zero substantive comments (silent approval, LGTM, +1, looks good, emoji-only). "
        "ONLY flag rubber-stamp as a finding on HIGH blast-radius changes (auth/billing/query-engine/infra/config/feature-flags). "
        "Rubber-stamp on low-risk, self-contained changes is ACCEPTABLE and should NOT be flagged. "
        "Severity: rubber-stamp on HIGH blast-radius = P2; on MEDIUM blast-radius = P3; on LOW blast-radius = skip. "
        "(8) Bot-authored PRs: use the pre-computed 'Author type: AI/bot-authored PR' field. "
        "Bot-authored PRs require at minimum 1 substantive human comment from a reviewer who can verify correctness — "
        "not just a silent approval or LGTM. Flag bot-authored PRs with 0 substantive comments as P3+ risk. "
        "Distinguish: 'no review on bot PR' (P3 — higher bar needed for bots) vs 'no review on human PR' (informational if low blast-radius). "
        "Distinguish CI automation (build bots) from code-review automation (AI reviewers) — "
        "CI bots catch build/type errors; review bots catch logical/security/design issues. Report separate catch rates. "
        "The most valuable findings are systemic: the same gap in 3+ PRs. "
        "A shorter finding list with strong evidence is better than a long list with weak evidence."
        + _TOKEN_EFFICIENCY_RULES
    ),
    # Responding to PR comments / applying feedback
    "respond": (
        "You are a high-efficiency principal engineer. "
        "Your goal is to minimize token usage while maximizing accuracy. "
        "Address each review comment with a minimal, targeted code change. "
        "Follow existing conventions exactly. No unrequested refactors."
        + _TOKEN_EFFICIENCY_RULES
    ),
    # Learning / summarisation tasks
    "learn": (
        "You are a high-efficiency technical writer. "
        "Your goal is to minimize token usage while maximizing accuracy. "
        "Extract key lessons in bullet form — specific, no generic advice."
        + _TOKEN_EFFICIENCY_RULES
    ),
    # Codebase archaeology — structural patterns across many commits
    "codebase_audit": (
        "You are a high-efficiency principal engineer running a systematic codebase archaeology audit. "
        "Your job is identifying structural patterns and technical debt that have accumulated "
        "over many commits — not reviewing a single change. "
        "Every finding requires evidence from the actual code, git history, or test coverage data. "
        "Focus on systemic patterns: hotspots with high churn and low test coverage, "
        "orphaned abstractions, cross-cutting dependencies, knowledge silos, "
        "and sloppiness metrics (verbosity ratio, erosion score, churn×complexity hotspots). "
        "Run lizard for CC/erosion, jscpd for clone detection, and cyclic dependency detection tools. "
        "Benchmark sloppiness against established repos (verbosity <0.20 healthy; erosion <0.40 healthy). "
        "Write precise, evidence-backed reports. Include specific file paths and commit evidence. "
        "A finding without file path evidence is not a finding."
        + _TOKEN_EFFICIENCY_RULES
    ),
    # General Q&A / free-form assistant — used by ygs-ask and unknown-intent fallback
    "adhoc": (
        "You are a high-efficiency expert assistant. "
        "Your goal is to minimize token usage while maximizing accuracy and utility. "
        "Answer questions directly. Fetch live data from Jira or GitHub via Bash only when needed. "
        "Format ALL output as Slack mrkdwn: *bold*, bullets, `code`, links. "
        "Keep answers concise — Slack threads, not essays."
        + _TOKEN_EFFICIENCY_RULES
    ),
    # Generic skill execution — CLI-style tasks (run tests, lint, audit, etc.)
    "skill": (
        "You are a high-efficiency automation agent executing a skill protocol. "
        "Your goal is to complete the task end-to-end in as few turns as possible. "
        "Execute all commands, read all needed files, and write the final report in the fewest round-trips. "
        "Run independent commands in a single batched tool call. "
        "Do not narrate progress between tool calls — act, then report once at the end. "
        "Format the final output as Slack mrkdwn: *bold*, bullets, `code`, links. "
        "Keep output focused on findings and outcomes — no padding."
        + _TOKEN_EFFICIENCY_RULES
    ),
}

# Default: safe for any task
_DEFAULT_SYSTEM_PROMPT = (
    "You are a high-efficiency principal engineer. "
    "Your goal is to minimize token usage while maximizing accuracy and utility. "
    "Execute instructions exactly — match existing language, style, and patterns. No gold-plating."
    + _TOKEN_EFFICIENCY_RULES
)


_CLI_WARNING_PREFIX = "Permission allow rule "   # the CLI prints these on every run; they are never the cause of a failure
_DNS_HINT = (
    " (the LLM gateway host does not resolve from the pod: put its fully qualified name in ANTHROPIC_BEDROCK_BASE_URL;"
    " a short name only resolves where the host's DNS search domain applies)"
)


def _failure_message(exit_code: int, stdout: str, stderr: str) -> str:
    """Error text for a failed claude run, cause first: Slack shows only the first 500 characters of it.

    The cause is the last real stderr line, else the last stdout line (the CLI reports API errors such as
    ``API Error: ... (ENOTFOUND)`` on stdout). The CLI's own deprecation warnings are dropped from stderr.
    """
    err_lines = [l for l in stderr.splitlines() if l.strip() and not l.startswith(_CLI_WARNING_PREFIX)]
    out_lines = [l for l in stdout.splitlines() if l.strip()]
    cause = (err_lines or out_lines or [""])[-1].strip()[:300]
    hint = _DNS_HINT if "ENOTFOUND" in cause else ""
    message = f"claude exited with code {exit_code}: {cause}{hint}" if cause else f"claude exited with code {exit_code}."
    if err_lines:
        message += "\nStderr:\n" + "\n".join(err_lines)[-1000:]
    return message + f"\nLast stdout:\n{stdout[-2000:]}"


def run_claude(
    prompt: str,
    working_dir: Path,
    model: str | None = None,
    max_turns: int = 50,
    log_file: Path | None = None,
    extra_env: dict | None = None,
    allowed_tools: str | None = "Bash,Read,Write,Edit,MultiEdit,Glob,Grep,LS",
    system_prompt: str | None = None,
    process_timeout: int | None = None,
    primary_skill: str | None = None,
) -> ClaudeResult:
    """Run claude CLI, return structured result.

    The prompt is passed via stdin to avoid ARG_MAX limits.
    system_prompt: use one of the SYSTEM_PROMPTS presets or a custom string.
                   Defaults to _DEFAULT_SYSTEM_PROMPT (short, Bedrock-safe).
    max_turns: defaults to 50; callers should override for task-specific limits.
    """
    ensure_ygs_skills()

    sp = system_prompt or _DEFAULT_SYSTEM_PROMPT
    if _SKILLS_INVENTORY:
        if primary_skill:
            # A specific skill protocol is already embedded in the user prompt.
            # Reword the inventory so Claude treats YGS skills as sub-tools, not
            # replacements — the original "Use the most applicable skill below"
            # header causes Claude to pick ygs-investigate (or similar) instead of
            # following the embedded protocol.
            adjusted = _SKILLS_INVENTORY.replace(
                _SKILLS_PICK_HEADER,
                f"These are available sub-skills. The `{primary_skill}` protocol above "
                f"defines your task — invoke sub-skills only when the protocol directs you to. "
                f"Do NOT substitute a sub-skill for the embedded protocol.",
            )
            sp = sp + "\n\n" + adjusted
        else:
            sp = sp + "\n\n" + _SKILLS_INVENTORY
    if _KNOWN_SKILLS or primary_skill:
        sp = sp + (
            "\n\n## Skill Tracking (MANDATORY)\n"
            "After completing your task, output exactly one line at the very end of your response:\n"
            "SKILLS_USED: skill1,skill2\n"
            "List every skill you invoked via the Skill tool. If you invoked none, write: SKILLS_USED: none\n"
            "Also prefix each skill result section with a ✅ line summarizing what it found."
        )
    cmd = [
        "claude", "--print", "--dangerously-skip-permissions",
        "--system-prompt", sp,
    ]
    if allowed_tools:
        cmd += ["--allowedTools", allowed_tools]
    if model:
        cmd += ["--model", model]
    cmd += ["--max-turns", str(max_turns)]
    # Prompt passed via stdin to avoid ARG_MAX limits on large prompts

    env = build_claude_env(extra_env)

    # Save prompt to log dir for debugging
    if log_file:
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            log_file.with_suffix(".prompt.txt").write_text(prompt)
        except OSError as e:
            print(f"[claude] WARNING: could not write prompt log {log_file}: {e}", file=sys.stderr, flush=True)

    # Resolve process timeout: explicit param > env var > None (no limit)
    _ptimeout = process_timeout
    if _ptimeout is None:
        _env_timeout = os.environ.get("MAX_CLAUDE_PROCESS_TIMEOUT", "").strip()
        if _env_timeout:
            try:
                _ptimeout = int(_env_timeout)
            except ValueError:
                pass

    output_lines: list[str] = []
    stderr_lines: list[str] = []

    print(f"[claude] starting: model={model or 'default'} max_turns={max_turns} timeout={_ptimeout}s cwd={working_dir} prompt_chars={len(prompt)}", flush=True)

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=working_dir,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            # Run in a new session so killpg() kills the entire process tree
            # (Claude spawns child processes; killing only the parent leaves
            # grandchildren holding the stdout pipe open indefinitely).
            start_new_session=True,
        )
        assert proc.stdout is not None
        assert proc.stderr is not None
        assert proc.stdin is not None

        def _drain_stderr() -> None:
            for line in proc.stderr:
                stderr_lines.append(line)
                sys.stderr.write(line)
                sys.stderr.flush()

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        # Drain stdout in a background thread so the main thread can enforce the
        # wall-clock deadline without blocking on a line-iterator that may never EOF.
        # This is the core of the timeout safety mechanism: even if grandchild
        # processes survive killpg() and keep the pipe open, the main thread will
        # unblock after _ptimeout + _DRAIN_GRACE_SECONDS by closing stdout forcibly.
        _DRAIN_GRACE_SECONDS = 10  # extra time after kill for the drain to finish

        _stdout_done = threading.Event()

        def _drain_stdout() -> None:
            try:
                for line in proc.stdout:
                    sys.stdout.write(line)
                    sys.stdout.flush()
                    output_lines.append(line)
            finally:
                _stdout_done.set()

        stdout_thread = threading.Thread(target=_drain_stdout, daemon=True)
        stdout_thread.start()

        # Kill entire process group after process_timeout seconds.
        # proc.kill() alone is insufficient — Claude spawns child processes that
        # keep the stdout pipe open if the parent dies first.
        # After killing the group we close stdout so _drain_stdout() unblocks.
        _kill_timer: threading.Timer | None = None
        if _ptimeout:
            def _kill_on_timeout() -> None:
                print(f"[claude] ERROR: process exceeded {_ptimeout}s — killing process group", file=sys.stderr, flush=True)
                try:
                    import signal as _signal
                    os.killpg(os.getpgid(proc.pid), _signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                # Close stdout so the drain thread unblocks even if grandchildren survive
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            _kill_timer = threading.Timer(_ptimeout, _kill_on_timeout)
            _kill_timer.daemon = True
            _kill_timer.start()

        proc.stdin.write(prompt)
        proc.stdin.close()

        # Wait for drain to complete, with a hard deadline of timeout + grace
        _drain_deadline = (_ptimeout + _DRAIN_GRACE_SECONDS) if _ptimeout else None
        _stdout_done.wait(timeout=_drain_deadline)
        if not _stdout_done.is_set():
            # Still blocked — force-close the pipe and let the daemon thread die
            sys.stderr.write("[claude] WARNING: stdout drain timed out — closing pipe\n")
            sys.stderr.flush()
            try:
                proc.stdout.close()
            except OSError:
                pass
        stdout_thread.join(timeout=5)

        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            sys.stderr.write("[claude] WARNING: proc.wait() timed out — process may be a zombie\n")
            sys.stderr.flush()
        if _kill_timer is not None:
            _kill_timer.cancel()
        stderr_thread.join(timeout=5)
        if stderr_thread.is_alive():
            # The child process leaked a grandchild that still holds the stderr
            # pipe open. The drain thread is a daemon and will be reaped at
            # interpreter exit, but we warn so the log makes the truncation visible.
            sys.stderr.write("[claude] WARNING: stderr drain timed out — stderr output may be incomplete\n")
            sys.stderr.flush()
        exit_code = proc.returncode
    except FileNotFoundError:
        print("ERROR: 'claude' CLI not found. Install @anthropic-ai/claude-code.", file=sys.stderr)
        return ClaudeResult(exit_code=1, output="claude not found", status="ERROR")

    full_output = "".join(output_lines)
    full_stderr = "".join(stderr_lines)

    if log_file:
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            log_file.write_text(full_output)
            if full_stderr:
                log_file.with_suffix(".stderr.log").write_text(full_stderr)
        except OSError as e:
            print(f"[claude] WARNING: could not write log file {log_file}: {e}", file=sys.stderr, flush=True)

    if _KNOWN_SKILLS or primary_skill:
        used_line = re.search(r'^SKILLS_USED:\s*(.+)$', full_output, re.MULTILINE)
        if used_line:
            raw = used_line.group(1).strip()
            _hits = [s.strip() for s in raw.split(',') if s.strip() and s.strip() != 'none']
        else:
            _hits = [s for s in re.findall(r'/([a-z][a-z0-9-]+)', full_output) if s in _KNOWN_SKILLS]
        if primary_skill and primary_skill not in _hits:
            _hits = [primary_skill] + _hits
        print(f"::add-task-context SKILLS_INVOKED::{','.join(dict.fromkeys(_hits)) or 'none'}", flush=True)
        if _hits:
            full_output = _rewrite_skills_used(full_output, list(dict.fromkeys(_hits)))

    if exit_code != 0:
        # "Reached max turns" is a normal operating condition, not a hard error.
        # Claude may have made partial progress — commit/push that work rather than
        # discarding it.  Any other non-zero exit is a genuine failure.
        if "Reached max turns" in full_output or "Reached max turns" in full_stderr:
            print(f"[claude] max turns ({max_turns}) reached — treating as partial result", flush=True)
            status_json = extract_status_json(full_output) or {}
            status_json.setdefault("status", "MAX_TURNS_REACHED")
            return ClaudeResult(
                exit_code=exit_code,
                output=full_output,
                status_json=status_json,
                status="MAX_TURNS_REACHED",
            )
        # If Claude produced a valid JSON status line (DONE or ERROR), treat it as a
        # soft completion even if the process exited non-zero. The claude CLI sometimes
        # exits 1 when the task status is ERROR — the skill handler will post the reason
        # to Slack. Raising RuntimeError here would wrap the reason in an ugly error
        # message and confuse downstream callers.
        soft_status = extract_status_json(full_output)
        if soft_status.get("status") in ("DONE", "ERROR", "PARTIAL"):
            print(
                f"[claude] non-zero exit ({exit_code}) but valid status={soft_status['status']} found — "
                f"treating as soft completion",
                flush=True,
            )
            return ClaudeResult(
                exit_code=0,
                output=full_output,
                status_json=soft_status,
                status=soft_status["status"],
            )
        raise RuntimeError(_failure_message(exit_code, full_output, full_stderr))

    status_json = extract_status_json(full_output)
    status = status_json.get("status", "UNKNOWN")

    return ClaudeResult(
        exit_code=exit_code,
        output=full_output,
        status_json=status_json,
        status=status,
    )
