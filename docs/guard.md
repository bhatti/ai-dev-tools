# Guard rail: `scripts/guard`, tooling behind `ygs-guard`

Purpose: a Claude Code PreToolUse hook that blocks destructive or out-of-scope actions by an autonomous agent. The skill
`ygs-guard` (you-got-skills) explains when to use it; this is the deterministic enforcement. Related: [architecture](architecture.md),
[configuration](configuration.md).

## Behaviour

`python3 -m scripts.guard.pretool` reads the hook JSON from stdin (`tool_name`, `tool_input`, `cwd`), loads `<cwd>/.ygs/guard.json`
(built-in defaults when absent) and exits `0` (allow) or `2` (block, one-line reason on stderr, shown to the model). Malformed hook
JSON, a malformed policy, or a command it cannot parse always blocks.

Built-in rules (names are what a block message shows): `git-push-force` (not `--force-with-lease`), `git-reset-hard`, `git-clean`
(force without dry run), `git-discard-tree` (`checkout .`, `restore .`), `rm-dangerous` (recursive rm of `/`, `~`, `$HOME`, `*`, `.`, `..`,
any `..` path, a top-level absolute dir), `sql-destructive` (DROP TABLE/DATABASE, TRUNCATE sent to a SQL client), `chmod-777`,
`pipe-to-shell` (curl/wget into a shell), `block-device` (mkfs, writes to `/dev/sd*` and friends), `protected-file` (`.git/`, `.env*` except
`.env.example`-style files, ssh keys, `*.pem`, `*.key`, secrets files), `outside-cwd` (Write/Edit outside cwd, unless under `/tmp` or `allowed_paths`),
and `guard-policy` (any write to `.ygs/guard.json`, never overridable).

Judgement calls: only the argv of commands that would run counts, so `echo 'git push -f' > notes.txt` and `git commit -m "explain rm -rf /"` are
allowed; `$( )`, backticks, `bash -c`, `eval`, `sudo`/`env` prefixes and every segment of `&&`/`;`/`|`/newline are each checked. The SQL rule
applies only when a SQL client (psql, mysql, sqlite3...) is in the command. Reads (`cat .env`) are never blocked; the rules guard writes.
Not covered: heredoc bodies fed to a shell, `bash <(curl ...)`, writes through interpreters (`python -c`). The hook is a guard rail, not a sandbox.

## Policy `.ygs/guard.json` (human-edited)

```json
{
  "deny_commands": ["\\bterraform\\s+destroy\\b"],
  "frozen_paths": ["vendor", "migrations/*.sql"],
  "allowed_paths": ["src", "tests/**"],
  "allow_rules": ["git-clean"]
}
```

`deny_commands` regexes are searched in the raw command and add to the built-ins. `frozen_paths` globs (relative to cwd, fnmatch; a matched
directory covers everything beneath it) block writes by file tools, redirections, `sed -i`, `rm`, `mv`, `cp` (destination), `tee`.
`allowed_paths`, when present, limits Write/Edit. `allow_rules` switches off built-ins. Unknown keys and bad values are errors, not ignored.

## Policy source order and the trusted pod policy

1. `YGS_GUARD_POLICY=<file>`: when set, that file is the only policy. A missing or malformed file blocks every tool call, and the
   repo's `.ygs/guard.json` is ignored entirely (even if malformed).
2. Otherwise `<cwd>/.ygs/guard.json`, then built-in defaults (developer machines).

Why a pod uses (1): the working directory is a cloned PR checkout, so a repo-local policy is attacker-controlled; a PR could ship
`allow_rules` that switch off the built-ins. The pod policy is written next to settings.json (`~/.claude/ygs-guard.json`) by
`_apply_guard_hook` and named in the hook command. The agent cannot rewrite it: Write/Edit and Bash writes to the policy file in use,
`<cwd>/.ygs/guard.json` and `~/.claude/settings.json` (the hook config) are blocked under `guard-policy`.

The pod policy sets `allowed_paths: ["/workspace/**"]`. Skills write only under `/workspace` (the repo at `/workspace/repo`, plus `qa/`,
`reports/`, `logs/`, `skill_result.json`, ticket scratch files) and `/tmp`; both are allowed, so Write/Edit to `/etc`, `/root` or any other
home path is blocked as `outside-cwd`. Caches (`~/.cache`, `~/.npm`) are written by tools, not by the Write/Edit tools, and are not restricted.
Absolute `allowed_paths` globs match absolute paths, inside or outside cwd.

## Installing

`python3 -m scripts.guard.pretool --print-settings` prints the `hooks` snippet to merge into a settings.json. Task pods get it automatically:
`write_bedrock_settings` adds the hook (`cd /app && python3 -m scripts.guard.pretool`, the image WORKDIR) unless the env `YGS_GUARD=0`; only the Bedrock settings path installs it.
`/app` exists only inside task pods, so on any other machine the hook is not installed (it could not start, and would fail every Bash call).
Existing permissions, env and other hooks are kept.

Tests: `tests/test_guard_pretool.py`, `tests/test_claude_runner.py::TestGuardSettings`.
