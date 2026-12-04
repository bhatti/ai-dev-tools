"""Tests for scripts/qa/model.py and scripts/qa/delta.py."""

from __future__ import annotations

import json

import pytest

from scripts.qa import delta as dl
from scripts.qa import model as md


SUMMARY = {"summary": {"problem": "p", "solution": "s"}}


def rec(case, outcome, **kw):
    return {"case": case, "outcome": outcome, "message": kw.pop("message", ""), **kw}


def write_jsonl(path, records, garbage=False):
    text = "\n".join(json.dumps(r) for r in records)
    if garbage:
        text += '\n{"case": "C9", "outco'  # truncated by a killed process
    path.write_text(text)
    return path


class TestLoadAndCollapse:
    def test_truncated_line_is_skipped_not_fatal(self, tmp_path):
        p = write_jsonl(tmp_path / "r.jsonl", [rec("C1", "pass")], garbage=True)
        assert [r["case"] for r in md.load_jsonl(p)] == ["C1"]

    def test_missing_file_is_empty(self, tmp_path):
        assert md.load_jsonl(tmp_path / "nope") == []

    def test_unknown_outcome_becomes_inconclusive(self, tmp_path):
        p = write_jsonl(tmp_path / "r.jsonl", [rec("C1", "passed-ish")])
        assert md.load_jsonl(p)[0]["outcome"] == "inconclusive"

    def test_worst_outcome_wins_and_messages_kept(self):
        out = md.case_outcomes([rec("C1", "pass"), rec("C1", "fail", message="got 500"), rec("C1", "pass")])
        assert out["C1"]["outcome"] == "fail" and out["C1"]["messages"] == ["got 500"] and out["C1"]["checks"] == 3

    def test_blocked_beats_pass_but_not_fail(self):
        assert md.case_outcomes([rec("C", "pass"), rec("C", "blocked")])["C"]["outcome"] == "blocked"
        assert md.case_outcomes([rec("C", "blocked"), rec("C", "fail")])["C"]["outcome"] == "fail"

    def test_infra_flag_propagates(self):
        assert md.case_outcomes([rec("C", "blocked", infra=True)])["C"]["infra"] is True


PLAN = {"summary": {"problem": "p", "solution": "s"}, "criteria": [{"id": "AC1", "text": "limit 10", "source": "issue:X-1"}, {"id": "AC2", "text": "error msg", "source": "pr_description"}],
        "cases": [{"id": "C1", "ac": ["AC1"], "type": "API", "expected": "409", "evidence_apis": ["/cart/items"]},
                  {"id": "C2", "ac": ["AC1", "AC2"], "type": "UI", "expected": "banner", "look_for": "banner"}]}


class TestPlan:
    def test_valid_plan(self):
        assert md.validate_plan(PLAN) == []

    def test_problems_reported(self):
        bad = {"criteria": [{"id": "AC1"}], "cases": [{"id": "C1", "ac": ["AC9"], "type": "FOO"}, {"id": "C1", "ac": [], "type": "API", "expected": "x"}]}
        problems = " | ".join(md.validate_plan(bad))
        assert "unknown criterion AC9" in problems and "type must be one of" in problems
        assert "no expected result" in problems and "duplicate case id C1" in problems
        assert md.validate_plan({}) == ["plan has no criteria", "plan has no test cases"]

    def test_coverage_lists_uncovered(self):
        plan = {**PLAN, "criteria": PLAN["criteria"] + [{"id": "AC3", "text": "x"}]}
        cov = md.coverage(plan)
        assert cov["uncovered"] == ["AC3"] and cov["by_criterion"]["AC1"] == ["C1", "C2"]

    def test_fitness_go_caution_nogo(self):
        assert md.fitness(PLAN, {"url": "http://x"})["verdict"] == "GO"
        plan = {**PLAN, "criteria": PLAN["criteria"] + [{"id": "AC3", "text": "x"}]}
        assert md.fitness(plan, {"url": "http://x"})["verdict"] == "CAUTION"
        assert md.fitness(PLAN, {})["verdict"] == "NO-GO"  # API/UI cases but no URL
        manual = {"criteria": [{"id": "A"}], "cases": [{"id": "C", "ac": ["A"], "type": "MANUAL", "expected": "x"}]}
        assert "no automatable case" in " ".join(md.fitness(manual, {"url": "u"})["blockers"])

    def test_fitness_flags_all_inferred_and_mutations(self):
        plan = {**SUMMARY, "criteria": [{"id": "A", "source": "inferred"}],
                "cases": [{"id": "C", "ac": ["A"], "type": "API", "expected": "x", "mutating": True, "evidence_apis": ["/x"]}]}
        f = md.fitness(plan, {"url": "u"})
        assert f["verdict"] == "CAUTION" and len(f["gaps"]) == 2

    def test_ac_status(self):
        outs = {"C1": {"outcome": "pass"}, "C2": {"outcome": "fail"}}
        assert md.ac_status("AC1", PLAN, outs) == "partial"
        assert md.ac_status("AC2", PLAN, outs) == "not met"
        assert md.ac_status("AC1", PLAN, {"C1": {"outcome": "pass"}, "C2": {"outcome": "pass"}}) == "met"
        assert md.ac_status("AC1", PLAN, {"C1": {"outcome": "blocked"}, "C2": {"outcome": "not-run"}}) == "unverifiable"
        assert md.ac_status("AC1", PLAN, {"C1": {"outcome": "pass"}}) == "partial" or md.ac_status("AC1", PLAN, {"C1": {"outcome": "pass"}}) != "met"

    def test_summarize(self):
        s = md.summarize({"a": {"outcome": "pass"}, "b": {"outcome": "fail"}, "c": {"outcome": "blocked"}})
        assert s["executed"] == 2 and s["pass_rate"] == 0.5 and s["counts"]["blocked"] == 1
        assert md.summarize({})["pass_rate"] is None


def side(**cases):
    return md.case_outcomes([rec(k, v) for k, v in cases.items()])


class TestClassifyCase:
    @pytest.mark.parametrize("b,c,expected", [
        ("pass", "pass", "BOTH_PASS"), ("pass", "fail", "REGRESSION"), ("fail", "pass", "FIXED"), ("fail", "fail", "PRE_EXISTING"),
        ("blocked", "pass", "INFRA"), ("pass", "blocked", "INFRA"), ("not-run", "pass", "INCONCLUSIVE"), ("pass", "inconclusive", "INCONCLUSIVE"),
    ])
    def test_table(self, b, c, expected):
        assert dl.classify_case(side(X=b)["X"], side(X=c)["X"]) == expected

    def test_new_and_removed(self):
        assert dl.classify_case(None, {"outcome": "pass"}) == "NEW"
        assert dl.classify_case({"outcome": "pass"}, None) == "REMOVED"

    def test_blocked_infra_record_is_infra_not_regression(self):
        cand = md.case_outcomes([rec("X", "blocked", infra=True)])["X"]
        assert dl.classify_case(side(X="pass")["X"], cand) == "INFRA"

    def test_a_real_failure_is_never_masked_by_a_later_infra_blocked_check(self):
        """check 1 fails, then a later request in the same case gets no response: the failure still counts."""
        cand = md.case_outcomes([rec("X", "fail"), rec("X", "blocked", infra=True)])["X"]
        assert cand["outcome"] == "fail" and cand["infra"] is False
        assert dl.classify_case(side(X="pass")["X"], cand) == "REGRESSION"


class TestCompare:
    def test_regression_status(self):
        r = dl.compare([rec("A", "pass"), rec("B", "pass")], [rec("A", "pass"), rec("B", "fail")])
        assert r["status"] == "REGRESSION" and r["counts"] == {"BOTH_PASS": 1, "REGRESSION": 1}

    def test_clean_and_fixed(self):
        assert dl.compare([rec("A", "pass")], [rec("A", "pass")])["status"] == "CLEAN"
        assert dl.compare([rec("A", "fail")], [rec("A", "pass")])["status"] == "FIXED"

    def test_zero_executed_is_blocked_never_clean(self):
        r = dl.compare([], [])
        assert r["status"] == "BLOCKED" and "baseline" in r["reason"] and "candidate" in r["reason"]
        r = dl.compare([rec("A", "blocked", infra=True)], [rec("A", "blocked", infra=True)])
        assert r["status"] == "BLOCKED"

    def test_one_side_empty_is_blocked(self):
        assert dl.compare([rec("A", "pass")], [])["status"] == "BLOCKED"

    def test_infra_incomplete(self):
        r = dl.compare([rec("A", "pass"), rec("B", "pass")], [rec("A", "pass"), rec("B", "blocked")])
        assert r["status"] == "INCOMPLETE"

    @pytest.mark.parametrize("base,cand", [
        ([rec("A", "pass"), rec("B", "pass")], [rec("A", "pass"), rec("B", "not-run"), rec("C", "pass")]),     # inconclusive case
        ([rec("A", "pass"), rec("B", "pass")], [rec("A", "pass")]),                                          # case removed
    ])
    def test_clean_requires_every_case_to_be_comparable(self, base, cand):
        assert dl.compare(base, cand)["status"] == "INCOMPLETE"

    def test_new_case_failing_on_the_candidate_is_not_clean(self):
        r = dl.compare([rec("A", "pass")], [rec("A", "pass"), rec("N", "fail")])
        assert r["status"] == "NEW_FAILURES"
        assert dl.compare([rec("A", "pass")], [rec("A", "pass"), rec("N", "pass")])["status"] == "CLEAN"

    def test_failing_on_both_sides_is_reported_not_clean(self):
        assert dl.compare([rec("A", "fail")], [rec("A", "fail")])["status"] == "PRE_EXISTING"
        assert dl.compare([rec("A", "fail"), rec("B", "fail")], [rec("A", "fail"), rec("B", "pass")])["status"] == "PRE_EXISTING"

    def test_planned_cases_nobody_ran_are_incomplete_never_clean(self):
        r = dl.compare([rec("C1", "pass")], [rec("C1", "pass")], plan_ids={"C1", "C2", "C3"})
        assert r["status"] == "INCOMPLETE" and {row["case"]: row["delta"] for row in r["cases"]} == {"C1": "BOTH_PASS", "C2": "INCONCLUSIVE", "C3": "INCONCLUSIVE"}
        assert dl.compare([rec("C1", "pass")], [rec("C1", "pass")], plan_ids={"C1"})["status"] == "CLEAN"

    def test_only_planned_cases_count_as_executed(self):
        smoke = [rec("SMOKE1", "pass")]
        assert dl.compare(smoke, smoke)["status"] == "CLEAN"  # without a plan every case counts
        assert dl.compare(smoke, smoke, plan_ids={"C1"})["status"] == "BLOCKED"

    def test_regression_outranks_infra(self):
        r = dl.compare([rec("A", "pass"), rec("B", "pass")], [rec("A", "fail"), rec("B", "blocked")])
        assert r["status"] == "REGRESSION"


class TestLogs:
    def test_normalization_clusters_volatile_tokens(self):
        a = dl.normalize_log_line("2026-10-15T10:00:01Z ERROR conn 10.0.0.5:5432 failed id 3f2a9c1b-0000-4000-8000-123456789abc after 31ms")
        b = dl.normalize_log_line("2026-11-01T01:02:03Z ERROR conn 10.9.9.9:5433 failed id aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb after 99ms")
        assert a == b

    def test_levels_and_noise(self):
        text = "INFO started\nERROR boom 1\nERROR boom 2\nWARN slow\nDEBUG error in debug\nGET /healthcheck ERROR ignored"
        c = dl.log_errors(text)
        assert sum(v["count"] for v in c.values()) == 3 and {v["severity"] for v in c.values()} == {"error", "warn"}

    def test_json_level_field_beats_keywords(self):
        text = '{"level":"info","msg":"no error here, error handling enabled"}\n{"level":"error","msg":"disk full"}'
        c = dl.log_errors(text)
        assert len(c) == 1 and list(c.values())[0]["severity"] == "error"

    def test_new_errors_only_in_candidate(self):
        base = "ERROR db timeout 1\nERROR cache miss storm"
        cand = "ERROR db timeout 2\nERROR new failure in handler\nERROR new failure in handler"
        found = dl.error_changes(base, cand)
        assert len(found) == 1 and found[0]["kind"] == "new" and found[0]["count"] == 2 and "new failure" in found[0]["sample"]

    def test_a_pattern_that_grows_is_flagged(self):
        base = "ERROR upstream reset\n"
        cand = "ERROR upstream reset\n" * 40
        found = dl.error_changes(base, cand)
        assert [(f["kind"], f["baseline_count"], f["count"]) for f in found] == [("increased", 1, 40)]
        assert dl.error_changes("ERROR upstream reset\n" * 3, "ERROR upstream reset\n" * 4) == []

    def test_status_codes_stay_distinguishable_but_other_numbers_do_not(self):
        assert dl.error_changes("ERROR request failed status 404", "ERROR request failed status 500")
        assert not dl.error_changes("ERROR request failed in 31ms status 500", "ERROR request failed in 4477ms status 500")

    def test_custom_noise(self):
        assert dl.error_changes("", "ERROR metadata service unreachable", noise=[r"metadata service"]) == []

    def test_noise_filter_does_not_swallow_real_errors_that_mention_health(self):
        assert dl.error_changes("", "ERROR health check failed for db")  # a real failure, not an access-log line
        assert dl.error_changes("", "ERROR failed to write trace")
        assert not dl.error_changes("", "ERROR GET /healthz HTTP/1.1 200 ok")

    def test_debug_and_info_lines_are_not_errors_even_when_they_mention_one(self):
        assert dl.log_errors("DEBUG error in debug\n2026-01-01T00:00:00Z INFO no error here\nTRACE failed?") == {}

    def test_json_levels(self):
        text = '{"level":"severe","msg":"disk full"}\n{"level":"debug","msg":"error detail"}\n{"level":"warning","msg":"slow"}'
        assert sorted(v["severity"] for v in dl.log_errors(text).values()) == ["error", "warn"]


class TestPerf:
    def test_flags_only_beyond_threshold(self):
        found = dl.perf_regressions({"/a": 100, "/b": 100, "/c": 0}, {"/a": 119, "/b": 130, "/c": 50, "/d": 5})
        assert [f["endpoint"] for f in found] == ["/b"] and found[0]["ratio"] == 1.3


class TestCli:
    def test_cli_writes_delta_and_marker(self, tmp_path, capsys):
        b = write_jsonl(tmp_path / "b.jsonl", [rec("A", "pass")])
        c = write_jsonl(tmp_path / "c.jsonl", [rec("A", "fail", message="500")])
        (tmp_path / "b.log").write_text("ERROR old")
        (tmp_path / "c.log").write_text("ERROR old\nERROR fresh")
        out = tmp_path / "delta.json"
        assert dl.main(["--baseline", str(b), "--candidate", str(c), "--baseline-log", str(tmp_path / "b.log"),
                        "--candidate-log", str(tmp_path / "c.log"), "--out", str(out)]) == 0
        data = json.loads(out.read_text())
        assert data["status"] == "REGRESSION" and [e["sample"] for e in data["new_log_errors"]] == ["ERROR fresh"]
        assert "QA_DELTA_STATUS::REGRESSION" in capsys.readouterr().out


class TestModelCli:
    def test_go_exit_zero(self, tmp_path, capsys):
        p = tmp_path / "plan.json"
        p.write_text(json.dumps(PLAN))
        assert md.main([str(p), "--url", "http://x"]) == 0
        assert json.loads(capsys.readouterr().out.split("::add-task-context")[0])["verdict"] == "GO"

    def test_nogo_exit_two(self, tmp_path):
        p = tmp_path / "plan.json"
        p.write_text(json.dumps(PLAN))
        assert md.main([str(p)]) == 2  # API/UI cases but no URL

    def test_unreadable_plan(self, tmp_path):
        assert md.main([str(tmp_path / "missing.json")]) == 2


class TestSplitByPlan:
    PLAN2 = {"cases": [{"id": "C1"}, {"id": "C2"}]}

    def test_unrecorded_planned_case_is_not_run_and_extras_are_separate(self):
        outs = md.case_outcomes([rec("C1", "pass"), rec("SMOKE1", "pass")])
        planned, extra = md.split_by_plan(self.PLAN2, outs)
        assert set(planned) == {"C1", "C2"} and planned["C2"]["outcome"] == "not-run" and set(extra) == {"SMOKE1"}
        assert md.summarize(planned)["executed"] == 1 and md.summarize(planned)["total"] == 2

    def test_coverage_tolerates_cases_without_ids(self):
        plan = {"criteria": [{"id": "A"}], "cases": [{"ac": ["A"], "type": "API", "expected": "x"}]}
        assert md.coverage(plan)["uncovered"] == ["A"]
        assert any("missing its id" in p for p in md.validate_plan(plan))
        assert md.fitness(plan, {"url": "u"})["verdict"] == "NO-GO"


class TestPlanAgainstTheChange:
    """The plan must exercise the kind of code the PR changed, and every case must be in a test file that will run."""

    UI_PLAN = {**SUMMARY, "criteria": [{"id": "AC1", "text": "t", "source": "issue:X-1"}],
               "cases": [{"id": "C1", "ac": ["AC1"], "type": "API", "title": "t", "expected": "e", "evidence_apis": ["/x"]}]}

    def test_ui_change_without_a_ui_case_is_no_go(self):
        r = md.fitness(self.UI_PLAN, {"url": "http://x", "changed_files": ["web/src/Button.tsx", "web/src/Button.test.tsx"]})
        assert r["verdict"] == "NO-GO" and any("UI" in b for b in r["blockers"])

    def test_ui_change_with_a_ui_case_is_fine(self):
        plan = {**self.UI_PLAN, "cases": [*self.UI_PLAN["cases"], {"id": "C2", "ac": ["AC1"], "type": "UI", "title": "t", "expected": "e", "look_for": "x"}]}
        assert md.fitness(plan, {"url": "http://x", "changed_files": ["web/src/Button.tsx"]})["verdict"] == "GO"

    def test_a_manual_ui_case_does_not_satisfy_the_ui_requirement(self):
        plan = {**self.UI_PLAN, "cases": [{"id": "C2", "ac": ["AC1"], "type": "MANUAL", "title": "t", "expected": "e"}, *self.UI_PLAN["cases"]]}
        assert md.fitness(plan, {"url": "http://x", "changed_files": ["ui/app.vue"]})["verdict"] == "NO-GO"

    def test_test_only_and_docs_changes_need_no_ui_case(self):
        files = ["web/src/__tests__/Button.test.tsx", "web/e2e/login.spec.ts", "README.md", "docs/ui.md"]
        assert md.fitness(self.UI_PLAN, {"url": "http://x", "changed_files": files})["verdict"] == "GO"

    def test_backend_change_with_only_ui_cases_is_a_gap(self):
        plan = {**self.UI_PLAN, "cases": [{"id": "C1", "ac": ["AC1"], "type": "UI", "title": "t", "expected": "e", "look_for": "x"}]}
        r = md.fitness(plan, {"url": "http://x", "changed_files": ["service/handler.go"]})
        assert r["verdict"] == "CAUTION" and any("backend" in g for g in r["gaps"])

    def test_a_backend_file_under_a_web_directory_is_backend_not_ui(self):
        assert md.classify_changes(["web/handler.go", "web/api/views.py", "web/src/app.ts"]) == {"ui": ["web/src/app.ts"], "backend": ["web/handler.go", "web/api/views.py"]}
        assert md.fitness(self.UI_PLAN, {"url": "http://x", "changed_files": ["web/handler.go"]})["verdict"] == "GO"

    def test_no_changed_files_means_no_requirement(self):
        assert md.fitness(self.UI_PLAN, {"url": "http://x"})["verdict"] == "GO"

    def test_a_case_missing_from_every_test_file_is_no_go(self):
        r = md.fitness(self.UI_PLAN, {"url": "http://x", "test_sources": {"api-tests.sh": "qa_case C2\nqa_summary"}})
        assert r["verdict"] == "NO-GO" and any("C1" in b for b in r["blockers"])

    def test_case_ids_match_whole_tokens_only(self):
        r = md.fitness(self.UI_PLAN, {"url": "http://x", "test_sources": {"api-tests.sh": "qa_case C10\n"}})
        assert r["verdict"] == "NO-GO"
        assert md.fitness(self.UI_PLAN, {"url": "http://x", "test_sources": {"api-tests.sh": "qa_case C10\nqa_case C1\n"}})["verdict"] == "GO"

    def test_manual_cases_need_no_test_file_entry(self):
        plan = {**self.UI_PLAN, "cases": [{"id": "C9", "ac": ["AC1"], "type": "MANUAL", "title": "t", "expected": "e"},
                                          {"id": "C1", "ac": ["AC1"], "type": "API", "title": "t", "expected": "e", "evidence_apis": ["/x"]}]}
        assert md.fitness(plan, {"url": "http://x", "test_sources": {"t.sh": "qa_case C1"}})["verdict"] == "GO"

    def test_cli_reads_changed_files_and_test_files_and_checks_shell_syntax(self, tmp_path, capsys):
        plan = tmp_path / "plan.json"
        plan.write_text(json.dumps(self.UI_PLAN))
        ctx = tmp_path / "ctx.json"
        ctx.write_text(json.dumps({"changed_files": ["src/App.tsx"]}))
        sh = tmp_path / "api.sh"
        sh.write_text("qa_case C1\nif then\n")
        assert md.main([str(plan), "--url", "http://x", "--pr-context", str(ctx), "--tests", str(sh)]) == 2
        out = json.loads(capsys.readouterr().out.split("::add-task-context")[0])
        assert any("UI" in b for b in out["blockers"]) and any("syntax" in b for b in out["blockers"])


class TestSourcedHelpers:
    def test_ids_defined_in_a_sourced_helper_are_traced(self, tmp_path):
        (tmp_path / "lib.sh").write_text('qa_case C2\n')
        main = tmp_path / "api-tests.sh"
        main.write_text('source ./lib.sh\nqa_case C1\n')
        sources = md.read_test_sources([str(main)])
        assert md.untraced_cases({"cases": [{"id": "C1", "type": "API"}, {"id": "C2", "type": "API"}]}, sources) == []

    def test_dot_include_and_quoted_paths(self, tmp_path):
        (tmp_path / "lib.sh").write_text('qa_case C2\n')
        main = tmp_path / "t.sh"
        main.write_text('. "$(dirname "$0")/x" 2>/dev/null\n. "./lib.sh"\nqa_case C1\n')
        assert "qa_case C2" in "".join(md.read_test_sources([str(main)]).values())

    def test_includes_outside_the_tests_directory_are_ignored(self, tmp_path):
        outside = tmp_path / "secret.sh"
        outside.write_text("qa_case C9\n")
        d = tmp_path / "t"
        d.mkdir()
        main = d / "t.sh"
        main.write_text(f"source ../secret.sh\nsource {outside}\n")
        assert "C9" not in "".join(md.read_test_sources([str(main)]).values())

    def test_cyclic_includes_terminate(self, tmp_path):
        a, b = tmp_path / "a.sh", tmp_path / "b.sh"
        a.write_text("source ./b.sh\nqa_case A\n")
        b.write_text("source ./a.sh\nqa_case B\n")
        assert set(md.read_test_sources([str(a)])) >= {str(a), str(b)}


class TestPlanFields:
    def test_ui_case_without_look_for_is_a_gap(self):
        plan = {**SUMMARY, "criteria": [{"id": "AC1", "text": "t", "source": "issue:X-1"}],
                "cases": [{"id": "C1", "ac": ["AC1"], "type": "UI", "title": "t", "expected": "e"}]}
        r = md.fitness(plan, {"url": "http://x"})
        assert r["verdict"] == "CAUTION" and any("look_for" in g for g in r["gaps"])
        plan["cases"][0]["look_for"] = "banner"
        assert md.fitness(plan, {"url": "http://x"})["verdict"] == "GO"

    def test_required_must_be_boolean(self):
        plan = {"criteria": [{"id": "AC1", "text": "t", "source": "issue:X-1"}],
                "cases": [{"id": "C1", "ac": ["AC1"], "type": "API", "title": "t", "expected": "e", "required": "yes"}]}
        assert any("required" in p for p in md.validate_plan(plan))


class TestTransientBaselineFailure:
    @pytest.mark.parametrize("msg", ["request timed out after 30s", "connect ECONNREFUSED 127.0.0.1:9000", "HTTP 503 from gateway", "HTTP 502"])
    def test_a_baseline_failure_that_looks_transient_is_inconclusive(self, msg):
        base = {"outcome": "fail", "infra": False, "messages": [msg]}
        assert dl.classify_case(base, {"outcome": "pass", "infra": False, "messages": []}) == "INCONCLUSIVE"

    def test_a_real_baseline_failure_is_still_fixed(self):
        base = {"outcome": "fail", "infra": False, "messages": ["expected 409 got 200"]}
        assert dl.classify_case(base, {"outcome": "pass", "infra": False, "messages": []}) == "FIXED"

    def test_a_candidate_timeout_is_still_a_regression(self):
        cand = {"outcome": "fail", "infra": False, "messages": ["request timed out after 30s"]}
        assert dl.classify_case({"outcome": "pass", "infra": False, "messages": []}, cand) == "REGRESSION"


class TestStrictRepro:
    def test_a_repro_case_that_passes_on_the_baseline_is_unverified(self):
        base, cand = [{"case": "C1", "outcome": "pass"}], [{"case": "C1", "outcome": "pass"}]
        d = dl.compare(base, cand, {"C1"}, repro_ids={"C1"})
        assert d["cases"][0]["delta"] == "UNVERIFIED" and d["status"] == "UNVERIFIED"
        assert "never reproduced" in d["reason"]

    def test_a_repro_case_that_fails_then_passes_is_fix_verified(self):
        d = dl.compare([{"case": "C1", "outcome": "fail", "message": "bug"}], [{"case": "C1", "outcome": "pass"}], {"C1"}, repro_ids={"C1"})
        assert d["status"] == "FIX_VERIFIED" and d["cases"][0]["delta"] == "FIX_VERIFIED"

    def test_a_repro_case_that_still_fails_is_fix_not_verified(self):
        d = dl.compare([{"case": "C1", "outcome": "fail", "message": "bug"}], [{"case": "C1", "outcome": "fail", "message": "bug"}], {"C1"}, repro_ids={"C1"})
        assert d["status"] == "FIX_NOT_VERIFIED" and "not verified" in d["reason"]

    def test_fix_not_verified_outranks_unverified_and_pre_existing_stays_for_ordinary_cases(self):
        base = [{"case": "C1", "outcome": "fail", "message": "bug"}, {"case": "C2", "outcome": "pass"}]
        cand = [{"case": "C1", "outcome": "fail", "message": "bug"}, {"case": "C2", "outcome": "pass"}]
        assert dl.compare(base, cand, {"C1", "C2"}, repro_ids={"C1", "C2"})["status"] == "FIX_NOT_VERIFIED"
        assert dl.compare(base, cand, {"C1", "C2"})["status"] == "PRE_EXISTING"

    @pytest.mark.parametrize("base", [{"case": "C1", "outcome": "pass"}, {"case": "C1", "outcome": "fail", "message": "request timed out"}])
    def test_a_waived_baseline_gap_with_a_passing_candidate_is_a_gap_not_a_block(self, base):
        d = dl.compare([base], [{"case": "C1", "outcome": "pass"}], {"C1"}, repro_ids={"C1"}, waived_ids={"C1"})
        assert d["status"] == "BASELINE_GAP" and d["cases"][0]["delta"] == "BASELINE_GAP"
        assert dl.compare([base], [{"case": "C1", "outcome": "pass"}], {"C1"}, repro_ids={"C1"})["status"] in ("UNVERIFIED", "INCOMPLETE")

    def test_a_waiver_never_hides_a_candidate_failure_or_a_broken_environment(self):
        assert dl.compare([{"case": "C1", "outcome": "pass"}], [{"case": "C1", "outcome": "fail"}], {"C1"}, repro_ids={"C1"}, waived_ids={"C1"})["status"] == "REGRESSION"
        blocked = {"case": "C1", "outcome": "blocked", "infra": True}
        assert dl.compare([blocked], [{"case": "C1", "outcome": "pass"}], {"C1"}, repro_ids={"C1"}, waived_ids={"C1"})["status"] == "BLOCKED"

    def test_ordinary_cases_are_not_affected(self):
        d = dl.compare([{"case": "C1", "outcome": "pass"}], [{"case": "C1", "outcome": "pass"}], {"C1"})
        assert d["status"] == "CLEAN"

    def test_regression_still_outranks_unverified(self):
        base = [{"case": "C1", "outcome": "pass"}, {"case": "C2", "outcome": "pass"}]
        cand = [{"case": "C1", "outcome": "pass"}, {"case": "C2", "outcome": "fail"}]
        assert dl.compare(base, cand, {"C1", "C2"}, repro_ids={"C1"})["status"] == "REGRESSION"

    def test_plan_flag_and_global_switch_select_repro_cases(self, tmp_path):
        plan = tmp_path / "plan.json"
        plan.write_text(json.dumps({"cases": [{"id": "C1", "repro_phase": "defect", "baseline_expect": ""}, {"id": "C2"}]}))
        base = tmp_path / "b.jsonl"
        cand = tmp_path / "c.jsonl"
        for f in (base, cand):
            f.write_text("\n".join(json.dumps({"case": c, "outcome": "pass"}) for c in ("C1", "C2")))
        out = tmp_path / "d.json"
        dl.main(["--baseline", str(base), "--candidate", str(cand), "--plan", str(plan), "--out", str(out)])
        rows = {r["case"]: r["delta"] for r in json.loads(out.read_text())["cases"]}
        assert rows == {"C1": "UNVERIFIED", "C2": "BOTH_PASS"}
        dl.main(["--baseline", str(base), "--candidate", str(cand), "--plan", str(plan), "--strict-repro", "--out", str(out)])
        assert {r["delta"] for r in json.loads(out.read_text())["cases"]} == {"UNVERIFIED"}


class TestTransientBaselineFailures:
    def test_environment_trouble_on_the_baseline_is_inconclusive_not_fixed(self):
        assert dl.classify_case({"outcome": "fail", "messages": ["ECONNREFUSED"]}, {"outcome": "pass", "messages": []}) == "INCONCLUSIVE"
        assert dl.classify_case({"outcome": "fail", "messages": ["request timed out"]}, {"outcome": "pass", "messages": []}) == "INCONCLUSIVE"

    def test_the_same_text_on_the_candidate_is_still_a_regression(self):
        assert dl.classify_case({"outcome": "pass", "messages": []}, {"outcome": "fail", "messages": ["request timed out"]}) == "REGRESSION"

    def test_a_harness_error_on_the_baseline_is_inconclusive(self):
        assert dl.classify_case({"outcome": "fail", "messages": ["Traceback (most recent call last): harness"]}, {"outcome": "pass", "messages": []}) == "INCONCLUSIVE"

    def test_a_real_product_failure_on_the_baseline_is_fixed(self):
        assert dl.classify_case({"outcome": "fail", "messages": ["expected 409 got 200"]}, {"outcome": "pass", "messages": []}) == "FIXED"


class TestGate1PlanValidity:
    """Gate 1: a plan that cannot prove its own claims is NO-GO before any environment starts."""

    def plan(self, **case):
        return {**SUMMARY, "criteria": [{"id": "AC1", "text": "t", "source": "issue:X-1"}],
                "cases": [{"id": "C1", "ac": ["AC1"], "type": "API", "title": "t", "expected": "409", "evidence_apis": ["/x"], **case}]}

    def blockers(self, plan, **env):
        return md.fitness(plan, {"url": "http://x", **env})["blockers"]

    def test_every_expected_http_code_needs_an_assertion_in_a_file_naming_the_case(self):
        sources = {"api.sh": "qa_case C1\ncheck_http 200 ok\n", "other.sh": "check_http 409 x\n"}
        assert any("C1 expects HTTP 409" in b for b in self.blockers(self.plan(), test_sources=sources))
        assert self.blockers(self.plan(), test_sources={"api.sh": "qa_case C1\ncheck_http 409 ok\n"}) == []
        assert md.unasserted_codes(self.plan(expected="returns 201 then 4090"), {"a.sh": "qa_case C1\n201"}) == []  # 4090 is not a status code

    def test_expected_http_codes_mapping_overrides_the_text(self):
        case = {"type": "API", "expected": "409 and 200", "expected_http_codes": {"401": 2}}
        assert md.expected_http_codes(case) == {"401": 2}
        assert md.expected_http_codes({"type": "UI", "expected": "shows 409"}) == {}

    def test_api_cases_need_evidence_apis(self):
        plan = self.plan()
        del plan["cases"][0]["evidence_apis"]
        assert any("C1 has no evidence_apis" in b for b in self.blockers(plan))

    def test_summary_must_carry_problem_and_solution(self):
        plan = {**self.plan(), "summary": {"problem": "p"}}
        assert "plan summary has no solution" in self.blockers(plan)
        assert "plan summary has no problem" in self.blockers({**plan, "summary": {}})

    def test_instructions_are_the_contract(self):
        plan = self.plan(from_instructions=True, required=True, covers=[1])
        assert self.blockers(plan, instructions=["do the thing"]) == []
        assert any("instruction 2 is not covered" in b for b in self.blockers(plan, instructions=["a", "b"]))

    @pytest.mark.parametrize("weak", [{"required": False}, {"type": "MANUAL"}])
    def test_an_instruction_case_may_not_be_weakened(self, weak):
        plan = self.plan(from_instructions=True, required=True, covers=[1])
        plan["cases"][0].update(weak)
        assert any("never weakened" in b for b in self.blockers(plan, instructions=["a"]))

    def test_field_types_are_validated(self):
        bad = self.plan(repro_phase="later", repro_gating="yes", evidence_apis=[1], covers=[1], expected_http_codes={"9": 0}, baseline_expect=3)
        text = " | ".join(md.validate_plan({**bad, "fixed_patterns": ["("]}))
        for part in ("repro_phase must be", "repro_gating must be true or false", "evidence_apis must be", "covers must be", "expected_http_codes must map", "baseline_expect must be text", "invalid regular expression"):
            assert part in text
        assert "not on the defect" in " ".join(md.validate_plan(self.plan(repro_phase="defect", repro_gating=True)))
        assert md.validate_plan({**self.plan(), "fixed_patterns": "x"}) == ["fixed_patterns must be a list of regular expressions"]

    def test_repro_plans_need_a_defect_case_and_its_story(self):
        plan = self.plan(repro_phase="control")
        assert any("needs a case with repro_phase: defect" in b for b in self.blockers(plan, mode="repro"))
        full = self.plan(repro_phase="defect")
        assert {b.split(" has no ")[1] for b in self.blockers(full, mode="repro")} == {"correct_behavior", "defect_behavior", "how_to_check"}
        full["cases"][0].update(correct_behavior="a", defect_behavior="b", how_to_check="c")
        assert self.blockers(full, mode="repro") == []
        assert self.blockers(plan) == []  # outside repro mode a repro_phase is just data

    def test_cli_reads_instructions_and_repro(self, tmp_path, capsys):
        plan, ins = tmp_path / "plan.json", tmp_path / "ins.txt"
        plan.write_text(json.dumps(self.plan()))
        ins.write_text("first\n\nsecond\n")
        assert md.main([str(plan), "--url", "http://x", "--instructions", str(ins), "--repro"]) == 2
        out = capsys.readouterr().out
        assert "instruction 1 is not covered" in out and "instruction 2" in out and "repro_phase: defect" in out


class TestReproVerdict:
    """A baseline-only reproduction: REPRODUCED only when every gating case passed and the defect shows with evidence."""

    PLAN = {"cases": [
        {"id": "S1", "type": "CLI", "expected": "ok", "repro_phase": "setup", "repro_gating": True},
        {"id": "S2", "type": "CLI", "expected": "ok", "repro_phase": "control", "repro_gating": True},
        {"id": "S3", "type": "CLI", "expected": "ok", "repro_phase": "upgrade"},
        {"id": "S9", "type": "CLI", "expected": "correct", "repro_phase": "defect"}]}

    @staticmethod
    def r(case, outcome, **kw):
        return {"case": case, "outcome": outcome, "message": "", "command": "run", "observed": f"{case} output", **kw}

    def verdict(self, *records, plan=None):
        return dl.repro_verdict(plan or self.PLAN, list(records))

    def test_reproduced(self):
        v = self.verdict(self.r("S1", "pass"), self.r("S2", "pass"), self.r("S9", "fail"))
        assert v["verdict"] == "REPRODUCED" and "S9" in v["reason"]

    def test_a_failed_or_missing_gating_case_is_inconclusive_never_reproduced(self):
        assert self.verdict(self.r("S1", "pass"), self.r("S2", "fail"), self.r("S9", "fail"))["verdict"] == "INCONCLUSIVE"
        v = self.verdict(self.r("S1", "pass"), self.r("S9", "fail"))  # S2 never ran
        assert v["verdict"] == "INCONCLUSIVE" and "S2 (not-run)" in v["reason"]

    def test_a_gating_pass_without_evidence_does_not_count(self):
        v = self.verdict(self.r("S1", "pass", command="", observed=""), self.r("S2", "pass"), self.r("S9", "fail"))
        assert v["verdict"] == "INCONCLUSIVE" and "S1 (no evidence captured)" in v["reason"]

    def test_the_defect_passing_is_not_reproduced(self):
        assert self.verdict(self.r("S1", "pass"), self.r("S2", "pass"), self.r("S9", "pass"))["verdict"] == "NOT_REPRODUCED"

    def test_a_defect_failure_needs_evidence(self):
        v = self.verdict(self.r("S1", "pass"), self.r("S2", "pass"), self.r("S9", "fail", command="", observed=""))
        assert v["verdict"] == "INCONCLUSIVE" and "no evidence captured" in v["reason"]

    def test_defect_cases_that_did_not_run_or_disagree_are_inconclusive(self):
        assert self.verdict(self.r("S1", "pass"), self.r("S2", "pass"), self.r("S9", "blocked"))["verdict"] == "INCONCLUSIVE"
        plan = {"cases": [*self.PLAN["cases"], {"id": "S10", "type": "CLI", "expected": "x", "repro_phase": "defect"}]}
        v = self.verdict(self.r("S1", "pass"), self.r("S2", "pass"), self.r("S9", "fail"), self.r("S10", "pass"), plan=plan)
        assert v["verdict"] == "INCONCLUSIVE" and "disagree" in v["reason"]

    def test_a_plan_without_a_defect_case_is_inconclusive(self):
        assert self.verdict(self.r("S1", "pass"), plan={"cases": self.PLAN["cases"][:2]})["verdict"] == "INCONCLUSIVE"
