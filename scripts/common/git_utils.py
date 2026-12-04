"""Git operations: clone, branch, commit, push.

All operations are idempotent — safe to call multiple times.
"""

import os
import re
import subprocess
import sys
import time
from urllib.parse import urlparse
from pathlib import Path

_TRANSIENT_PUSH_ERRORS = (
    "GnuTLS recv error",
    "GnuTLS send error",
    "TLS packet",
    "SSL_read",
    "SSL_connect",
    "Connection reset by peer",
    "Connection timed out",
    "Could not resolve host",
    "recv error",
    "send error",
    "error: RPC failed",
    "curl 56",  # curl receive error
    "curl 35",  # curl SSL error
    "curl 28",  # curl timeout
)


def _run(cmd: list[str], cwd: Path | None = None, check: bool = True, env=None) -> subprocess.CompletedProcess:
    result = subprocess.run(cmd, cwd=cwd, check=False, capture_output=True, text=True, env=env)
    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode, result.args, result.stdout, result.stderr
        )
    return result


def git_env(extra: dict | None = None) -> dict:
    """Return env copy for git: no interactive prompts, and no credential helper.

    Tokens travel in the URL; with a helper configured (macOS ``osxkeychain``, ``store``, ``cache``) git would save
    them after the first successful fetch. An empty ``credential.helper`` resets the helper list for this process only.
    """
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    n = int(env.get("GIT_CONFIG_COUNT") or 0)
    env.update({"GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": "credential.helper", f"GIT_CONFIG_VALUE_{n}": ""})
    if extra:
        env.update(extra)
    return env


def _run_git(
    cmd: list[str],
    *,
    env: dict | None = None,
    timeout: int | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess:
    """Run a git command; raise CalledProcessError with credentials redacted on failure."""
    run_kwargs: dict = {"capture_output": True, "text": True, "env": env if env is not None else git_env()}
    if timeout is not None:
        run_kwargs["timeout"] = timeout
    if cwd is not None:
        run_kwargs["cwd"] = str(cwd)
    result = subprocess.run(cmd, **run_kwargs)
    if result.returncode != 0:
        safe_cmd = [_redact_url(arg) for arg in cmd]
        raise subprocess.CalledProcessError(result.returncode, safe_cmd, result.stdout, result.stderr)
    return result


def _slug(text: str, max_len: int = 40) -> str:
    """Convert arbitrary text to a URL-safe slug."""
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:max_len].rstrip("-")


def make_branch_name(issue_id: str, title: str, nonce: str | None = None) -> str:
    """Generate branch name: ai/{issue_id}-{slug}-{nonce}"""
    slug = _slug(title)
    if nonce is None:
        import secrets
        nonce = secrets.token_hex(4)
    return f"ai/{issue_id}-{slug}-{nonce}"


def get_bitbucket_git_username(config: dict) -> str:
    """Return the correct username for Bitbucket git HTTPS operations.

    Atlassian ATATT access tokens require 'x-token-auth' as the git username,
    not the account email. App passwords use the account email/username.
    """
    token = config.get("BITBUCKET_TOKEN", config.get("BITBUCKET_APP_PASSWORD", ""))
    if token.startswith("ATATT"):
        return "x-token-auth"
    return config.get("BITBUCKET_USERNAME", "x-token-auth")


def host_clone_auth(url: str, env: dict) -> tuple[str, str, str]:
    """Credentials for cloning *url* from bitbucket.org or github.com: ``(token_var, token, username)``.

    Same rules as ``resolve_clone_auth`` (Atlassian ATATT tokens need the ``x-token-auth`` username, not the
    email; app passwords are accepted as a fallback), keyed on the URL's host instead of the tracker so a
    skills repo on another host than the job's tracker still authenticates. Unknown hosts get no credentials.
    """
    host = (urlparse(url).hostname or "").lower()
    if host == "bitbucket.org":
        token = env.get("BITBUCKET_TOKEN") or env.get("BITBUCKET_APP_PASSWORD", "")
        return "BITBUCKET_TOKEN", token, get_bitbucket_git_username({**env, "BITBUCKET_TOKEN": token}) if token else "x-token-auth"
    if host == "github.com":
        return "GH_TOKEN", env.get("GH_TOKEN") or env.get("GITHUB_TOKEN", ""), "x-access-token"
    return "", "", ""


def _embed_credentials(url: str, username: str, token: str) -> str:
    """Return URL with credentials embedded: https://user:token@host/path.

    Username is percent-encoded; token is left as-is (Atlassian ATATT tokens
    contain = signs that must not be encoded for git to accept them).
    Raises ValueError if url has no '://' scheme separator.
    """
    from urllib.parse import quote

    scheme_end = url.index("://")  # ValueError if no scheme — callers must pass https:// URLs
    scheme = url[:scheme_end]
    rest = url[scheme_end + 3:]
    return f"{scheme}://{quote(username, safe='')}:{token}@{rest}"


def _redact_url(url: str) -> str:
    """Replace credentials in a URL with *** for safe logging."""
    return re.sub(r"://[^@]*@", "://***@", url)


_TOKEN_ENV = {"github.com": "${GH_TOKEN:-$GITHUB_TOKEN}", "bitbucket.org": "${BITBUCKET_TOKEN:-$BITBUCKET_APP_PASSWORD}"}


def drop_stored_credentials(repo: Path, clean_url: str, username: str) -> None:
    """Remove the token that ``clone_repo`` left in ``.git/config`` (the credential-bearing origin URL).

    Anything that can read the checkout, such as a PR's tests or build scripts, could otherwise read the token. The
    origin URL becomes ``clean_url`` and a repo-local credential helper supplies the token from the *environment of
    the process that runs git*, so a command run with the platform's tokens scrubbed (``scripts.common.env_scrub``)
    gets none, while later fetches by the skill itself still authenticate.
    """
    import shlex

    _run_git(["git", "remote", "set-url", "origin", clean_url], cwd=repo)
    host = urlparse(clean_url).hostname or ""
    if host in _TOKEN_ENV:
        helper = (f'!f() {{ [ "$1" = get ] || exit 0; echo username={shlex.quote(username)}; echo "password={_TOKEN_ENV[host]}"; }}; f')
        _run_git(["git", "config", "--local", f"credential.https://{host}.helper", helper], cwd=repo)


def clone_repo(
    url: str,
    dest: Path,
    depth: int = 100,
    ssh_key: str = "",
    http_token: str = "",
    http_username: str = "x-token-auth",
) -> Path:
    """Clone repo. If dest exists and is a git repo, fetch instead of re-cloning.

    Auth priority:
      1. http_token: credentials embedded in URL (works with Atlassian ATATT tokens)
      2. ssh_key: writes key to temp file, uses GIT_SSH_COMMAND
      3. Neither: relies on ssh-agent or ~/.ssh/id_* in the container
    """
    import shutil
    import tempfile

    dest = Path(dest)
    key_path = ""
    env = git_env()

    if http_token:
        git_url = _embed_credentials(url, http_username, http_token)
        # No GIT_SSH_COMMAND — pure HTTPS path
    elif ssh_key:
        git_url = url
        # Normalize: env vars serialized via JSON encode newlines as two-char \n;
        # bash double-quoted exports don't expand them, so Python sees literal \n.
        ssh_key = ssh_key.replace("\\n", "\n")
        fd, key_path = tempfile.mkstemp(suffix=".pem")
        with os.fdopen(fd, "w") as f:
            f.write(ssh_key)
            if not ssh_key.endswith("\n"):
                f.write("\n")
        os.chmod(key_path, 0o600)
        env["GIT_SSH_COMMAND"] = f"ssh -i {key_path} -o StrictHostKeyChecking=no -o BatchMode=yes"
    else:
        git_url = url
        env["GIT_SSH_COMMAND"] = "ssh -o StrictHostKeyChecking=no -o BatchMode=yes"

    try:
        if dest.exists() and (dest / ".git").exists():
            try:
                # Refresh the stored remote URL so a rotated token is always current
                if http_token:
                    _run_git(["git", "remote", "set-url", "origin", git_url], cwd=dest, env=env)
                _run(["git", "fetch", "--depth", str(depth), "origin"], cwd=dest, env=env)
                return dest
            except subprocess.CalledProcessError as e:
                print(f"git fetch failed, re-cloning ({e.returncode}): {e.stderr.strip()}", file=sys.stderr)
                shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        _run_git(["git", "clone", "--depth", str(depth), git_url, str(dest)], env=env)
    finally:
        if key_path and os.path.exists(key_path):
            os.unlink(key_path)

    return dest


def configure_git(repo_path: Path, name: str, email: str) -> None:
    """Set local git user identity."""
    _run(["git", "config", "user.name", name], cwd=repo_path)
    _run(["git", "config", "user.email", email], cwd=repo_path)


def create_branch(repo_path: Path, branch_name: str, base_branch: str = "") -> str:
    """Create/checkout branch. Idempotent — reuses if it already exists.

    base_branch: when creating a new branch, fork from this remote branch
    (e.g. "stage" or "develop") instead of whatever HEAD the clone landed on.
    If empty, forks from the current HEAD.

    Strategy (in order):
    1. Branch already exists locally → checkout
    2. refs/remotes/origin/<branch> exists → checkout -b tracking it
    3. Remote has the branch → fetch with explicit refspec (creates tracking ref), then checkout
    4. None of the above → create new branch, forking from origin/<base_branch> if specified
    """
    # 1. Already local
    result = _run(["git", "branch", "--list", branch_name], cwd=repo_path)
    if result.stdout.strip():
        _run(["git", "checkout", branch_name], cwd=repo_path)
        return branch_name

    # 2. Local tracking ref refs/remotes/origin/<branch> exists
    tracking = _run(
        ["git", "rev-parse", "--verify", f"refs/remotes/origin/{branch_name}"],
        cwd=repo_path, check=False,
    )
    if tracking.returncode == 0:
        _run(["git", "checkout", "-b", branch_name, f"origin/{branch_name}"], cwd=repo_path)
        return branch_name

    # 3. Branch exists on remote — fetch with explicit refspec so tracking ref is created
    remote = _run(
        ["git", "ls-remote", "--heads", "origin", branch_name], cwd=repo_path, check=False
    )
    if remote.stdout.strip():
        refspec = f"+refs/heads/{branch_name}:refs/remotes/origin/{branch_name}"
        _run(["git", "fetch", "--depth", "100", "origin", refspec], cwd=repo_path)
        _run(["git", "checkout", "-b", branch_name, f"origin/{branch_name}"], cwd=repo_path)
        return branch_name

    # 4. New branch — fork from origin/<base_branch> so unrelated commits on other
    #    branches are excluded (e.g. if BASE_BRANCH=stage, branch from stage not main).
    if base_branch:
        # Ensure the base branch tracking ref exists; a shallow clone of a different
        # default branch may not have fetched it yet.
        base_tracking = _run(
            ["git", "rev-parse", "--verify", f"refs/remotes/origin/{base_branch}"],
            cwd=repo_path, check=False,
        )
        if base_tracking.returncode != 0:
            refspec = f"+refs/heads/{base_branch}:refs/remotes/origin/{base_branch}"
            _run(["git", "fetch", "--depth", "100", "origin", refspec], cwd=repo_path)
        _run(["git", "checkout", "-b", branch_name, f"origin/{base_branch}"], cwd=repo_path)
    else:
        _run(["git", "checkout", "-b", branch_name], cwd=repo_path)
    return branch_name


def current_branch(repo_path: Path) -> str:
    """Return the current branch name."""
    result = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_path)
    return result.stdout.strip()


def commit_all(repo_path: Path, message: str) -> bool:
    """Stage all changes and commit. Returns False if nothing to commit."""
    _run(["git", "add", "-A"], cwd=repo_path)
    result = _run(["git", "status", "--porcelain"], cwd=repo_path)
    if not result.stdout.strip():
        return False
    _run(["git", "commit", "-m", message], cwd=repo_path)
    return True


def push_branch(
    repo_path: Path,
    branch: str,
    force_with_lease: bool = True,
    http_token: str = "",
    http_username: str = "x-token-auth",
    url: str = "",
    max_retries: int = 3,
) -> None:
    """Push branch to origin with automatic retry on transient network errors.

    http_token/http_username/url: when provided, refreshes the stored remote URL
    before pushing so a rotated token is always current.
    max_retries: number of additional attempts after the first failure (default 3).
    Retries use exponential backoff: 5s, 15s, 45s.
    Only retries on known transient network/TLS errors; auth failures raise immediately.
    """
    env = git_env()
    if http_token and url:
        git_url = _embed_credentials(url, http_username, http_token)
        _run_git(["git", "remote", "set-url", "origin", git_url], cwd=repo_path, env=env)

    cmd = ["git", "push", "origin", branch]
    if force_with_lease:
        # Shallow clones mark tracking refs stale even after explicit refspec fetches.
        # These branches are AI-owned (no human pushes), so --force is safe.
        cmd.append("--force")

    for attempt in range(max_retries + 1):
        result = _run(cmd, cwd=repo_path, check=False, env=env)
        if result.returncode == 0:
            return
        stderr = result.stderr + result.stdout
        # Fall back to set-upstream on first push (no tracking branch yet)
        if "has no upstream branch" in stderr or "no upstream configured" in stderr:
            _run(["git", "push", "--set-upstream", "origin", branch], cwd=repo_path, env=env)
            return
        exc = subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
        # Only retry on transient network/TLS errors; auth/permission errors fail fast
        is_transient = any(pat in stderr for pat in _TRANSIENT_PUSH_ERRORS)
        if not is_transient or attempt >= max_retries:
            raise exc
        delay = 5 * (3 ** attempt)  # 5s, 15s, 45s
        print(
            f"[git] push attempt {attempt + 1}/{max_retries} failed (transient): "
            f"{stderr.strip()[:120]} — retrying in {delay}s",
            file=sys.stderr, flush=True,
        )
        time.sleep(delay)



def get_commit_count(repo_path: Path, base_branch: str = "main") -> int:
    """Count commits on current branch since base_branch.

    Prefers origin/<base_branch> so shallow clones that only have the
    tracking ref (not a local branch) resolve correctly.
    """
    # Try origin/<base_branch> first — always present after fetch, even in
    # shallow clones where no local branch named <base_branch> exists.
    for ref in (f"origin/{base_branch}", base_branch):
        result = _run(
            ["git", "rev-list", "--count", f"{ref}..HEAD"], cwd=repo_path, check=False
        )
        if result.returncode == 0:
            try:
                return int(result.stdout.strip())
            except ValueError:
                return 0
    return 0


def resolve_clone_auth(config: dict, tracker: str = "") -> tuple[str, str, str]:
    """Extract git clone credentials from config for a given tracker.

    Returns (http_token, http_username, ssh_key). Callers pass these to clone_repo().
    """
    if not tracker:
        tracker = (config.get("DEFAULT_TRACKER") or "").lower().strip()

    ssh_key = config.get("SSH_PRIVATE_KEY", "")

    if tracker in ("jira", "bitbucket", "jira/bitbucket"):
        http_token = config.get("BITBUCKET_TOKEN", config.get("BITBUCKET_APP_PASSWORD", ""))
        http_username = get_bitbucket_git_username(config) if http_token else "x-token-auth"
        return http_token, http_username, ssh_key

    http_token = config.get("GH_TOKEN", config.get("GITHUB_TOKEN", ""))
    http_username = "x-access-token" if http_token else ""
    return http_token, http_username, ssh_key


def clone_by_tracker(config: dict, dest: Path, tracker: str = "") -> Path:
    """Clone a repo using the correct auth for the tracker (github or bitbucket).

    This is the single source of truth for clone auth logic — all workflows
    (implement, pr-audit, etc.) should call this instead of duplicating auth.

    Args:
        config: merged config dict (env vars + org configs)
        dest: target directory for the clone
        tracker: "github", "jira", "bitbucket", "jira/bitbucket", or "" (auto-detect)

    Returns the dest Path on success.
    Raises on clone failure (callers should catch and handle).
    """
    if not tracker:
        tracker = (config.get("DEFAULT_TRACKER") or "").lower().strip()

    http_token, http_username, ssh_key = resolve_clone_auth(config, tracker)

    if tracker in ("jira", "bitbucket", "jira/bitbucket"):
        workspace = config.get("BITBUCKET_WORKSPACE", "")
        repo_name = config.get("BITBUCKET_REPO", "")
        if not workspace or not repo_name:
            raise ValueError("BITBUCKET_WORKSPACE and BITBUCKET_REPO must be set")
        if http_token:
            clone_url = detect_bitbucket_url(workspace, repo_name, use_ssh=False)
            print(f"[clone] cloning {workspace}/{repo_name} via HTTPS", flush=True)
            return clone_repo(clone_url, dest, http_token=http_token, http_username=http_username)
        else:
            clone_url = detect_bitbucket_url(workspace, repo_name, use_ssh=True)
            print(f"[clone] cloning {workspace}/{repo_name} via SSH", flush=True)
            return clone_repo(clone_url, dest, ssh_key=ssh_key)
    else:
        org = config.get("GH_ORG", "")
        repo_name = config.get("GH_REPO", "")
        if not org or not repo_name:
            raise ValueError("GH_ORG and GH_REPO must be set")
        use_ssh = not http_token or config.get("USE_SSH", "0") == "1"
        if http_token and not use_ssh:
            clone_url = detect_repo_url(org, repo_name, use_ssh=False)
            print(f"[clone] cloning {org}/{repo_name} via HTTPS token", flush=True)
            return clone_repo(clone_url, dest, http_token=http_token, http_username=http_username)
        else:
            clone_url = detect_repo_url(org, repo_name, use_ssh=True)
            print(f"[clone] cloning {org}/{repo_name} via SSH", flush=True)
            return clone_repo(clone_url, dest, ssh_key=ssh_key)


def detect_repo_url(org: str, repo: str, use_ssh: bool = True) -> str:
    """Build the git clone URL."""
    if use_ssh:
        return f"git@github.com:{org}/{repo}.git"
    return f"https://github.com/{org}/{repo}.git"


def detect_bitbucket_url(workspace: str, repo: str, use_ssh: bool = True) -> str:
    """Build the BitBucket clone URL."""
    if use_ssh:
        return f"git@bitbucket.org:{workspace}/{repo}.git"
    return f"https://bitbucket.org/{workspace}/{repo}.git"


# Patterns for Bitbucket and GitHub web browse URLs.
_BB_WEB_RE = re.compile(
    r"https?://bitbucket\.org/([^/]+)/([^/]+)/src/([^/]+)(/.+)?"
)
_GH_WEB_RE = re.compile(
    r"https?://github\.com/([^/]+)/([^/]+)/(?:tree|blob)/([^/]+)(/.+)?"
)


def normalize_repo_web_url(url: str) -> dict:
    """Convert a Bitbucket/GitHub web browse URL to a git clone URL dict.

    Returns a dict with ``url`` (git clone URL), and optionally ``branch``
    and ``skills_dir`` when they are encoded in the web URL.

    Examples::

        https://bitbucket.org/org/repo/src/dev/
          → {"url": "https://bitbucket.org/org/repo.git", "branch": "dev"}

        https://github.com/org/repo/tree/main/.claude/skills
          → {"url": "https://github.com/org/repo.git", "branch": "main",
             "skills_dir": ".claude/skills"}

        https://bitbucket.org/org/repo.git  (already a git URL)
          → {"url": "https://bitbucket.org/org/repo.git"}
    """
    m = _BB_WEB_RE.match(url)
    if m:
        org, repo, branch, path = m.groups()
        result: dict = {"url": f"https://bitbucket.org/{org}/{repo}.git", "branch": branch}
        if path:
            result["skills_dir"] = path.lstrip("/").rstrip("/")
        return result
    m = _GH_WEB_RE.match(url)
    if m:
        org, repo, branch, path = m.groups()
        result = {"url": f"https://github.com/{org}/{repo}.git", "branch": branch}
        if path:
            result["skills_dir"] = path.lstrip("/").rstrip("/")
        return result
    return {"url": url}


def sparse_clone_repo(
    url: str,
    dest: Path,
    branch: str = "main",
    sparse_dir: str | list[str] = "",
    http_token: str = "",
    http_username: str = "x-token-auth",
    timeout: int = 120,
) -> None:
    """Shallow sparse-clone *url* into *dest*, limiting checkout to *sparse_dir*.

    If *dest* already exists and contains a ``.git`` directory the clone is
    skipped (idempotent).  Raises ``subprocess.CalledProcessError`` on
    failure; the caller is responsible for catching and logging.

    Args:
        url: HTTPS git clone URL (no embedded credentials).
        dest: Local destination path.
        branch: Branch/tag to clone.
        sparse_dir: Repo-relative sub-tree to materialise (e.g. ``.claude/skills``).
                    Empty string → no sparse-checkout filter applied.
        http_token: Auth token embedded in the URL (Atlassian ATATT or GitHub PAT).
        http_username: HTTP basic-auth username (``x-token-auth`` for Atlassian tokens).
        timeout: Per-command timeout in seconds.
    """
    dest = Path(dest)
    if dest.exists() and (dest / ".git").exists():
        return

    clone_url = _embed_credentials(url, http_username, http_token) if http_token else url
    dest.parent.mkdir(parents=True, exist_ok=True)
    env = git_env()

    _run_git(
        ["git", "clone", "--depth", "1", "--filter=blob:none",
         "--sparse", "--branch", branch, clone_url, str(dest)],
        env=env, timeout=timeout,
    )

    if sparse_dir:
        dirs = [sparse_dir] if isinstance(sparse_dir, str) else list(sparse_dir)
        _run_git(
            ["git", "-C", str(dest), "sparse-checkout", "set", *dirs],
            env=env, timeout=timeout,
        )
