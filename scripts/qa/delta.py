"""Compare baseline and candidate QA runs: per-case delta, new log errors, latency regressions.

Per-case delta (matched by case id):
    pass/pass -> BOTH_PASS        pass/fail -> REGRESSION      fail/pass -> FIXED
    fail/fail -> PRE_EXISTING     only candidate -> NEW        only baseline -> REMOVED
    blocked or infra on either side -> INFRA (never a regression)
    not-run / inconclusive on either side -> INCONCLUSIVE
    baseline fail that is not the product's doing (timeout, connection / 502-504 error, broken harness: see
    verdict.failure_kind) -> INCONCLUSIVE (not FIXED)
Bug reproduction cases (``repro_phase: defect``; the case asserts the correct behavior, so a failure is the bug):
    fail/pass -> FIX_VERIFIED          fail/fail -> FIX_NOT_VERIFIED (still broken on the candidate)
    pass/pass -> UNVERIFIED: the bug never showed on the baseline, so the candidate's pass proves nothing; with a
    ``baseline_expect`` waiver on the case (an accepted baseline gap), or a baseline failure that is not the product's
    doing, and a passing candidate -> BASELINE_GAP (a concern, not a problem)

Run status precedence: BLOCKED (a side executed nothing) > REGRESSION > NEW_FAILURES (a case only the candidate
has, failing) > FIX_NOT_VERIFIED > UNVERIFIED > INCOMPLETE (infra, blocked, inconclusive or removed cases) > BASELINE_GAP
> PRE_EXISTING (fails on both sides) > FIX_VERIFIED > FIXED > CLEAN. CLEAN is therefore impossible when a side executed
nothing or any case could not be compared.

``repro_verdict`` judges a baseline-only run (``--repro``): REPRODUCED, NOT_REPRODUCED or INCONCLUSIVE.

Usage:
    python3 -m scripts.qa.delta --baseline base.jsonl --candidate cand.jsonl \
        [--baseline-log b.log --candidate-log c.log] [--perf-baseline b.json --perf-candidate c.json] [--noise noise.txt] \
        [--plan plan.json] [--strict-repro] [--failure-patterns patterns.json] --out delta.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from scripts.common.text_utils import normalize_log_line
from scripts.qa import evidence, verdict
from scripts.qa.model import _NO_RESULT, case_outcomes, load_jsonl, summarize

PERF_REGRESSION_RATIO = 1.20
_LEVEL_RX = re.compile(r"\b(ERROR|FATAL|CRITICAL|PANIC|EXCEPTION|TRACEBACK|WARN(?:ING)?)\b", re.I)
# Known-harmless access-log lines only; level words like debug/trace are handled by severity detection instead.
_NOISE_DEFAULT = [r"\b(?:GET|HEAD)\s+/\S*(?:health|ready|live|ping)\S*\s", r"favicon\.ico"]
_LOW_LEVEL = re.compile(r"^\W*(?:\S+\s+)?\[?(?:DEBUG|TRACE|INFO)\]?\b", re.I)  # "INFO ...", "2026-01-01T00:00:00Z DEBUG ..."
_ERROR_LEVELS = {"error", "err", "fatal", "critical", "crit", "panic", "severe", "emerg", "alert"}
_INCREASE_FACTOR, _INCREASE_MIN = 3, 5


def classify_case(base: dict | None, cand: dict | None, repro: bool = False, patterns: dict | None = None, waived: bool = False) -> str:
    if base is None and cand is None:
        raise ValueError("both sides missing")
    if base is None:
        return "NEW"
    if cand is None:
        return "REMOVED"
    b, c = base["outcome"], cand["outcome"]
    if "blocked" in (b, c) or base.get("infra") or cand.get("infra"):
        return "INFRA"
    if b in ("not-run", "inconclusive") or c in ("not-run", "inconclusive"):
        return "INCONCLUSIVE"
    # A baseline failure that is not the product's doing says nothing about the candidate: never let it become FIXED.
    # (The candidate side keeps such failures: a timeout there is a regression.)
    gap = "BASELINE_GAP" if repro and waived and c == "pass" else None
    if b == "fail" and any(verdict.failure_kind(m, "baseline", patterns) != "product" for m in base.get("messages", [])):
        return gap or "INCONCLUSIVE"
    if b == "pass" and c == "pass":
        return (gap or "UNVERIFIED") if repro else "BOTH_PASS"
    if b == "pass" and c == "fail":
        return "REGRESSION"
    if b == "fail" and c == "pass":
        return "FIX_VERIFIED" if repro else "FIXED"
    return "FIX_NOT_VERIFIED" if repro else "PRE_EXISTING"


def log_errors(text: str, noise: list[str] | None = None) -> dict[str, dict]:
    """Cluster error/warn lines by normalized form. A JSON ``level`` field outranks keywords in the message."""
    noise_rx = [re.compile(p, re.I) for p in (_NOISE_DEFAULT + (noise or []))]
    clusters: dict[str, dict] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        message, severity = line, None
        if line.startswith("{"):
            try:
                obj = json.loads(line)
                level = str(obj.get("level", obj.get("severity", ""))).lower()
                message = str(obj.get("msg", obj.get("message", line)))
                severity = "error" if level in _ERROR_LEVELS else ("warn" if level.startswith("warn") else None)
            except (json.JSONDecodeError, AttributeError):
                obj = None
        if severity is None and not line.startswith("{") and not _LOW_LEVEL.match(line):
            m = _LEVEL_RX.search(line)
            severity = None if not m else ("warn" if m.group(1).upper().startswith("WARN") else "error")
        if severity is None or any(rx.search(message) for rx in noise_rx):
            continue
        c = clusters.setdefault(normalize_log_line(message if line.startswith("{") else line),
                                {"severity": severity, "count": 0, "sample": line[:240]})
        c["count"] += 1
    return clusters


def error_changes(base_text: str, cand_text: str, noise: list[str] | None = None) -> list[dict]:
    """Candidate error clusters that are new, or that grew by at least 3x (and 5 occurrences) over the baseline."""
    base = log_errors(base_text, noise)
    out = []
    for key, c in log_errors(cand_text, noise).items():
        before = base.get(key, {}).get("count", 0)
        if key not in base:
            out.append({"normalized": key, "kind": "new", "baseline_count": 0, **c})
        elif c["count"] >= max(_INCREASE_MIN, _INCREASE_FACTOR * before):
            out.append({"normalized": key, "kind": "increased", "baseline_count": before, **c})
    return out


def perf_regressions(base: dict[str, float], cand: dict[str, float], ratio: float = PERF_REGRESSION_RATIO) -> list[dict]:
    """p50 latency per endpoint; flags candidates slower than baseline by more than ``ratio``."""
    out = []
    for name, c50 in cand.items():
        b50 = base.get(name)
        if b50 and b50 > 0 and c50 / b50 > ratio:
            out.append({"endpoint": name, "baseline_p50_ms": b50, "candidate_p50_ms": c50, "ratio": round(c50 / b50, 2)})
    return out


def compare(base_records: list[dict], cand_records: list[dict], plan_ids: set[str] | None = None,
            repro_ids: set[str] | None = None, patterns: dict | None = None, waived_ids: set[str] | None = None) -> dict:
    """Per-case delta and run status. With ``plan_ids`` only planned cases count as executed (generated smoke checks do not).
    ``repro_ids``: cases that reproduce a bug; they must fail on the baseline, else they prove nothing (UNVERIFIED).
    ``waived_ids``: repro cases whose baseline gap is accepted (``baseline_expect``): BASELINE_GAP instead."""
    base, cand = case_outcomes(base_records), case_outcomes(cand_records)
    for cid in plan_ids or ():  # a planned case nobody ran is not "fine": it makes the comparison INCOMPLETE
        base.setdefault(cid, {**_NO_RESULT, "messages": ["no result was recorded for this planned case"]})
        cand.setdefault(cid, {**_NO_RESULT, "messages": ["no result was recorded for this planned case"]})
    rows = []
    for cid in sorted(set(base) | set(cand)):
        rows.append({"case": cid, "baseline": (base.get(cid) or {}).get("outcome"), "candidate": (cand.get(cid) or {}).get("outcome"),
                     "delta": classify_case(base.get(cid), cand.get(cid), cid in (repro_ids or ()), patterns, cid in (waived_ids or ())),
                     "baseline_evidence": (base.get(cid) or {}).get("evidence"), "candidate_evidence": (cand.get(cid) or {}).get("evidence"),
                     "messages": (cand.get(cid) or base.get(cid) or {}).get("messages", [])})
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["delta"]] = counts.get(r["delta"], 0) + 1
    scoped = lambda outcomes: {k: v for k, v in outcomes.items() if plan_ids is None or k in plan_ids}
    bs, cs = summarize(scoped(base)), summarize(scoped(cand))
    new_failing = sum(1 for r in rows if r["delta"] == "NEW" and r["candidate"] == "fail")
    incomplete = counts.get("INFRA", 0) + counts.get("INCONCLUSIVE", 0) + counts.get("REMOVED", 0)
    if bs["executed"] == 0 or cs["executed"] == 0:
        status, why = "BLOCKED", "a side executed zero cases" + (" (baseline)" if bs["executed"] == 0 else "") + (" (candidate)" if cs["executed"] == 0 else "")
    elif counts.get("REGRESSION"):
        status, why = "REGRESSION", f"{counts['REGRESSION']} case(s) pass on baseline and fail on candidate"
    elif new_failing:
        status, why = "NEW_FAILURES", f"{new_failing} case(s) exist only on the candidate and fail"
    elif counts.get("FIX_NOT_VERIFIED"):
        status, why = "FIX_NOT_VERIFIED", f"{counts['FIX_NOT_VERIFIED']} repro case(s) fail on the baseline and still fail on the candidate: the fix is not verified"
    elif counts.get("UNVERIFIED"):
        status, why = "UNVERIFIED", f"{counts['UNVERIFIED']} repro case(s) pass on the baseline: the bug was never reproduced, so the candidate's pass proves nothing"
    elif incomplete:
        status, why = "INCOMPLETE", f"{incomplete} case(s) could not be compared (infrastructure, blocked, inconclusive or removed)"
    elif counts.get("BASELINE_GAP"):
        status, why = "BASELINE_GAP", f"{counts['BASELINE_GAP']} repro case(s) could not show the defect on the baseline (accepted gap) and pass on the candidate"
    elif counts.get("PRE_EXISTING"):
        status, why = "PRE_EXISTING", f"{counts['PRE_EXISTING']} case(s) fail on both sides; no regression"
    elif counts.get("FIX_VERIFIED"):
        status, why = "FIX_VERIFIED", f"{counts['FIX_VERIFIED']} repro case(s) reproduce on the baseline and pass on the candidate"
    elif counts.get("FIXED"):
        status, why = "FIXED", f"{counts['FIXED']} case(s) fail on baseline and pass on candidate"
    else:
        status, why = "CLEAN", "every case passes on both sides"
    return {"status": status, "reason": why, "counts": counts, "cases": rows, "baseline_summary": bs, "candidate_summary": cs}


def repro_verdict(plan: dict, records: list[dict]) -> dict:
    """Judge a baseline-only bug reproduction. REPRODUCED only when every gating case passed (with evidence) and every
    defect case failed with evidence; every defect case passing is NOT_REPRODUCED; anything else, including a gating
    case that failed or never ran, is INCONCLUSIVE and never REPRODUCED."""
    outcomes = case_outcomes(records)
    rejected = evidence.unproven(plan, outcomes, records)
    grouped = evidence.by_case(records)
    cases = [c for c in plan.get("cases", []) if c.get("id") and c.get("repro_phase")]
    state = lambda cid: outcomes.get(cid, {}).get("outcome", "not-run")
    defects = [c["id"] for c in cases if c["repro_phase"] == "defect"]
    broken = [f"{c['id']} ({'no evidence captured' if c['id'] in rejected else state(c['id'])})" for c in cases
              if c.get("repro_gating") is True and (state(c["id"]) != "pass" or c["id"] in rejected)]
    open_ = [f"{cid} ({state(cid)})" for cid in defects if state(cid) not in ("pass", "fail")]
    blind = [cid for cid in defects if (state(cid) == "fail" and not evidence.has_proof(grouped.get(cid, []))) or cid in rejected]
    failing = [cid for cid in defects if state(cid) == "fail"]
    if not defects:
        return {"verdict": "INCONCLUSIVE", "reason": "the plan has no defect case (repro_phase: defect)"}
    if broken:
        return {"verdict": "INCONCLUSIVE", "reason": f"gating case(s) did not pass, so the defect result means nothing: {', '.join(broken)}"}
    if open_ or blind:
        return {"verdict": "INCONCLUSIVE", "reason": "defect case(s) without a usable result: " + ", ".join(open_ + [f"{cid} (no evidence captured)" for cid in blind])}
    if len(failing) == len(defects):
        return {"verdict": "REPRODUCED", "reason": f"every gating case passed and the defect shows with evidence: {', '.join(defects)}"}
    if not failing:
        return {"verdict": "NOT_REPRODUCED", "reason": f"the defect case(s) pass: the bug did not show on this baseline: {', '.join(defects)}"}
    return {"verdict": "INCONCLUSIVE", "reason": f"defect cases disagree (failing: {', '.join(failing)})"}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--baseline", required=True)
    p.add_argument("--candidate", required=True)
    p.add_argument("--baseline-log", default="")
    p.add_argument("--candidate-log", default="")
    p.add_argument("--perf-baseline", default="")
    p.add_argument("--perf-candidate", default="")
    p.add_argument("--noise", default="", help="file with extra regexes (one per line) for known-harmless log lines")
    p.add_argument("--plan", default="", help="plan.json: only planned cases count as executed; cases with repro_phase: defect must fail on the baseline")
    p.add_argument("--strict-repro", action="store_true", help="treat every case as a bug reproduction (it must fail on the baseline)")
    p.add_argument("--failure-patterns", default="", help="JSON file overriding the failure-kind regexes (see scripts.qa.verdict)")
    p.add_argument("--out", default="delta.json")
    a = p.parse_args(argv)
    plan_cases = json.loads(Path(a.plan).read_text(encoding="utf-8")).get("cases", []) if a.plan else []
    plan_ids = {c["id"] for c in plan_cases if c.get("id")} if a.plan else None
    base_records, cand_records = load_jsonl(a.baseline), load_jsonl(a.candidate)
    repro_ids = {c["case"] for c in base_records + cand_records} | (plan_ids or set()) if a.strict_repro else {c["id"] for c in plan_cases if c.get("repro_phase") == "defect"}
    waived_ids = {c["id"] for c in plan_cases if c.get("baseline_expect")}
    try:
        patterns = verdict.load_patterns(a.failure_patterns)
    except ValueError as e:
        print(json.dumps({"error": str(e)}))
        return 2
    result = compare(base_records, cand_records, plan_ids, repro_ids, patterns, waived_ids)
    noise = [ln.strip() for ln in Path(a.noise).read_text().splitlines() if ln.strip()] if a.noise else None
    read = lambda f: Path(f).read_text(encoding="utf-8", errors="replace") if f and Path(f).exists() else ""
    result["new_log_errors"] = error_changes(read(a.baseline_log), read(a.candidate_log), noise)
    if a.perf_baseline and a.perf_candidate:
        result["perf_regressions"] = perf_regressions(json.loads(read(a.perf_baseline) or "{}"), json.loads(read(a.perf_candidate) or "{}"))
    Path(a.out).write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"[qa] delta status={result['status']} ({result['reason']}) -> {a.out}", flush=True)
    print(f"::add-task-context QA_DELTA_STATUS::{result['status']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
