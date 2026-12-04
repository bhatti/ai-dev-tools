"""Tests for scripts/qa/report.py."""

from __future__ import annotations

import json

from scripts.qa import delta as dl
from scripts.common.report_bundle import collect_evidence as collect_evidence_for
from scripts.qa import report as rp

PLAN = {
    "criteria": [{"id": "AC1", "text": "The cart rejects an 11th item with HTTP 409", "source": "issue:SHOP-7"},
                 {"id": "AC2", "text": "The UI shows the limit message", "source": "pr_description"}],
    "cases": [{"id": "C1", "title": "11th item", "type": "API", "ac": ["AC1"], "expected": "409"},
              {"id": "C2", "title": "limit banner", "type": "UI", "ac": ["AC2"], "expected": "banner"}],
}


def rec(case, outcome, message="", **kw):
    return {"case": case, "outcome": outcome, "message": message, "command": kw.pop("command", "curl -X GET /x"),
            "observed": kw.pop("observed", "HTTP 409"), "screenshot": kw.pop("screenshot", f"{case}.png"), "infra": kw.pop("infra", False), **kw}


def assess(records, delta=None, env_failures=(), findings=None, plan=PLAN):
    return rp.assess(plan, records, delta, list(env_failures), findings or {})


class TestAssess:
    def test_all_pass_is_ready(self):
        a = assess([rec("C1", "pass"), rec("C2", "pass")])
        assert a["readiness"] == "Ready" and a["ac_status"] == {"AC1": "met", "AC2": "met"}

    def test_zero_executed_is_blocked_never_ready(self):
        a = assess([])
        assert a["readiness"] == "Blocked" and any("no planned case executed" in b for b in a["blockers"])
        a = assess([rec("C1", "blocked", infra=True), rec("C2", "blocked", infra=True)])
        assert a["readiness"] == "Blocked"

    def test_failure_is_not_ready_and_criterion_not_met(self):
        a = assess([rec("C1", "fail", "got 200"), rec("C2", "pass")])
        assert a["readiness"] == "Not ready" and a["ac_status"]["AC1"] == "not met"

    def test_blocked_case_downgrades_to_concerns(self):
        a = assess([rec("C1", "pass"), rec("C2", "blocked", "no browser")])
        assert a["readiness"] == "Ready with concerns" and a["ac_status"]["AC2"] == "unverifiable"
        assert any("blocked" in c for c in a["concerns"])

    def test_uncovered_criterion_is_a_concern(self):
        plan = {**PLAN, "criteria": PLAN["criteria"] + [{"id": "AC3", "text": "x", "source": "issue:SHOP-7"}]}
        a = assess([rec("C1", "pass"), rec("C2", "pass")], plan=plan)
        assert a["readiness"] == "Ready with concerns" and any("AC3" in c for c in a["concerns"])

    def test_inferred_criteria_cap_at_concerns(self):
        plan = {"criteria": [{"id": "AC1", "text": "t", "source": "inferred"}], "cases": [PLAN["cases"][0]]}
        assert assess([rec("C1", "pass")], plan=plan)["readiness"] == "Ready with concerns"

    def test_scope_creep_is_a_concern_not_a_failure(self):
        a = assess([rec("C1", "pass"), rec("C2", "pass")], findings={"scope_creep": [{"behavior": "new export endpoint"}]})
        assert a["readiness"] == "Ready with concerns"

    def test_env_failure_blocks(self):
        a = assess([rec("C1", "pass"), rec("C2", "pass")], env_failures=[{"side": "baseline", "error": "docker daemon unreachable"}])
        assert a["readiness"] == "Blocked" and "baseline environment failed" in a["blockers"][0]

    def test_regression_delta_makes_not_ready_even_if_candidate_passes(self):
        delta = dl.compare([rec("C1", "pass"), rec("C2", "pass")], [rec("C1", "fail"), rec("C2", "pass")])
        a = assess([rec("C1", "pass"), rec("C2", "pass")], delta=delta)
        assert a["readiness"] == "Not ready"

    def test_blocked_delta_blocks(self):
        delta = dl.compare([], [rec("C1", "pass")])
        assert assess([rec("C1", "pass"), rec("C2", "pass")], delta=delta)["readiness"] == "Blocked"

    def test_new_log_errors_and_perf(self):
        delta = {"status": "CLEAN", "reason": "x", "cases": [], "new_log_errors": [{"count": 2, "sample": "ERROR x"}],
                 "perf_regressions": [{"endpoint": "/a", "baseline_p50_ms": 10, "candidate_p50_ms": 30, "ratio": 3.0}]}
        a = assess([rec("C1", "pass"), rec("C2", "pass")], delta=delta)
        assert a["readiness"] == "Not ready" and any("slower" in p for p in a["problems"]) and any("new or increased error" in c for c in a["concerns"])


class TestMarkdown:
    def md(self, records, delta=None, findings=None, links=None, **meta):
        a = assess(records, delta, findings=findings)
        return rp.render_markdown(PLAN, a, {"title": "Add cart limit", "mode": "verify", "target_url": "http://x", **meta}, delta, findings or {}, links)

    def test_traceability_is_verbatim_with_cases_and_status(self):
        md = self.md([rec("C1", "pass"), rec("C2", "fail", "banner missing", screenshot="shots/c2.png")], links={"shots/c2.png": "evidence/c2.png"})
        assert "| AC1 | The cart rejects an 11th item with HTTP 409 | issue:SHOP-7 | C1 | met |" in md
        assert "| AC2 | The UI shows the limit message | pr_description | C2 | not met |" in md
        assert "[screenshot](evidence/c2.png)" in md and "banner missing" in md

    def test_headline_states_readiness_and_reason(self):
        assert "> **NOT READY**: 1 case(s) failed" in self.md([rec("C1", "fail"), rec("C2", "pass")])
        assert "> **BLOCKED**: no planned case executed" in self.md([])

    def test_axes_are_separate(self):
        md = self.md([rec("C1", "pass"), rec("C2", "pass")],
                     findings={"scope_creep": [{"behavior": "CSV export", "file": "api/export.py", "line": 12, "note": "not in any AC"}],
                               "quality": [{"severity": "low", "title": "dead code", "file": "a.py", "line": 3}]})
        assert "**Spec compliance:** 2 met" in md and "**Scope creep:** 1 behavior" in md and "api/export.py:12" in md
        assert "**Quality notes:** 1" in md

    def test_unrun_cases_listed_and_not_counted_as_passed(self):
        md = self.md([rec("C1", "pass"), rec("C2", "blocked", "playwright missing", infra=True)])
        assert "not counted as passed" in md and "C2: blocked (infrastructure)" in md and "Pass rate (executed only) | 100%" in md

    def test_delta_section(self):
        delta = dl.compare([rec("C1", "pass")], [rec("C1", "fail")])
        delta["new_log_errors"] = [{"count": 3, "sample": "ERROR boom | pipe"}]
        md = self.md([rec("C1", "fail"), rec("C2", "pass")], delta=delta, mode="regression", baseline_url="http://base")
        assert "| C1 | pass | fail | REGRESSION |" in md and "ERROR boom \\| pipe" in md and "Baseline | http://base" in md

    def test_secrets_never_reach_the_report(self):
        md = self.md([rec("C1", "fail", "Authorization: Bearer abcdefghijklmnop123", observed="token=supersecretvalue99"), rec("C2", "pass")])
        assert "abcdefghijklmnop123" not in md and "supersecretvalue99" not in md

    def test_cases_without_results_show_not_run(self):
        assert "| C2 login | " not in self.md([rec("C1", "pass")]) and "C2 limit banner | UI | AC2 | banner | n/a | not-run" in self.md([rec("C1", "pass")])


class TestOutputs:
    def test_status_line_mapping(self):
        ready = rp.status_line(assess([rec("C1", "pass"), rec("C2", "pass")]), None)
        assert (ready["status"], ready["signal"]) == ("DONE", "DONE")
        notready = rp.status_line(assess([rec("C1", "fail"), rec("C2", "pass")]), None)
        assert (notready["status"], notready["readiness"]) == ("DONE", "Not ready")
        blocked = rp.status_line(assess([]), None)
        assert (blocked["status"], blocked["signal"]) == ("ERROR", "BLOCKED") and blocked["executed"] == 0 and blocked["failures"] == 0

    def test_cli_end_to_end(self, tmp_path, capsys):
        (tmp_path / "plan.json").write_text(json.dumps(PLAN))
        (tmp_path / "cand.jsonl").write_text("\n".join(json.dumps(r) for r in [rec("C1", "pass"), rec("C2", "pass")]))
        (tmp_path / "pr.json").write_text(json.dumps({"pr": {"title": "Add cart limit", "url": "https://github.com/a/b/pull/1"}, "ac_source": "issue:SHOP-7"}))
        out = tmp_path / "reports"
        assert rp.main(["--plan", str(tmp_path / "plan.json"), "--candidate", str(tmp_path / "cand.jsonl"), "--pr", str(tmp_path / "pr.json"),
                        "--target-url", "http://x", "--out-dir", str(out)]) == 0
        assert (out / "report.md").read_text().startswith("# QA report: Add cart limit")
        assert "<table" in (out / "report.html").read_text().lower()
        result = json.loads((out / "result.json").read_text())
        assert result["readiness"] == "Ready" and result["ac_status"]["AC1"] == "met"
        assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["status"] == "DONE"

    def test_cli_missing_plan(self, tmp_path, capsys):
        assert rp.main(["--plan", str(tmp_path / "none.json"), "--candidate", str(tmp_path / "c.jsonl")]) == 2


class TestEvidenceCollection:
    def test_evidence_is_copied_beside_the_report_redacted_and_linked(self, tmp_path):
        shot = tmp_path / "shots" / "c2.png"
        shot.parent.mkdir()
        shot.write_bytes(b"\x89PNG")
        ev = tmp_path / "evidence" / "C1-1.txt"
        ev.parent.mkdir()
        ev.write_text("curl -X GET /x\nstatus: 500\n---\nAuthorization: Bearer abcdefghijklmnop123 password=hunter2hunter2")
        records = [rec("C1", "fail", "got 500", evidence=str(ev)), rec("C2", "fail", "banner missing", screenshot=str(shot))]
        out = tmp_path / "reports"
        rp.write_outputs(PLAN, records, None, [], {}, {"title": "t"}, out, [tmp_path])
        md = (out / "report.md").read_text()
        assert "[evidence](evidence/C1-1.txt)" in md and "[screenshot](evidence/c2.png)" in md
        assert (out / "evidence" / "c2.png").read_bytes() == b"\x89PNG"
        copied = (out / "evidence" / "C1-1.txt").read_text()
        assert "abcdefghijklmnop123" not in copied and "hunter2hunter2" not in copied and "status: 500" in copied
        assert str(tmp_path) not in md  # links are relative: they work from the uploaded reports/ folder alone

    def test_missing_evidence_files_are_skipped_not_fatal(self, tmp_path):
        records = [rec("C1", "pass", evidence="/nonexistent/x.txt"), rec("C2", "pass", screenshot="/nonexistent/y.png")]
        out = tmp_path / "reports"
        rp.write_outputs(PLAN, records, None, [], {}, {}, out, [tmp_path])
        assert "](evidence/" not in (out / "report.md").read_text() and not (out / "evidence").exists()

    def test_delta_table_links_both_sides(self, tmp_path):
        b, c = tmp_path / "b.png", tmp_path / "c.png"
        b.write_bytes(b"b"); c.write_bytes(b"c")
        base = [rec("C1", "pass", screenshot=str(b)), rec("C2", "pass")]
        cand = [rec("C1", "fail", screenshot=str(c)), rec("C2", "pass")]
        delta = dl.compare(base, cand)
        out = tmp_path / "reports"
        rp.write_outputs(PLAN, cand, delta, [], {}, {"mode": "regression"}, out, [tmp_path])
        md = (out / "report.md").read_text()
        assert "[screenshot](evidence/b.png) / [screenshot](evidence/c.png)" in md

    def test_same_basename_from_two_sides_does_not_collide(self, tmp_path):
        (tmp_path / "base").mkdir(); (tmp_path / "cand").mkdir()
        (tmp_path / "base" / "s.png").write_bytes(b"1"); (tmp_path / "cand" / "s.png").write_bytes(b"2")
        from scripts.common.report_bundle import collect_evidence
        links = collect_evidence(tmp_path / "out", [str(tmp_path / "base" / "s.png"), str(tmp_path / "cand" / "s.png")], [tmp_path])
        assert sorted(links.values()) == ["evidence/s-2.png", "evidence/s.png"]
        assert (tmp_path / "out" / "evidence" / "s.png").read_bytes() == b"1" and (tmp_path / "out" / "evidence" / "s-2.png").read_bytes() == b"2"


class TestSafetyAndStrictness:
    def test_regression_mode_without_a_delta_is_blocked(self):
        a = assess([rec("C1", "pass"), rec("C2", "pass")], delta=None)
        a_reg = rp.assess(PLAN, [rec("C1", "pass"), rec("C2", "pass")], None, [], {}, mode="regression")
        assert a["readiness"] == "Ready" and a_reg["readiness"] == "Blocked" and "needs a delta" in a_reg["blockers"][0]

    def test_invalid_or_empty_plan_is_blocked_even_with_passing_records(self):
        a = rp.assess({}, [rec("X", "pass")], None, [], {})
        assert a["readiness"] == "Blocked" and any("plan is invalid" in b for b in a["blockers"])

    def test_generated_smoke_checks_never_make_a_run_executed(self):
        a = assess([rec("SMOKE1", "pass")])
        assert a["readiness"] == "Blocked" and a["summary"]["executed"] == 0 and "SMOKE1" in a["extra"]
        md = rp.render_markdown(PLAN, a, {}, None, {})
        assert "Additional checks (not part of the plan" in md and "| SMOKE1 | pass |" in md

    def test_planned_case_without_any_record_counts_as_not_run_in_the_denominator(self):
        a = assess([rec("C1", "pass")])
        assert a["summary"]["total"] == 2 and a["summary"]["counts"]["not-run"] == 1 and a["readiness"] == "Not ready"

    def test_untrusted_text_cannot_inject_links_tags_or_columns(self):
        evil = 'x [click](javascript:alert(1)) <img src=x onerror=alert(1)> `code` | extra'
        plan = {"criteria": [{"id": "AC1", "text": evil, "source": "pr_description"}],
                "cases": [{"id": "C1", "title": evil, "ac": ["AC1"], "type": "API", "expected": "x"}]}
        a = rp.assess(plan, [rec("C1", "fail", evil)], None, [], {"scope_creep": [{"behavior": evil, "file": evil, "line": 1, "note": evil}]})
        md = rp.render_markdown(plan, a, {"title": evil}, None, {"scope_creep": [{"behavior": evil, "file": evil, "line": 1, "note": evil}]})
        assert "](javascript" not in md.replace("\\]", "") and "<img" not in md.replace("\\<", "")
        from scripts.common.report_renderer import render_simple_html
        html = render_simple_html("t", md)
        assert "<img" not in html and "href=\"javascript" not in html and "onerror=alert(1)>" not in html

    def test_outcome_cells_cannot_be_forged_through_ids_or_delta_fields(self):
        delta = {"status": "CLEAN|x", "reason": "r", "cases": [{"case": "C1|pass", "baseline": "pass", "candidate": "fail", "delta": "REGRESSION|CLEAN"}]}
        md = rp.render_markdown(PLAN, assess([rec("C1", "pass"), rec("C2", "pass")]), {}, delta, {})
        assert "C1\\|pass" in md and "REGRESSION\\|CLEAN" in md

    def test_evidence_outside_the_allowed_root_is_not_copied(self, tmp_path):
        outside = tmp_path.parent / f"{tmp_path.name}-secret.txt"
        outside.write_text("password=hunter2hunter2")
        inside = tmp_path / "ok.txt"
        inside.write_text("fine")
        links = collect_evidence_for(tmp_path / "out", [str(outside), str(inside), "/etc/hosts"], [tmp_path])
        assert list(links) == [str(inside)]

    def test_evidence_is_redacted_whatever_its_suffix_and_binaries_are_skipped(self, tmp_path):
        for name, body in {"log": b"token=abc123def456", "c.yaml": b"password: hunter2hunter2", ".env": b"SECRET_KEY=zzzzzzzz", "t.har": b'{"Authorization":"Bearer abcdefghijklmnop123"}'}.items():
            (tmp_path / name).write_bytes(body)
        (tmp_path / "blob.bin").write_bytes(b"\x00\x01\x02password=hunter2hunter2")
        links = collect_evidence_for(tmp_path / "out", [str(tmp_path / n) for n in ("log", "c.yaml", ".env", "t.har", "blob.bin")], [tmp_path])
        assert len(links) == 4 and str(tmp_path / "blob.bin") not in links
        copied = "".join(p.read_text() for p in (tmp_path / "out" / "evidence").iterdir())
        assert "abc123def456" not in copied and "hunter2hunter2" not in copied and "zzzzzzzz" not in copied and "abcdefghijklmnop123" not in copied

    def test_result_json_is_redacted(self, tmp_path):
        out = tmp_path / "reports"
        rp.write_outputs(PLAN, [rec("C1", "fail", "password=hunter2hunter2"), rec("C2", "pass")], None, [], {}, {"token": "tok_abcdef123456"}, out, [tmp_path])
        blob = (out / "result.json").read_text() + (out / "report.md").read_text()
        assert "hunter2hunter2" not in blob and "tok_abcdef123456" not in blob

    def test_cli_rejects_missing_explicit_inputs(self, tmp_path, capsys):
        (tmp_path / "plan.json").write_text(json.dumps(PLAN))
        (tmp_path / "cand.jsonl").write_text(json.dumps(rec("C1", "pass")))
        base = ["--plan", str(tmp_path / "plan.json"), "--candidate", str(tmp_path / "cand.jsonl"), "--out-dir", str(tmp_path / "r")]
        assert rp.main([*base, "--delta", str(tmp_path / "typo.json")]) == 2
        assert rp.main([*base, "--findings", str(tmp_path / "typo.json")]) == 2
        assert rp.main([*base, "--pr", str(tmp_path / "typo.json")]) == 2
        assert "cannot read" in capsys.readouterr().out

    def test_cli_regression_mode_without_delta_is_blocked_and_exits_nonzero_status(self, tmp_path, capsys):
        (tmp_path / "plan.json").write_text(json.dumps(PLAN))
        (tmp_path / "cand.jsonl").write_text("\n".join(json.dumps(rec(c, "pass")) for c in ("C1", "C2")))
        assert rp.main(["--plan", str(tmp_path / "plan.json"), "--candidate", str(tmp_path / "cand.jsonl"), "--mode", "regression", "--out-dir", str(tmp_path / "r")]) == 0
        assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["status"] == "ERROR"

    def test_stale_env_failure_file_that_is_absent_is_ignored(self, tmp_path):
        (tmp_path / "plan.json").write_text(json.dumps(PLAN))
        (tmp_path / "cand.jsonl").write_text("\n".join(json.dumps(rec(c, "pass")) for c in ("C1", "C2")))
        assert rp.main(["--plan", str(tmp_path / "plan.json"), "--candidate", str(tmp_path / "cand.jsonl"), "--env-failure", str(tmp_path / "none.json"),
                        "--out-dir", str(tmp_path / "r")]) == 0


class TestNothingSilentlyMissing:
    def test_an_automatable_case_with_no_recorded_result_is_a_problem_not_a_concern(self):
        a = assess([rec("C1", "pass")])  # C2 (UI) never reported anything
        assert a["readiness"] == "Not ready" and any("C2" in p and "no result" in p for p in a["problems"])

    def test_an_explicit_skip_of_an_automated_case_is_a_problem_never_a_pass(self):
        a = assess([rec("C1", "pass"), rec("C2", "not-run", "skipped on purpose")])
        assert a["readiness"] == "Not ready" and a["ac_status"]["AC2"] == "unverifiable"
        assert any("C2" in p and "skipped" in p for p in a["problems"])

    def test_an_inconclusive_automated_case_is_a_problem(self):
        a = assess([rec("C1", "pass"), rec("C2", "inconclusive", "page never settled")])
        assert a["readiness"] == "Not ready" and any("C2" in p for p in a["problems"])

    def test_a_blocked_case_stays_a_concern(self):
        a = assess([rec("C1", "pass"), rec("C2", "blocked", "no browser")])
        assert a["readiness"] == "Ready with concerns"

    def test_a_skipped_manual_case_is_not_a_problem(self):
        plan = {**PLAN, "cases": [*PLAN["cases"], {"id": "C3", "title": "eyeball", "type": "MANUAL", "ac": ["AC1"], "expected": "ok"}]}
        a = assess([rec("C1", "pass"), rec("C2", "pass"), rec("C3", "not-run")], plan=plan)
        assert a["readiness"] == "Ready with concerns"

    def test_manual_cases_without_results_are_not_problems(self):
        plan = {**PLAN, "cases": [*PLAN["cases"], {"id": "C3", "title": "eyeball", "type": "MANUAL", "ac": ["AC1"], "expected": "looks right"}]}
        a = assess([rec("C1", "pass"), rec("C2", "pass")], plan=plan)
        assert not any("C3" in p for p in a["problems"])

    def test_ui_change_without_a_ui_case_blocks_the_report(self):
        plan = {**PLAN, "cases": [PLAN["cases"][0]]}
        a = rp.assess(plan, [rec("C1", "pass")], None, [], {}, changed_files=["web/src/Cart.tsx"])
        assert a["readiness"] == "Blocked" and any("UI" in b for b in a["blockers"])

    def test_ansi_codes_from_browser_errors_never_reach_the_report(self):
        a = assess([rec("C1", "pass"), rec("C2", "fail", "\x1b[31mexpected visible\x1b[39m")])
        md = rp.render_markdown(PLAN, a, {"mode": "verify"}, None, {})
        assert "\x1b" not in md and "expected visible" in md


class TestRequiredCases:
    PLAN_REQ = {**PLAN, "cases": [{**PLAN["cases"][0], "required": True}, PLAN["cases"][1]]}

    def test_a_required_case_that_did_not_execute_blocks(self):
        a = assess([rec("C1", "blocked", "topology missing"), rec("C2", "pass")], plan=self.PLAN_REQ)
        assert a["readiness"] == "Blocked" and any("C1" in b and "required" in b for b in a["blockers"])

    def test_a_required_case_that_ran_does_not_block(self):
        assert assess([rec("C1", "pass"), rec("C2", "pass")], plan=self.PLAN_REQ)["readiness"] == "Ready"
        assert assess([rec("C1", "fail"), rec("C2", "pass")], plan=self.PLAN_REQ)["readiness"] == "Not ready"

    def test_a_required_case_with_no_record_blocks(self):
        a = assess([rec("C2", "pass")], plan=self.PLAN_REQ)
        assert a["readiness"] == "Blocked"


class TestEnvironmentGuards:
    def test_baseline_equal_to_candidate_blocks(self):
        a = rp.assess(PLAN, [rec("C1", "pass"), rec("C2", "pass")], None, [], {}, target_url="http://x:9000/", baseline_url="http://x:9000")
        assert a["readiness"] == "Blocked" and any("baseline" in b and "candidate" in b for b in a["blockers"])

    def test_distinct_baseline_is_fine(self):
        a = rp.assess(PLAN, [rec("C1", "pass"), rec("C2", "pass")], None, [], {}, target_url="http://x:9000", baseline_url="http://x:9001")
        assert a["readiness"] == "Ready"


class TestPlanNarrativeInReport:
    PLAN_NARR = {**PLAN, "summary": {"problem": "Carts accept unlimited items", "solution": "Reject the 11th item with 409"},
                 "cases": [{**PLAN["cases"][0], "steps": "add 11 items"}, {**PLAN["cases"][1], "look_for": "red banner under the cart"}]}

    def md(self, plan=None, links=None):
        plan = plan or self.PLAN_NARR
        a = assess([rec("C1", "pass"), rec("C2", "pass")], plan=plan)
        return rp.render_markdown(plan, a, {"mode": "verify"}, None, {}, links)

    def test_problem_solution_and_per_case_expectations_are_shown(self):
        md = self.md()
        assert "## Problem and solution" in md and "Carts accept unlimited items" in md and "Reject the 11th item with 409" in md
        assert "| Expected | Look for |" in md and "red banner under the cart" in md and "409" in md

    def test_narrative_text_is_escaped(self):
        plan = {**self.PLAN_NARR, "summary": {"problem": "<img src=x onerror=1>", "solution": "a|b"}}
        md = self.md(plan)
        assert "<img" not in md.replace("\\<", "")

    def test_no_summary_means_no_section(self):
        assert "## Problem and solution" not in self.md(PLAN)

    def test_screenshots_are_embedded_with_the_look_for_caption(self):
        links = {"shot.png": "evidence/shot.png"}
        a = assess([rec("C1", "pass"), rec("C2", "pass", screenshot="shot.png")], plan=self.PLAN_NARR)
        md = rp.render_markdown(self.PLAN_NARR, a, {"mode": "verify"}, None, {}, links)
        assert "![C2 (pass): red banner under the cart](evidence/shot.png)" in md


class TestDuplicateFindings:
    PLAN5 = {"criteria": [{"id": "AC1", "text": "t", "source": "issue:X-1"}],
             "cases": [{"id": f"C{i}", "title": f"case {i}", "type": "API", "ac": ["AC1"], "expected": "200"} for i in range(1, 6)]}

    def _records(self):
        return [rec(f"C{i}", "fail", f"GET /api/items returned 500 after {10 + i}ms", command="curl /api/items", observed="HTTP 500 boom") for i in range(1, 6)]

    def test_one_group_with_a_count_and_the_affected_cases(self):
        a = rp.assess(self.PLAN5, self._records(), None, [], {})
        md = rp.render_markdown(self.PLAN5, a, {}, None, {})
        assert "## Duplicate findings" in md
        section = md.split("## Duplicate findings")[1].split("\n## ")[0]
        assert "5 cases" in section and "C1, C2, C3, C4, C5" in section and "returned 500" in section

    def test_counts_and_readiness_are_unchanged_by_grouping(self):
        a = rp.assess(self.PLAN5, self._records(), None, [], {})
        assert a["summary"]["counts"]["fail"] == 5 and a["readiness"] == "Not ready"
        assert a["duplicates"][0]["count"] == 5

    def test_no_section_when_nothing_repeats(self):
        a = assess([rec("C1", "fail", "a"), rec("C2", "fail", "b")])
        assert "Duplicate findings" not in rp.render_markdown(PLAN, a, {}, None, {})

    def test_repeated_identical_exchanges_are_listed_once_with_a_count_and_long_bodies_are_clipped(self):
        records = [rec("C1", "fail", "bad", command="GET /x", observed="HTTP 500 " + "z" * 1200) for _ in range(3)] + [rec("C2", "pass")]
        a = assess(records)
        md = rp.render_markdown(PLAN, a, {}, None, {})
        assert "x3" in md and "more characters" in md
        assert md.count("GET /x") == 1 or md.count("GET /x") == 2  # once in the checks list, at most once more in the table


class TestFailureKindsInReport:
    def test_environment_failures_are_tagged_so_they_are_not_blamed_on_the_change(self):
        a = assess([rec("C1", "fail", "connect ECONNREFUSED 127.0.0.1:80"), rec("C2", "pass")])
        md = rp.render_markdown(PLAN, a, {}, None, {})
        assert "[Environment / infrastructure" in md

    def test_product_failures_stay_plain(self):
        a = assess([rec("C1", "fail", "expected 409 got 200"), rec("C2", "pass")])
        md = rp.render_markdown(PLAN, a, {}, None, {})
        assert "expected 409 got 200" in md and "[Environment" not in md and "[Baseline" not in md


class TestResultContract:
    def _run(self, tmp_path, records, **kw):
        out = tmp_path / "out"
        rp.write_outputs(PLAN, records, None, [], {}, {"mode": "verify", **kw}, out, [tmp_path])
        return json.loads((out / "result.json").read_text())

    def test_schema_version_verdict_problems_and_exercised(self, tmp_path):
        r = self._run(tmp_path, [rec("C1", "fail", "got 200"), rec("C2", "pass")])
        assert r["schemaVersion"] == 1 and r["verdict"] == "Not ready"
        assert {"code": "problem", "message": "1 case(s) failed"} in r["problems"]
        assert [(e["id"], e["side"], e["channel"], e["status"]) for e in r["exercised"]] == [("C1", "candidate", "http", "fail"), ("C2", "candidate", "ui", "pass")]
        assert r["finishedAt"].endswith("Z") and r["duplicates"] == []

    def test_blocked_run_still_gets_a_contract(self, tmp_path):
        r = self._run(tmp_path, [])
        assert r["schemaVersion"] == 1 and r["verdict"] == "Blocked" and r["exercised"] == []


class TestFailOn:
    def _cli(self, tmp_path, records, *extra):
        (tmp_path / "plan.json").write_text(json.dumps(PLAN))
        (tmp_path / "c.jsonl").write_text("\n".join(json.dumps(r) for r in records))
        return rp.main(["--plan", str(tmp_path / "plan.json"), "--candidate", str(tmp_path / "c.jsonl"), "--out-dir", str(tmp_path / "out"), *extra])

    def test_default_never_fails_the_process(self, tmp_path):
        assert self._cli(tmp_path, [rec("C1", "fail", "x"), rec("C2", "pass")]) == 0

    def test_not_ready_fails_with_the_threshold(self, tmp_path):
        assert self._cli(tmp_path, [rec("C1", "fail", "x"), rec("C2", "pass")], "--fail-on", "not-ready") == 1

    def test_ready_passes_the_threshold(self, tmp_path):
        assert self._cli(tmp_path, [rec("C1", "pass"), rec("C2", "pass")], "--fail-on", "concerns") == 0


class TestEvidenceHygiene:
    def test_rerunning_a_report_replaces_evidence_instead_of_accumulating_copies(self, tmp_path):
        shot = tmp_path / "candidate" / "C2.png"
        shot.parent.mkdir()
        shot.write_bytes(b"\x89PNG")
        out = tmp_path / "out"
        for _ in range(3):
            rp.write_outputs(PLAN, [rec("C1", "pass"), rec("C2", "pass", screenshot=str(shot))], None, [], {}, {}, out, [tmp_path])
        assert sorted(p.name for p in (out / "evidence").iterdir()) == ["C2.png"]

    def test_a_large_text_evidence_file_is_truncated_not_copied_whole(self, tmp_path):
        big = tmp_path / "candidate" / "body.txt"
        big.parent.mkdir()
        big.write_text("A" * 3_000_000)
        out = tmp_path / "out"
        rp.write_outputs(PLAN, [rec("C1", "fail", "x", evidence=str(big)), rec("C2", "pass")], None, [], {}, {}, out, [tmp_path])
        copied = (out / "evidence" / "body.txt").read_text()
        assert len(copied) < 200_000 and "truncated" in copied

    def test_embed_evidence_inlines_small_images_into_the_html_only(self, tmp_path):
        shot = tmp_path / "candidate" / "C2.png"
        shot.parent.mkdir()
        shot.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        out = tmp_path / "out"
        rp.write_outputs(PLAN, [rec("C1", "pass"), rec("C2", "pass", screenshot=str(shot))], None, [], {}, {"embed_evidence": True}, out, [tmp_path])
        assert "data:image/png;base64," in (out / "report.html").read_text()
        assert "data:image" not in (out / "report.md").read_text()

    def test_embed_evidence_respects_the_size_cap(self, tmp_path):
        shot = tmp_path / "candidate" / "C2.png"
        shot.parent.mkdir()
        shot.write_bytes(b"\x89PNG" + b"0" * 400_000)
        out = tmp_path / "out"
        rp.write_outputs(PLAN, [rec("C1", "pass"), rec("C2", "pass", screenshot=str(shot))], None, [], {}, {"embed_evidence": True}, out, [tmp_path])
        assert "data:image" not in (out / "report.html").read_text()


class TestScreenshotsShowTheirOutcome:
    def test_a_skipped_case_is_not_captioned_as_a_failure(self, tmp_path):
        shot = tmp_path / "candidate" / "C2.png"
        shot.parent.mkdir()
        shot.write_bytes(b"\x89PNG")
        out = tmp_path / "out"
        rp.write_outputs(PLAN, [rec("C1", "pass"), rec("C2", "inconclusive", "no expect", screenshot=str(shot))], None, [], {}, {}, out, [tmp_path])
        md = (out / "report.md").read_text()
        assert "C2 (inconclusive)" in md and "(fail)" not in md.split("### Screenshots")[1].split("\n## ")[0]


class TestGate2InTheReport:
    def test_a_pass_with_no_evidence_is_rejected_and_the_report_is_not_ready(self):
        bare = [rec("C1", "pass", observed="HTTP 0: ", command=""), rec("C2", "pass")]
        a = assess(bare)
        assert a["readiness"] == "Not ready" and any("no evidence captured for case(s) C1" in p for p in a["problems"])
        assert a["outcomes"]["C1"]["outcome"] == "inconclusive" and a["ac_status"]["AC1"] == "unverifiable"
        assert not any("skipped or inconclusive" in p for p in a["problems"])  # one reason, not two

    def test_missing_checkpoints_make_it_not_ready(self):
        plan = {**PLAN, "cases": [{**PLAN["cases"][0], "required_checkpoints": ["item_count"]}, PLAN["cases"][1]]}
        a = assess([rec("C1", "pass"), rec("C2", "pass")], plan=plan)
        assert a["readiness"] == "Not ready" and any("item_count" in p for p in a["problems"])
        assert assess([rec("C1", "pass", message="item_count=2"), rec("C2", "pass")], plan=plan)["readiness"] == "Ready"

    def test_fixed_patterns_in_the_candidate_log_are_a_problem(self):
        plan = {**PLAN, "fixed_patterns": [r"NullPointer\w+"]}
        recs = [rec("C1", "pass"), rec("C2", "pass")]
        assert rp.assess(plan, recs, None, [], {}, candidate_log="ok\nNullPointerException at x")["problems"] == ["bug signature(s) still in the candidate log: NullPointer\\w+"]
        assert rp.assess(plan, recs, None, [], {}, candidate_log="all fine")["readiness"] == "Ready"

    def test_branch_expected_is_shown_beside_the_expected_result(self):
        plan = {**PLAN, "cases": [{**PLAN["cases"][0], "branch_expected": "rejected with 409"}, PLAN["cases"][1]]}
        md = rp.render_markdown(plan, assess([rec("C1", "pass"), rec("C2", "pass")], plan=plan), {}, None, {})
        assert "Candidate: rejected with 409" in md

    def test_delta_statuses_of_a_fix_check(self):
        recs = [rec("C1", "pass"), rec("C2", "pass")]
        not_verified = {"status": "FIX_NOT_VERIFIED", "reason": "still broken", "cases": [], "counts": {}}
        gap = {"status": "BASELINE_GAP", "reason": "accepted gap", "cases": [], "counts": {}}
        assert "still broken" in assess(recs, not_verified)["problems"]
        a = assess(recs, gap)
        assert a["readiness"] == "Ready with concerns" and "accepted gap" in a["concerns"]


REPRO_PLAN = {
    "criteria": [{"id": "AC1", "text": "login works after upgrade", "source": "issue:X-9"}],
    "cases": [{"id": "S1", "type": "API", "ac": ["AC1"], "title": "control", "expected": "200", "repro_phase": "control", "repro_gating": True,
               "correct_behavior": "login 200 before the bug", "defect_behavior": "n/a", "how_to_check": "GET /login"},
              {"id": "S2", "type": "API", "ac": ["AC1"], "title": "defect", "expected": "200", "repro_phase": "defect",
               "correct_behavior": "login 200", "defect_behavior": "login 500", "how_to_check": "GET /login after upgrade"}]}


class TestReproMode:
    def run(self, outcome1, outcome2, observed2="HTTP 500: boom"):
        records = [rec("S1", outcome1, observed="HTTP 200: ok"), rec("S2", outcome2, observed=observed2)]
        return rp.assess(REPRO_PLAN, records, None, [], {}, mode="repro")

    def test_reproduced_is_ready_and_the_expected_failure_is_not_a_problem(self):
        a = self.run("pass", "fail")
        assert a["repro"]["verdict"] == "REPRODUCED" and a["readiness"] == "Ready" and a["problems"] == []

    def test_a_failed_control_is_inconclusive_and_not_ready(self):
        a = self.run("fail", "fail")
        assert a["repro"]["verdict"] == "INCONCLUSIVE" and a["readiness"] == "Not ready" and any("gating" in p for p in a["problems"])

    def test_the_defect_passing_is_a_concern(self):
        a = self.run("pass", "pass", "HTTP 200: ok")
        assert a["repro"]["verdict"] == "NOT_REPRODUCED" and a["readiness"] == "Ready with concerns"

    def test_report_carries_the_story_the_verdict_and_the_never_post_rule(self, tmp_path):
        records = [rec("S1", "pass", observed="HTTP 200: ok"), rec("S2", "fail", observed="HTTP 500: boom")]
        line = rp.write_outputs(REPRO_PLAN, records, None, [], {}, {"mode": "repro"}, tmp_path)
        md = (tmp_path / "report.md").read_text()
        assert "> **REPRODUCED**" in md and "## Reproduction (baseline only)" in md
        assert "login 500" in md and "GET /login after upgrade" in md and "never post it to the tracker or the PR" in md
        assert line["repro"] == "REPRODUCED" and json.loads((tmp_path / "result.json").read_text())["repro"]["verdict"] == "REPRODUCED"

    def test_cli_repro_mode(self, tmp_path, capsys):
        plan, res = tmp_path / "plan.json", tmp_path / "baseline" / "results.jsonl"
        plan.write_text(json.dumps(REPRO_PLAN))
        res.parent.mkdir()
        res.write_text("\n".join(json.dumps(r) for r in [rec("S1", "pass", observed="HTTP 200: ok"), rec("S2", "fail", observed="HTTP 500: x")]))
        assert rp.main(["--mode", "repro", "--plan", str(plan), "--candidate", str(res), "--out-dir", str(tmp_path / "reports")]) == 0
        assert json.loads(capsys.readouterr().out.splitlines()[-1])["repro"] == "REPRODUCED"
