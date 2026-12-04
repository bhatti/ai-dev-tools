"""Run bookkeeping shared by the QA flows: one output directory per run, rotated, locked, with ``failure.json`` on abort.

  begin    take the directory: the previous run's files move into ``previous/`` (one generation is kept), and a ``.lock``
           file stops a second run from using the same directory while this one is active (exit 3 with a clear message).
           A directory ``prepare`` just filled is kept, not rotated away.
  end      release the lock after a run that finished.
  fail     write ``failure.json`` (``reason``, ``failedAt``) and release the lock: any aborted run says why.
  prepare  ``begin``, then gather the PR/issue context into ``<out-dir>/pr-context.json`` and nothing else (no tests run).
           A failure ends in ``failure.json``; success leaves the directory for the next ``begin`` to reuse.

A run is many separate commands, so the lock records a start time instead of a pid: one older than ``--lock-ttl`` is a
crashed run's leftover and is replaced; ``end`` and ``fail`` always remove it.

Usage:
    python3 -m scripts.qa.run_common begin --out-dir qa-out
    python3 -m scripts.qa.run_common end --out-dir qa-out
    python3 -m scripts.qa.run_common fail --out-dir qa-out --reason "baseline never became ready"
    python3 -m scripts.qa.run_common prepare <pr-url|issue-key> --out-dir qa-out
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from scripts.common import pr_context
from scripts.common.exit_codes import EXIT_BLOCKED

LOCK, PREPARED, PREVIOUS, FAILURE = ".lock", ".prepared", "previous", "failure.json"
LOCK_TTL = 4 * 3600  # seconds a run may hold the directory before its lock counts as a crashed run's leftover


class RunLocked(RuntimeError):
    """Another run holds the output directory."""


def _acquire(out: Path, ttl: float) -> None:
    lock = out / LOCK
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                held = json.loads(lock.read_text(encoding="utf-8")).get("startedAt", 0)
            except (OSError, ValueError):
                held = 0
            if time.time() - held < ttl:
                raise RunLocked(f"another QA run holds {out} (lock {lock}, started {datetime.fromtimestamp(held, timezone.utc):%Y-%m-%dT%H:%M:%SZ}); "
                                f"wait for it, use another --out-dir, or delete the lock if that run is dead") from None
            lock.unlink(missing_ok=True)  # a crashed run's leftover
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "startedAt": time.time()}, f)
        return
    raise RunLocked(f"could not take the lock {lock}")


def _rotate(out: Path) -> None:
    """Move everything the previous run left into ``previous/`` (replacing the generation before it)."""
    old = [e for e in out.iterdir() if e.name not in (LOCK, PREVIOUS)]
    if not old:
        return
    shutil.rmtree(out / PREVIOUS, ignore_errors=True)
    (out / PREVIOUS).mkdir()
    for e in old:
        shutil.move(str(e), out / PREVIOUS / e.name)


def begin(out_dir: str | Path, ttl: float = LOCK_TTL) -> None:
    """Lock the directory and give the run an empty one (unless ``prepare`` filled it)."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    _acquire(out, ttl)
    if (out / PREPARED).exists():
        (out / PREPARED).unlink()
    else:
        _rotate(out)


def end(out_dir: str | Path) -> None:
    """Release the lock."""
    (Path(out_dir) / LOCK).unlink(missing_ok=True)


def fail(out_dir: str | Path, reason: str) -> None:
    """Record why the run aborted, then release the lock."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / FAILURE).write_text(json.dumps({"schemaVersion": 1, "reason": reason, "failedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}, indent=2), encoding="utf-8")
    end(out)


def prepare(ref: str, out_dir: str | Path, ttl: float = LOCK_TTL) -> int:
    """Gather the PR/issue context into ``<out-dir>/pr-context.json``; no environment is started, no test runs."""
    out = Path(out_dir)
    begin(out, ttl)
    code = pr_context.main([ref, "--out", str(out / "pr-context.json"), "--diff-dir", str(out)])
    if code:
        fail(out, f"could not gather the context for {ref} (pr_context exit {code})")
        return code
    (out / PREPARED).write_text("", encoding="utf-8")
    end(out)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="action", required=True)
    for name in ("begin", "end", "fail", "prepare"):
        sp = sub.add_parser(name)
        sp.add_argument("--out-dir", default="qa-out")
        if name in ("begin", "prepare"):
            sp.add_argument("--lock-ttl", type=float, default=LOCK_TTL, help="seconds after which a held lock is treated as a crashed run's leftover")
    sub.choices["fail"].add_argument("--reason", required=True)
    sub.choices["prepare"].add_argument("ref")
    a = p.parse_args(argv)
    try:
        if a.action == "begin":
            begin(a.out_dir, a.lock_ttl)
        elif a.action == "end":
            end(a.out_dir)
        elif a.action == "fail":
            fail(a.out_dir, a.reason)
        else:
            return prepare(a.ref, a.out_dir, a.lock_ttl)
    except RunLocked as e:
        print(json.dumps({"error": str(e)}))
        return EXIT_BLOCKED
    return 0


if __name__ == "__main__":
    sys.exit(main())
