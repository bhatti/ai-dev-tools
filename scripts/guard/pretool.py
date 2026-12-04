# SPDX-License-Identifier: LGPL-2.1-or-later
"""PreToolUse guard rail: stop an autonomous agent from destructive or out-of-scope actions.

Claude Code runs this module as a PreToolUse hook. It reads the hook JSON from stdin
(``{"tool_name", "tool_input", "cwd"}``), loads ``<cwd>/.ygs/guard.json`` (built-in defaults when
absent) and exits 0 to allow, or exits 2 with a one-line reason on stderr to block. Anything it
cannot understand (malformed hook JSON, a malformed policy, an unparseable command) blocks.

Only the argv of commands that would actually run is judged: a quoted argument to echo, grep or
``git commit -m`` is data, not a command. Compound commands (``&&``, ``;``, ``|``, newlines,
``( )``), ``$( )``/backtick substitutions, ``bash -c`` and ``eval`` are each analysed. Heredoc
bodies are data too, except that a SQL client anywhere in the command makes the whole text subject
to the SQL rule.

Policy (``.ygs/guard.json``, edited only by a human; the agent's own Edit/Write of it is blocked):
  deny_commands  regexes searched in the raw Bash command, added to the built-in rules
  frozen_paths   globs relative to cwd; writes (file tools, redirections, sed -i, rm, mv, cp, tee)
                 to a match, or anything beneath a matched directory, are blocked
  allowed_paths  when present, Write/Edit outside these globs is blocked (absolute globs allowed)
  allow_rules    built-in rule names to switch off

Policy source: when the env var YGS_GUARD_POLICY names a file it is the ONLY policy (missing or
malformed blocks) and the repo's own ``.ygs/guard.json`` is ignored entirely. A pod runs on a
cloned, attacker-influenced checkout, so its policy must live outside the repo. Both policy files
and ``~/.claude/settings.json`` (the hook config) are never writable by the agent.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Iterable, Optional, TextIO

POLICY_FILE = ".ygs/guard.json"
HOOK_COMMAND = "python3 -m scripts.guard.pretool"
MATCHER = "Bash|Edit|Write|MultiEdit|NotebookEdit"
EXIT_BLOCK = 2
HOOK_SETTINGS_FILE = "~/.claude/settings.json"
POLICY_ENV = "YGS_GUARD_POLICY"

# Built-in rules a human may switch off through allow_rules. "guard-policy" never can be.
OVERRIDABLE = frozenset({
    "git-push-force", "git-reset-hard", "git-clean", "git-discard-tree", "rm-dangerous",
    "sql-destructive", "chmod-777", "pipe-to-shell", "block-device", "protected-file",
    "outside-cwd", "unparseable",
})
POLICY_KEYS = ("deny_commands", "frozen_paths", "allowed_paths", "allow_rules")

FILE_TOOLS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path",
              "NotebookEdit": "notebook_path"}
SCRATCH_DIRS = ("/tmp", "/var/tmp")

SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
WRAPPERS = {"sudo", "doas", "env", "command", "nohup", "time", "exec", "nice"}
SQL_CLIENTS = {"psql", "pgcli", "mysql", "mycli", "mariadb", "sqlite3", "sqlcmd", "usql", "duckdb",
               "snowsql", "clickhouse-client", "cockroach"}
SQL_DESTRUCTIVE = re.compile(r"\b(?:DROP\s+(?:TABLE|DATABASE)|TRUNCATE\s+\w)", re.IGNORECASE)
BLOCK_DEVICE = re.compile(r"^/dev/(?:sd|hd|vd|xvd|nvme|disk|mmcblk|loop|md|dm-|mapper/)")
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?\n[ \t]*\2[ \t]*(?=\n|$)", re.DOTALL)

SAFE_ENV_SUFFIXES = {"example", "sample", "template", "dist"}
SECRET_NAMES = (".env*", "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "*.pem", "*.key", "*.p12",
                "*.pfx", "*.keystore", ".netrc", "credentials", "credentials.json", "secrets.*",
                "*.secret", "*.secrets")
PROTECTED_DIRS = {".git", ".aws", ".ssh"}
CHMOD_WIDE_OPEN = {"777", "0777", "a+rwx", "ugo+rwx"}


class GuardError(Exception):
    """The guard cannot reach a trustworthy verdict; the tool call is blocked."""


class PolicyError(GuardError):
    """``.ygs/guard.json`` is unreadable or invalid."""


class MalformedInput(GuardError):
    """The hook JSON is not what Claude Code sends."""


class Blocked(Exception):
    """Internal: a rule matched. Carries the rule name and what triggered it."""

    def __init__(self, rule: str, detail: str):
        super().__init__(rule, detail)
        self.rule, self.detail = rule, detail


@dataclass(frozen=True)
class Policy:
    """The parsed ``.ygs/guard.json`` (all-empty defaults when the file is absent)."""

    deny_commands: tuple[re.Pattern, ...] = ()
    frozen_paths: tuple[str, ...] = ()
    allowed_paths: Optional[tuple[str, ...]] = None
    allow_rules: frozenset[str] = frozenset()
    source: str = POLICY_FILE  # where the rules came from, shown in messages and write-protected


def _str_list(raw: dict, key: str) -> Optional[list[str]]:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise PolicyError(f"'{key}' must be a list of strings")
    return value


def load_policy(cwd: str | Path, trusted: str | Path | None = None) -> Policy:
    """Load the policy; anything invalid raises PolicyError.

    With ``trusted`` (the YGS_GUARD_POLICY file) that file is the only source and must exist.
    Otherwise ``<cwd>/.ygs/guard.json`` is used, and an absent file means defaults.
    """
    path = Path(trusted) if trusted else Path(cwd) / POLICY_FILE
    if not trusted and not path.exists():
        return Policy()
    try:
        return _parse(path, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise PolicyError(f"invalid policy {path}: cannot read: {exc}") from exc
    except PolicyError as exc:
        raise PolicyError(f"invalid policy {path}: {exc}") from exc


def _parse(path: Path, raw: object) -> Policy:
    if not isinstance(raw, dict):
        raise PolicyError("top level must be an object")
    unknown = sorted(set(raw) - set(POLICY_KEYS))
    if unknown:
        raise PolicyError(f"unknown keys {unknown} (allowed: {list(POLICY_KEYS)})")
    patterns = []
    for rx in _str_list(raw, "deny_commands") or []:
        try:
            patterns.append(re.compile(rx))
        except re.error as exc:
            raise PolicyError(f"bad deny_commands regex {rx!r}: {exc}") from exc
    allow_rules = _str_list(raw, "allow_rules") or []
    bad = sorted(set(allow_rules) - OVERRIDABLE)
    if bad:
        raise PolicyError(f"allow_rules names unknown or non-overridable rules {bad}")
    allowed = _str_list(raw, "allowed_paths")
    return Policy(tuple(patterns), tuple(_str_list(raw, "frozen_paths") or ()),
                  None if allowed is None else tuple(allowed), frozenset(allow_rules), str(path))


# --- paths -----------------------------------------------------------------------------------


def _matches(path: str, pattern: str) -> bool:
    """fnmatch semantics; a match on a directory covers everything beneath it."""
    pat = pattern[2:] if pattern.startswith("./") else pattern
    pat = pat.rstrip("/")
    candidates = [pat] + ([pat[3:]] if pat.startswith("**/") else [])
    parts = path.split("/")
    prefixes = [p for p in ("/".join(parts[:k]) for k in range(1, len(parts) + 1)) if p]
    return any(fnmatchcase(prefix, c) for prefix in prefixes for c in candidates)


class _Scope:
    """Resolves paths against cwd and applies the file rules."""

    def __init__(self, cwd: str, policy: Policy):
        self.cwd = os.path.realpath(cwd)
        self.policy = policy
        self.locked = {os.path.join(self.cwd, POLICY_FILE),
                       os.path.realpath(os.path.join(self.cwd, policy.source)),
                       os.path.realpath(os.path.expanduser(HOOK_SETTINGS_FILE))}

    def resolve(self, path: str) -> tuple[str, Optional[str]]:
        """Return (absolute real path, path relative to cwd or None when outside)."""
        absolute = os.path.realpath(os.path.normpath(os.path.join(self.cwd, os.path.expanduser(path))))
        if absolute == self.cwd:
            return absolute, "."
        if absolute.startswith(self.cwd + os.sep):
            return absolute, absolute[len(self.cwd) + 1:]
        return absolute, None

    def _any(self, patterns: Iterable[str], absolute: str, rel: Optional[str]) -> bool:
        for p in patterns:
            target = absolute if p.startswith("/") else rel
            if target is not None and _matches(target, p):
                return True
        return False

    def check_write(self, path: str) -> None:
        """Rules every write obeys, whatever tool performs it."""
        absolute, rel = self.resolve(path)
        if absolute in self.locked:
            raise Blocked("guard-policy", f"{absolute} is guard configuration and only a human edits it")
        shown = rel if rel is not None else absolute
        parts = shown.split("/")
        name = parts[-1]
        if (PROTECTED_DIRS & set(parts) or any(fnmatchcase(name, p) for p in SECRET_NAMES)) \
                and not (name.startswith(".env") and name.rsplit(".", 1)[-1] in SAFE_ENV_SUFFIXES):
            raise Blocked("protected-file", f"{shown} is VCS metadata or a secret")
        if self._any(self.policy.frozen_paths, absolute, rel):
            raise Blocked("frozen-path", f"{shown} is frozen")

    def check_scope(self, path: str) -> None:
        """Extra rules for the Write/Edit file tools: stay inside cwd (or /tmp, or allowed_paths)."""
        absolute, rel = self.resolve(path)
        allowed = self.policy.allowed_paths
        if rel is None:
            scratch = any(absolute.startswith(os.path.realpath(d) + os.sep) for d in SCRATCH_DIRS)
            if not scratch and not (allowed and self._any(allowed, absolute, None)):
                raise Blocked("outside-cwd", f"{absolute} is outside the working directory")
        elif allowed is not None and not self._any(allowed, absolute, rel):
            raise Blocked("not-allowed-path", f"{rel} is not under allowed_paths")


# --- shell analysis --------------------------------------------------------------------------


def _matching_paren(text: str, start: int) -> int:
    """Index of the ')' closing the '(' at text[start]; quote and escape aware."""
    depth, quote, i = 0, None, start
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'":
            i += 1
        elif quote:
            quote = None if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("unterminated command substitution")


def _scan(text: str) -> tuple[str, list[str]]:
    """Split out $( ) / backtick bodies (they run even inside double quotes) and turn unquoted
    newlines into ';'. Returns (outer text with bodies replaced by '_', bodies)."""
    out, subs, quote, i = [], [], None, 0
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'":
            out.append(text[i:i + 2])
            i += 2
            continue
        if quote == "'":
            quote = None if c == "'" else quote
        elif c in "'\"" and quote in (None, c):
            quote = None if quote else c
        elif c == "\n" and quote is None:
            c = " ; "
        elif c == "$" and text[i + 1:i + 2] == "(":
            end = _matching_paren(text, i + 1)
            subs.append(text[i + 2:end])
            out.append("_")
            i = end + 1
            continue
        elif c == "`":
            end = text.find("`", i + 1)
            if end < 0:
                raise ValueError("unterminated backtick")
            subs.append(text[i + 1:end])
            out.append("_")
            i = end + 1
            continue
        out.append(c)
        i += 1
    return "".join(out), subs


@dataclass
class _Segment:
    words: list[str]
    writes: list[str]  # redirection targets
    sep: str  # operator that preceded this segment ("" for the first)


def _segments(text: str) -> list[_Segment]:
    lex = shlex.shlex(text, posix=True, punctuation_chars=True)
    lex.whitespace, lex.whitespace_split = " \t\r", True
    tokens = list(lex)
    segs = [_Segment([], [], "")]
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if set(tok) <= set("<>&|"):  # redirection (before separators: '>|' and '&>' mix both)
            if "<" in tok or ">" in tok:
                target = tokens[i + 1] if i + 1 < len(tokens) else ""
                dup = tok.endswith("&") and (target.isdigit() or target == "-")
                if ">" in tok and target and not dup:
                    segs[-1].writes.append(target)
                i += 2
                continue
        if set(tok) <= set(";&|()"):
            segs.append(_Segment([], [], tok))
        else:
            segs[-1].words.append(tok)
        i += 1
    return [s for s in segs if s.words or s.writes]


def _command(words: list[str]) -> tuple[str, list[str]]:
    """Strip env assignments and wrappers (sudo, env...) -> (command basename, its args)."""
    i, wrapped = 0, False
    while i < len(words):
        w = words[i]
        if re.match(r"^\w+=", w) or (wrapped and w.startswith("-")):
            i += 1
        elif os.path.basename(w) in WRAPPERS:
            wrapped = True
            i += 1
        else:
            break
    return (os.path.basename(words[i]), words[i + 1:]) if i < len(words) else ("", [])


def _short(arg: str) -> str:
    """Letters of a short-option cluster ('-fd' -> 'fd'); '' for anything else."""
    return arg[1:] if arg.startswith("-") and not arg.startswith("--") and len(arg) > 1 else ""


def _positionals(args: list[str]) -> list[str]:
    out, literal = [], False
    for a in args:
        if literal or not a.startswith("-"):
            out.append(a)
        elif a == "--":
            literal = True
    return out


def _check_git(args: list[str]) -> None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c") else 1
    if i >= len(args):
        return
    sub, rest = args[i], args[i + 1:]
    force = any(a == "--force" or "f" in _short(a) for a in rest)
    if sub == "push" and (force or any(a.startswith("+") and len(a) > 1 for a in rest)):
        raise Blocked("git-push-force", "force push (use --force-with-lease)")
    if sub == "reset" and "--hard" in rest:
        raise Blocked("git-reset-hard", "git reset --hard discards work")
    if sub == "clean" and force and not any(a == "--dry-run" or "n" in _short(a) for a in rest):
        raise Blocked("git-clean", "git clean with force deletes untracked files")
    if sub in ("checkout", "restore") and {".", ":/"} & set(_positionals(rest)):
        unstage_only = sub == "restore" and any(a in ("--staged", "-S") for a in rest) \
            and not any(a in ("--worktree", "-W") for a in rest)
        if not unstage_only:
            raise Blocked("git-discard-tree", f"git {sub} on the whole tree discards changes")


def _recursive(args: list[str]) -> bool:
    return any(a == "--recursive" or {"r", "R"} & set(_short(a)) for a in args)


def _dangerous_rm_target(target: str) -> bool:
    t = target.rstrip("/") or "/"
    parts = t.split("/")
    roots = {"", ".", "~", "$HOME", "${HOME}"}
    return (t in {"/", "~", "$HOME", "${HOME}", "*", ".", ".."} or ".." in parts
            or (parts[-1] == "*" and "/".join(parts[:-1]) in roots)
            or (t.startswith("/") and len([p for p in parts if p]) <= 1))


def _written_paths(cmd: str, args: list[str]) -> list[str]:
    pos = _positionals(args)
    if cmd in ("rm", "mv", "tee", "truncate"):
        return pos
    if cmd in ("cp", "install"):
        return pos[-1:]
    if cmd == "sed" and any(a == "--in-place" or a.startswith(("--in-place=", "-i")) for a in args):
        return pos
    if cmd == "dd":
        return [a[3:] for a in args if a.startswith("of=")]
    return []


def _check_command(cmd: str, args: list[str], seg: _Segment, prev_cmd: str, scope: _Scope) -> None:
    if cmd == "git":
        _check_git(args)
    elif cmd == "rm":
        if "--no-preserve-root" in args or (_recursive(args) and any(map(_dangerous_rm_target, _positionals(args)))):
            raise Blocked("rm-dangerous", "recursive rm of a root, home, wildcard or parent path")
    elif cmd == "chmod" and _recursive(args) and CHMOD_WIDE_OPEN & set(_positionals(args)):
        raise Blocked("chmod-777", "recursive world-writable chmod")
    elif cmd.startswith("mkfs"):
        raise Blocked("block-device", "mkfs formats a device")
    elif cmd in SHELLS and seg.sep in ("|", "|&") and prev_cmd in ("curl", "wget") and "-c" not in args:
        raise Blocked("pipe-to-shell", "downloaded script piped into a shell")
    for target in _written_paths(cmd, args):
        if BLOCK_DEVICE.match(target):
            raise Blocked("block-device", f"write to {target}")
        scope.check_write(target)


def _analyze(text: str, scope: _Scope) -> None:
    try:
        outer, subs = _scan(HEREDOC.sub(r"\3", text))
        segments = _segments(outer)
    except ValueError as exc:
        raise Blocked("unparseable", f"cannot parse command safely ({exc})") from exc
    for sub in subs:
        _analyze(sub, scope)
    prev_cmd, sql_client = "", False
    for seg in segments:
        for target in seg.writes:
            if BLOCK_DEVICE.match(target):
                raise Blocked("block-device", f"write to {target}")
            scope.check_write(target)
        cmd, args = _command(seg.words)
        sql_client = sql_client or cmd in SQL_CLIENTS
        _check_command(cmd, args, seg, prev_cmd, scope)
        if cmd in SHELLS:
            flags = [i for i, a in enumerate(args) if "c" in _short(a)]
            if flags and flags[0] + 1 < len(args):
                _analyze(args[flags[0] + 1], scope)
        elif cmd == "eval":
            _analyze(" ".join(args), scope)
        prev_cmd = cmd
    if sql_client and SQL_DESTRUCTIVE.search(text):
        raise Blocked("sql-destructive", "DROP TABLE/DATABASE or TRUNCATE sent to a SQL client")


# --- entry points ----------------------------------------------------------------------------


def _verdict(tool_name: str, tool_input: dict, scope: _Scope) -> None:
    if tool_name == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str):
            raise MalformedInput("Bash tool_input.command must be a string")
        for rx in scope.policy.deny_commands:
            if rx.search(command):
                raise Blocked("deny-commands", f"matches policy regex {rx.pattern!r}")
        _analyze(command, scope)
    elif tool_name in FILE_TOOLS:
        path = tool_input.get(FILE_TOOLS[tool_name])
        if not isinstance(path, str) or not path:
            raise MalformedInput(f"{tool_name} tool_input.{FILE_TOOLS[tool_name]} must be a non-empty string")
        scope.check_write(path)
        scope.check_scope(path)


def check(tool_name: str, tool_input: dict, cwd: str, policy: Policy) -> Optional[str]:
    """Return the one-line block message for this tool call, or None to allow it."""
    try:
        _verdict(tool_name, tool_input, _Scope(cwd, policy))
    except Blocked as hit:
        if hit.rule in policy.allow_rules:
            return None
        detail = " ".join(hit.detail.split())[:100]
        fix = (f'add "{hit.rule}" to allow_rules' if hit.rule in OVERRIDABLE
               else "edit the matching entry")
        return (f"guard: blocked [{hit.rule}] {detail}. Only a human can override: {fix} in "
                f"{policy.source} (the agent cannot edit it).")
    return None


def hook_settings(command: str) -> dict:
    """The settings.json ``hooks`` snippet that runs ``command`` before every guarded tool."""
    return {"hooks": {"PreToolUse": [{"matcher": MATCHER,
                                      "hooks": [{"type": "command", "command": command}]}]}}


def _read_event(stdin: TextIO) -> tuple[str, dict, str]:
    try:
        event = json.load(stdin)
    except ValueError as exc:
        raise MalformedInput(str(exc)) from exc
    if not isinstance(event, dict) or not isinstance(event.get("tool_name"), str) \
            or not isinstance(event.get("tool_input"), dict):
        raise MalformedInput("expected an object with string tool_name and object tool_input")
    cwd = event.get("cwd") or os.getcwd()
    if not isinstance(cwd, str):
        raise MalformedInput("cwd must be a string")
    return event["tool_name"], event["tool_input"], cwd


def main(argv: Optional[list[str]] = None, stdin: Optional[TextIO] = None) -> int:
    """Hook entry point: 0 allows, 2 blocks with the reason on stderr."""
    argv = sys.argv[1:] if argv is None else argv
    if "--print-settings" in argv:
        print(json.dumps(hook_settings(HOOK_COMMAND), indent=2))
        return 0
    try:
        tool_name, tool_input, cwd = _read_event(stdin or sys.stdin)
        policy = load_policy(cwd, os.environ.get(POLICY_ENV))
        message = check(tool_name, tool_input, cwd, policy)
    except MalformedInput as exc:
        message = f"guard: malformed hook input: {exc}"
    except PolicyError as exc:
        message = f"guard: {exc}; a human must fix it"
    if message:
        print(message, file=sys.stderr)
        return EXIT_BLOCK
    return 0


if __name__ == "__main__":
    sys.exit(main())
