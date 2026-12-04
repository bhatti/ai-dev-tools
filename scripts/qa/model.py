"""Data contract and bookkeeping shared by the QA tools.

plan.json (written by the agent from the PR + acceptance criteria):
    {"criteria": [{"id": "AC1", "text": "...", "source": "issue:ABC-1|pr_description|inferred"}],
     "summary": {"problem": "what is wrong today", "solution": "what the change does"},          (optional)
     "cases": [{"id": "C1", "ac": ["AC1"], "type": "API|UI|CLI|UNIT|MANUAL", "title": "...",
                "steps": "...", "expected": "...", "mutating": false,
                "look_for": "what a human should see in the screenshot (UI cases)",
                "required": false}],                 required: the PR/issue spells this scenario out; it must execute
     "fixed_patterns": ["regex"]}                    (optional) bug signatures that must NOT appear in the candidate logs

``required`` marks a scenario the PR or issue describes step by step. It is the contract: if it cannot be run (pass or
fail) the report is Blocked rather than quietly verifying a similar, easier scenario.

Optional case fields (Gate 1 plan validity, Gate 2 evidence; see skills/ygs-qa/references/repro.md):
    evidence_apis        endpoints or commands whose output proves the case (API cases must list them)
    expected_http_codes  {"409": 2}: HTTP status -> minimum count in the exchange log (default: every code written in ``expected``)
    required_checkpoints keys that must appear in the recorded evidence of a passing case
    repro_phase          setup | control | upgrade | defect (a bug reproduction; ``defect`` must FAIL on the baseline)
    repro_gating         true on a setup/control case whose failure makes the defect result meaningless
    correct_behavior, defect_behavior, how_to_check   what the repro report shows per case
    from_instructions    true: the user's explicit instructions are the contract; needs ``required`` and an automated type
    covers               line numbers (1-based, non-empty lines) of the ``--instructions`` text this case exercises
    baseline_expect      waiver: a baseline that cannot show the defect is accepted (BASELINE_GAP, a concern)
    branch_expected      what the candidate is expected to do when that differs from ``expected``

results (JSON Lines, one record per check, appended by helpers.sh / ui_runner.py):
    {"case": "C1", "outcome": "pass|fail|blocked|not-run|inconclusive", "message": "...",
     "command": "...", "observed": "...", "screenshot": "", "infra": false}

A case's outcome is the worst of its records: fail > blocked > inconclusive > not-run > pass. A case with no
records is ``not-run``. Executed means pass or fail.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

OUTCOMES = ("pass", "fail", "blocked", "not-run", "inconclusive")
_EVIDENCE_KEYS = ("command", "observed", "screenshot", "evidence")
_SEVERITY = {"fail": 4, "blocked": 3, "inconclusive": 2, "not-run": 1, "pass": 0}
CASE_TYPES = ("API", "UI", "CLI", "UNIT", "MANUAL")
AUTOMATED_TYPES = ("API", "UI", "CLI", "UNIT")
REPRO_PHASES = ("setup", "control", "upgrade", "defect")
_HTTP_CODE = re.compile(r"(?<![\w.-])([1-5]\d\d)(?![\w.-])")
_TEXT_FIELDS = ("baseline_expect", "branch_expected", "correct_behavior", "defect_behavior", "how_to_check")

# What kind of code a change touches, from its paths alone (a heuristic; the plan gate uses it to demand matching cases).
_UI_EXTENSIONS = {".tsx", ".jsx", ".vue", ".svelte", ".html", ".css", ".scss", ".less"}
_UI_DIRS = ("/ui/", "/frontend/", "/web/", "/client/", "/components/", "/pages/", "/views/")
_UI_DIR_LANGUAGES = {".js", ".mjs", ".cjs", ".ts"}  # in a UI directory only browser languages are UI; a Go or Python handler under web/ is backend
_SOURCE_EXTENSIONS = {".py", ".go", ".java", ".kt", ".rb", ".rs", ".cs", ".php", ".js", ".mjs", ".cjs", ".ts", ".c", ".cc", ".cpp", ".scala", ".swift"}
_TEST_PATH = re.compile(r"(^|/)(__tests__|__integration__|tests?|specs?|e2e|testdata|fixtures)/|(^|/)test_[^/]*$|[._-](test|spec)\.[^/.]+$|_test\.[^/.]+$")


def classify_changes(paths: list[str]) -> dict[str, list[str]]:
    """Split changed paths into ``ui`` and ``backend`` source files; tests, docs and configuration are neither."""
    ui, backend = [], []
    for path in paths:
        if _TEST_PATH.search(path):
            continue
        ext = Path(path).suffix.lower()
        if ext in _UI_EXTENSIONS or (ext in _UI_DIR_LANGUAGES and any(d in f"/{path}" for d in _UI_DIRS)):
            ui.append(path)
        elif ext in _SOURCE_EXTENSIONS:
            backend.append(path)
    return {"ui": ui, "backend": backend}


def change_coverage(plan: dict, changed_files: list[str]) -> tuple[list[str], list[str]]:
    """(blockers, gaps) when the plan does not exercise what the change touched: UI code needs a UI case (blocker),
    backend code needs an API, CLI or UNIT case (gap: the path heuristic is weaker there). MANUAL cases never count."""
    types = {c.get("type") for c in plan.get("cases", [])}
    changes = classify_changes(changed_files)
    blockers, gaps = [], []
    if changes["ui"] and "UI" not in types:
        blockers.append(f"the change touches UI code ({len(changes['ui'])} file(s), e.g. {changes['ui'][0]}) but the plan has no automated UI case")
    if changes["backend"] and not types & {"API", "CLI", "UNIT"}:
        gaps.append(f"the change touches backend code ({len(changes['backend'])} file(s), e.g. {changes['backend'][0]}) but the plan has no API, CLI or UNIT case")
    return blockers, gaps


_INCLUDE = re.compile(r"""^\s*(?:source|\.)\s+["']?([^\s"';&|$`()]+)["']?""", re.M)


def read_test_sources(paths: list[str]) -> dict[str, str]:
    """Text of each test file plus the shell scripts it ``source``s (``. file`` too), so a case id defined in a helper is
    traced. Includes resolve relative to the including file, must stay inside the directory of the file named on the
    command line, and are read once (cycles end). Dynamic paths (``$VAR``) are skipped."""
    sources: dict[str, str] = {}
    for top in paths:
        root = Path(top).resolve().parent
        stack = [Path(top)]
        while stack:
            f = stack.pop()
            key = str(f)
            if key in sources:
                continue
            sources[key] = f.read_text(encoding="utf-8")
            if f.suffix != ".sh":
                continue
            for rel in _INCLUDE.findall(sources[key]):
                inc = (f.parent / rel).resolve()
                if inc.is_file() and root in inc.parents:
                    stack.append(inc)
    return sources


def whole_token(word: str) -> re.Pattern:
    """Whole-token matcher: ``C1`` is not found in ``C10`` or ``AC1``."""
    return re.compile(rf"(?<![A-Za-z0-9_.-]){re.escape(word)}(?![A-Za-z0-9_.-])")


def untraced_cases(plan: dict, test_sources: dict[str, str]) -> list[str]:
    """Automated case ids that appear in none of the test files (they would never produce a result). Whole tokens only."""
    return [c["id"] for c in plan.get("cases", []) if c.get("id") and c.get("type") in AUTOMATED_TYPES
            and not any(whole_token(c["id"]).search(text) for text in test_sources.values())]


def expected_http_codes(case: dict) -> dict[str, int]:
    """HTTP status -> minimum number of exchanges a passing API case must show: ``expected_http_codes`` when given,
    else every status code written in ``expected`` (once each)."""
    if isinstance(case.get("expected_http_codes"), dict):
        return {str(k): v for k, v in case["expected_http_codes"].items()}
    if case.get("type") != "API":
        return {}
    return {code: 1 for code in _HTTP_CODE.findall(str(case.get("expected", "")))}


def unasserted_codes(plan: dict, test_sources: dict[str, str]) -> list[str]:
    """``C1: 409`` for each expected HTTP status that no test file naming the case contains (the case could pass without
    ever checking that status). Cases found in no file are reported by ``untraced_cases`` instead."""
    out = []
    for case in plan.get("cases", []):
        cid = case.get("id", "")
        files = [t for t in test_sources.values() if cid and whole_token(cid).search(t)]
        out += [f"{cid}: {code}" for code in expected_http_codes(case) if files and not any(whole_token(code).search(t) for t in files)]
    return out


def instruction_gaps(plan: dict, instructions: list[str]) -> list[str]:
    """Problems with how the plan honours the user's instructions (they are the contract: none may be dropped or weakened)."""
    cases = plan.get("cases", [])
    covered = {n for c in cases for n in c.get("covers", []) if isinstance(n, int)}
    gaps = [f"instruction {n} is not covered by any case (`covers`): {text[:120]}" for n, text in enumerate(instructions, 1) if n not in covered]
    gaps += [f"instruction case {c['id']} must be `required` and automated: the user's instructions are never weakened or left manual"
             for c in cases if c.get("from_instructions") is True and (c.get("required") is not True or c.get("type") not in AUTOMATED_TYPES)]
    return gaps


def pattern_hits(patterns: list[str] | None, text: str) -> list[str]:
    """The ``fixed_patterns`` regexes that match somewhere in ``text``."""
    return [rx for rx in patterns or [] if re.search(rx, text or "", re.M)]


def load_jsonl(path: str | Path) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    records = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue  # a truncated line from a killed process must not hide the other results
        if isinstance(rec, dict) and rec.get("case"):
            rec["outcome"] = rec.get("outcome") if rec.get("outcome") in OUTCOMES else "inconclusive"
            records.append(rec)
    return records


def append_jsonl(path: str | Path, records: list[dict]) -> None:
    """Append records as JSON Lines (the format helpers.sh and ui_runner both write and load_jsonl reads)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def case_outcomes(records: list[dict]) -> dict[str, dict]:
    """Collapse records to one entry per case: worst outcome, joined messages, first failing evidence."""
    out: dict[str, dict] = {}
    for r in records:
        cur = out.setdefault(r["case"], {"outcome": "pass", "infra": False, "messages": [], "evidence": None, "checks": 0})
        cur["checks"] += 1
        if _SEVERITY[r["outcome"]] > _SEVERITY[cur["outcome"]]:
            cur["outcome"] = r["outcome"]
            cur["evidence"] = {k: r.get(k, "") for k in _EVIDENCE_KEYS}
        elif cur["evidence"] is None and r["outcome"] == "pass":
            cur["evidence"] = {k: r.get(k, "") for k in _EVIDENCE_KEYS}
        cur["infra"] = cur["infra"] or (bool(r.get("infra")) and r["outcome"] == "blocked")
        if r.get("message") and r["outcome"] != "pass":
            cur["messages"].append(r["message"])
    for v in out.values():
        v["infra"] = v["infra"] and v["outcome"] == "blocked"  # a case that also failed a check is a failure, not infrastructure
    return out


def validate_plan(plan: dict) -> list[str]:
    """Return human-readable problems; an empty list means the plan is usable."""
    problems: list[str] = []
    criteria = {c.get("id"): c for c in plan.get("criteria", [])}
    if not criteria:
        problems.append("plan has no criteria")
    if None in criteria or "" in criteria:
        problems.append("a criterion is missing its id")
    seen: set[str] = set()
    cases = plan.get("cases", [])
    if not cases:
        problems.append("plan has no test cases")
    for c in cases:
        cid = c.get("id", "")
        if not cid:
            problems.append("a case is missing its id")
        elif cid in seen:
            problems.append(f"duplicate case id {cid}")
        seen.add(cid)
        if c.get("type") not in CASE_TYPES:
            problems.append(f"case {cid}: type must be one of {', '.join(CASE_TYPES)}")
        for ac in c.get("ac", []):
            if ac not in criteria:
                problems.append(f"case {cid} references unknown criterion {ac}")
        if not c.get("expected"):
            problems.append(f"case {cid} has no expected result")
        for flag in ("required", "repro_gating", "from_instructions"):
            if flag in c and not isinstance(c[flag], bool):
                problems.append(f"case {cid}: {flag} must be true or false")
        if "repro_phase" in c and c["repro_phase"] not in REPRO_PHASES:
            problems.append(f"case {cid}: repro_phase must be one of {', '.join(REPRO_PHASES)}")
        if c.get("repro_gating") is True and c.get("repro_phase") in (None, "defect"):
            problems.append(f"case {cid}: repro_gating belongs on a setup, control or upgrade case, not on the defect")
        for key in _TEXT_FIELDS:
            if key in c and not isinstance(c[key], str):
                problems.append(f"case {cid}: {key} must be text")
        for key in ("evidence_apis", "required_checkpoints"):
            if key in c and not (isinstance(c[key], list) and all(isinstance(i, str) and i for i in c[key])):
                problems.append(f"case {cid}: {key} must be a list of non-empty strings")
        if "covers" in c and not (c.get("from_instructions") is True and isinstance(c["covers"], list) and all(isinstance(n, int) and n > 0 for n in c["covers"])):
            problems.append(f"case {cid}: covers must be a list of instruction line numbers and needs from_instructions: true")
        if "expected_http_codes" in c and not (isinstance(c["expected_http_codes"], dict) and all(
                re.fullmatch(r"[1-5]\d\d", str(k)) and isinstance(v, int) and not isinstance(v, bool) and v > 0 for k, v in c["expected_http_codes"].items())):
            problems.append(f"case {cid}: expected_http_codes must map an HTTP status to a positive count")
    if "fixed_patterns" in plan and not (isinstance(plan["fixed_patterns"], list) and all(isinstance(p, str) for p in plan["fixed_patterns"])):
        problems.append("fixed_patterns must be a list of regular expressions")
    for rx in plan.get("fixed_patterns", []) if isinstance(plan.get("fixed_patterns"), list) else []:
        try:
            re.compile(rx)
        except (re.error, TypeError):
            problems.append(f"fixed_patterns: invalid regular expression {rx!r}")
    return problems


def coverage(plan: dict) -> dict:
    """Map each criterion to its cases; list criteria no case covers."""
    by_ac: dict[str, list[str]] = {c["id"]: [] for c in plan.get("criteria", []) if c.get("id")}
    for case in plan.get("cases", []):
        for ac in case.get("ac", []):
            if ac in by_ac and case.get("id"):
                by_ac[ac].append(case["id"])
    return {"by_criterion": by_ac, "uncovered": [ac for ac, cs in by_ac.items() if not cs]}


def repro_plan_gaps(plan: dict) -> list[str]:
    """Blockers for a bug-reproduction plan: it needs a defect case, and each repro case says what correct and defective look like."""
    cases = [c for c in plan.get("cases", []) if c.get("repro_phase")]
    gaps = [] if any(c["repro_phase"] == "defect" for c in cases) else ["a repro plan needs a case with repro_phase: defect"]
    for c in cases:
        gaps += [f"repro case {c.get('id', '?')} has no {key}" for key in ("correct_behavior", "defect_behavior", "how_to_check") if not c.get(key)]
    return gaps


def fitness(plan: dict, env: dict | None = None) -> dict:
    """Pre-run GO / CAUTION / NO-GO with the gaps that justify it (before spending an hour on a run)."""
    gaps: list[str] = []
    blockers: list[str] = []
    problems = validate_plan(plan)
    blockers += problems
    cov = coverage(plan)
    if cov["uncovered"]:
        gaps.append(f"criteria without a test case: {', '.join(cov['uncovered'])}")
    criteria = plan.get("criteria", [])
    if criteria and all(c.get("source") == "inferred" for c in criteria):
        gaps.append("all criteria are inferred (no acceptance criteria found in the PR or linked issues)")
    cases = plan.get("cases", [])
    automatable = [c for c in cases if c.get("type") in ("API", "UI", "CLI", "UNIT")]
    if cases and not automatable:
        blockers.append("no automatable case (everything is MANUAL)")
    needs_env = [c for c in automatable if c.get("type") in ("API", "UI")]
    if needs_env and not (env or {}).get("url"):
        blockers.append("API/UI cases exist but no target URL is configured")
    no_look = [c["id"] for c in cases if c.get("type") == "UI" and c.get("id") and not c.get("look_for")]
    if no_look:
        gaps.append(f"UI case(s) without look_for (what a reviewer should see in the screenshot): {', '.join(no_look)}")
    if sum(1 for c in cases if c.get("mutating")) and not (env or {}).get("allow_mutations"):
        gaps.append("mutating cases will be blocked without --allow-mutations")
    change_blockers, change_gaps = change_coverage(plan, (env or {}).get("changed_files") or [])
    blockers += change_blockers
    gaps += change_gaps
    if (env or {}).get("test_sources") is not None:
        blockers += [f"case {cid} appears in no test file, so it would never run" for cid in untraced_cases(plan, env["test_sources"])]
        blockers += [f"case {item.split(':')[0]} expects HTTP {item.split(': ')[1]} but no test file naming the case asserts it" for item in unasserted_codes(plan, env["test_sources"])]
    summary = plan.get("summary") or {}
    blockers += [f"plan summary has no {part}" for part in ("problem", "solution") if not summary.get(part)]
    blockers += [f"API case {c['id']} has no evidence_apis (the endpoints whose output prove it)" for c in cases if c.get("id") and c.get("type") == "API" and not c.get("evidence_apis")]
    blockers += instruction_gaps(plan, (env or {}).get("instructions") or [])
    if (env or {}).get("mode") == "repro":
        blockers += repro_plan_gaps(plan)
    verdict = "NO-GO" if blockers else ("CAUTION" if gaps else "GO")
    return {"verdict": verdict, "blockers": blockers, "gaps": gaps}


_NO_RESULT = {"outcome": "not-run", "infra": False, "messages": ["no result was recorded for this case"], "evidence": None, "checks": 0}


def split_by_plan(plan: dict, outcomes: dict[str, dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    """(planned, extra): one entry per planned case (``not-run`` when nothing was recorded) and the results for ids
    the plan does not contain (e.g. generated smoke checks). Only planned cases count toward verification."""
    planned = {c["id"]: outcomes.get(c["id"], dict(_NO_RESULT)) for c in plan.get("cases", []) if c.get("id")}
    return planned, {k: v for k, v in outcomes.items() if k not in planned}


def ac_status(criterion_id: str, plan: dict, outcomes: dict[str, dict]) -> str:
    """met | partial | not met | unverifiable for one criterion, from its cases' outcomes."""
    case_ids = [c["id"] for c in plan.get("cases", []) if criterion_id in c.get("ac", [])]
    results = [outcomes[c]["outcome"] for c in case_ids if c in outcomes]
    executed = [r for r in results if r in ("pass", "fail")]
    if not executed:
        return "unverifiable"
    if all(r == "pass" for r in executed) and len(executed) == len(case_ids):
        return "met"
    if all(r == "fail" for r in executed):
        return "not met"
    return "partial"


def summarize(outcomes: dict[str, dict]) -> dict:
    counts = {o: 0 for o in OUTCOMES}
    for v in outcomes.values():
        counts[v["outcome"]] += 1
    executed = counts["pass"] + counts["fail"]
    return {"counts": counts, "executed": executed, "total": len(outcomes),
            "pass_rate": round(counts["pass"] / executed, 4) if executed else None}


def main(argv: list[str] | None = None) -> int:
    """Validate a plan before spending time on a run (Gate 1, also the whole of ``--dry-run``): ``python3 -m scripts.qa.model plan.json [--url U] [--allow-mutations]``."""
    import argparse

    p = argparse.ArgumentParser(description=main.__doc__.splitlines()[0])
    p.add_argument("plan")
    p.add_argument("--url", default="")
    p.add_argument("--allow-mutations", action="store_true")
    p.add_argument("--repro", action="store_true", help="bug reproduction plan: needs a defect case and correct_behavior, defect_behavior, how_to_check on each repro case")
    p.add_argument("--instructions", default="", help="file with the user's explicit instructions; every non-empty line must be covered by a from_instructions case (`covers`)")
    p.add_argument("--pr-context", default="", help="pr-context.json: its changed_files must be exercised by the plan")
    p.add_argument("--tests", nargs="*", default=[], help="test files (api-tests.sh, ui-spec.json): every automated case id must appear in one; .sh files are syntax-checked")
    a = p.parse_args(argv)
    try:
        plan = json.loads(Path(a.plan).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(json.dumps({"error": f"cannot read plan: {e}"}))
        return 2
    env: dict = {"url": a.url, "allow_mutations": a.allow_mutations, "mode": "repro" if a.repro else "verify"}
    try:
        if a.instructions:
            env["instructions"] = [ln.strip() for ln in Path(a.instructions).read_text(encoding="utf-8").splitlines() if ln.strip()]
        if a.pr_context:
            env["changed_files"] = json.loads(Path(a.pr_context).read_text(encoding="utf-8")).get("changed_files") or []
        if a.tests:
            env["test_sources"] = read_test_sources(a.tests)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        print(json.dumps({"error": f"cannot read input: {e}"}))
        return 2
    result = fitness(plan, env)
    for t in a.tests:
        if t.endswith(".sh"):
            check = subprocess.run(["bash", "-n", t], capture_output=True, text=True)
            if check.returncode != 0:
                result["blockers"].append(f"{t} has a shell syntax error: {check.stderr.strip()[:200]}")
                result["verdict"] = "NO-GO"
    result["coverage"] = coverage(plan)
    print(json.dumps(result, indent=2))
    print(f"::add-task-context QA_FITNESS::{result['verdict']}", flush=True)
    return 2 if result["verdict"] == "NO-GO" else 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
