"""Tests for scripts/qa/evidence.py: evidence reset per render and safe image embedding."""

import base64

import pytest

from scripts.qa import evidence


class TestReset:
    def test_removes_the_evidence_directory_and_nothing_else(self, tmp_path):
        (tmp_path / "evidence").mkdir()
        (tmp_path / "evidence" / "a.png").write_bytes(b"x")
        (tmp_path / "report.md").write_text("keep")
        evidence.reset(tmp_path)
        assert not (tmp_path / "evidence").exists() and (tmp_path / "report.md").read_text() == "keep"

    def test_missing_directory_is_fine(self, tmp_path):
        evidence.reset(tmp_path)


class TestEmbed:
    def _img(self, tmp_path, name="a.png", data=b"\x89PNGdata"):
        d = tmp_path / "evidence"
        d.mkdir(exist_ok=True)
        (d / name).write_bytes(data)

    def test_small_images_become_data_uris(self, tmp_path):
        self._img(tmp_path)
        out = evidence.embed_images('<img src="evidence/a.png" alt="x">', tmp_path)
        assert f'src="data:image/png;base64,{base64.b64encode(b"\x89PNGdata").decode()}"' in out

    def test_images_over_the_per_file_cap_stay_links(self, tmp_path):
        self._img(tmp_path, data=b"0" * 100)
        assert evidence.embed_images('<img src="evidence/a.png">', tmp_path, per_file=50) == '<img src="evidence/a.png">'

    def test_the_total_cap_stops_further_embedding(self, tmp_path):
        self._img(tmp_path, "a.png", b"0" * 60)
        self._img(tmp_path, "b.png", b"0" * 60)
        out = evidence.embed_images('<img src="evidence/a.png"><img src="evidence/b.png">', tmp_path, per_file=100, total=100)
        assert out.count("data:image") == 1 and 'src="evidence/b.png"' in out

    def test_text_files_missing_files_and_paths_outside_evidence_are_left_alone(self, tmp_path):
        self._img(tmp_path, "log.txt", b"text")
        (tmp_path / "secret.png").write_bytes(b"x")
        html = '<img src="evidence/log.txt"><img src="evidence/missing.png"><img src="evidence/../secret.png">'
        assert evidence.embed_images(html, tmp_path) == html

    def test_a_symlink_pointing_outside_evidence_is_not_inlined(self, tmp_path):
        outside = tmp_path / "outside.png"
        outside.write_bytes(b"private")
        (tmp_path / "evidence").mkdir()
        (tmp_path / "evidence" / "link.png").symlink_to(outside)
        html = '<img src="evidence/link.png">'
        assert evidence.embed_images(html, tmp_path) == html


def rec(case, outcome="pass", **kw):
    return {"case": case, "outcome": outcome, "message": "", "command": "", "observed": "", "screenshot": "", "evidence": "", **kw}


def outcomes(records):
    from scripts.qa.model import case_outcomes
    return case_outcomes(records)


class TestGate2:
    """A PASS needs recorded evidence of the kind the case promises."""

    def api(self, **kw):
        return {"cases": [{"id": "C1", "type": "API", "expected": "409", **kw}]}

    def check(self, plan, records):
        return evidence.unproven(plan, outcomes(records), records)

    def test_api_pass_needs_every_expected_code_in_the_exchange_log(self):
        assert "HTTP 409 x1 (seen x0)" in self.check(self.api(), [rec("C1", observed="HTTP 200: ok")])["C1"]
        assert self.check(self.api(), [rec("C1", observed="HTTP 200: ok"), rec("C1", observed="HTTP 409: full")]) == {}

    def test_min_counts_per_code(self):
        plan = self.api(expected_http_codes={"401": 2})
        assert "401 x2 (seen x1)" in self.check(plan, [rec("C1", observed="HTTP 401: no")])["C1"]
        assert self.check(plan, [rec("C1", observed="HTTP 401: no")] * 2) == {}

    def test_api_without_any_code_still_needs_an_exchange(self):
        plan = {"cases": [{"id": "C1", "type": "API", "expected": "returns the list"}]}
        assert self.check(plan, [rec("C1", observed="HTTP 0: ")])["C1"] == "no HTTP exchange was recorded"
        assert self.check(plan, [rec("C1", observed="HTTP 200: [1]")]) == {}

    @pytest.mark.parametrize("kind,good,why", [("UI", {"screenshot": "a.png"}, "no screenshot"), ("CLI", {"command": "ls"}, "no command or output"), ("UNIT", {"observed": "3 passed"}, "no command or output")])
    def test_other_channels(self, kind, good, why):
        plan = {"cases": [{"id": "C1", "type": kind, "expected": "x"}]}
        assert why in self.check(plan, [rec("C1")])["C1"]
        assert self.check(plan, [rec("C1", **good)]) == {}

    def test_required_checkpoints_are_whole_tokens_in_the_recorded_text(self):
        plan = {"cases": [{"id": "C1", "type": "CLI", "expected": "x", "required_checkpoints": ["item_count", "tls"]}]}
        records = [rec("C1", command="run", message="item_count=2", observed="tls_enabled")]
        assert self.check(plan, records) == {"C1": "required checkpoint(s) tls not recorded"}
        assert self.check(plan, [*records, rec("C1", observed="tls=on")]) == {}

    def test_only_automated_passes_are_judged(self):
        plan = {"cases": [{"id": "C1", "type": "MANUAL", "expected": "x"}, {"id": "C2", "type": "CLI", "expected": "x"}]}
        assert self.check(plan, [rec("C1"), rec("C2", "fail")]) == {}

    def test_has_proof_ignores_the_empty_exchange_marker(self):
        assert not evidence.has_proof([rec("C1", observed="HTTP 0: ")])
        assert evidence.has_proof([rec("C1", evidence="/e/1.txt")])
