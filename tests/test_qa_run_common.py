"""Tests for scripts/qa/run_common.py: rotation, lock, failure.json and prepare."""

from __future__ import annotations

import json
import time

import pytest

from scripts.qa import run_common as rc


def fill(path, **files):
    path.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (path / name).write_text(text)


class TestRotation:
    def test_a_fresh_directory_is_just_locked(self, tmp_path):
        rc.begin(tmp_path / "out")
        assert (tmp_path / "out" / rc.LOCK).exists() and not (tmp_path / "out" / rc.PREVIOUS).exists()

    def test_the_previous_run_moves_into_previous_and_only_one_generation_is_kept(self, tmp_path):
        out = tmp_path / "out"
        fill(out, **{"plan.json": "first"})
        rc.begin(out)
        rc.end(out)
        assert (out / rc.PREVIOUS / "plan.json").read_text() == "first" and not (out / "plan.json").exists()
        fill(out, **{"plan.json": "second"})
        rc.begin(out)
        assert (out / rc.PREVIOUS / "plan.json").read_text() == "second"
        assert not (out / rc.PREVIOUS / rc.PREVIOUS).exists()

    def test_rotation_moves_directories_too(self, tmp_path):
        out = tmp_path / "out"
        fill(out / "candidate", **{"results.jsonl": "x"})
        rc.begin(out)
        assert (out / rc.PREVIOUS / "candidate" / "results.jsonl").exists() and not (out / "candidate").exists()


class TestLock:
    def test_a_second_run_in_the_same_directory_is_refused_with_a_clear_message(self, tmp_path, capsys):
        rc.begin(tmp_path)
        with pytest.raises(rc.RunLocked, match="another QA run holds"):
            rc.begin(tmp_path)
        assert rc.main(["begin", "--out-dir", str(tmp_path)]) == 3
        assert "another QA run holds" in capsys.readouterr().out

    def test_end_releases_the_lock(self, tmp_path):
        rc.begin(tmp_path)
        rc.end(tmp_path)
        rc.begin(tmp_path)

    def test_a_lock_older_than_the_ttl_is_a_crashed_runs_leftover(self, tmp_path):
        (tmp_path / rc.LOCK).write_text(json.dumps({"pid": 1, "startedAt": time.time() - 100}))
        rc.begin(tmp_path, ttl=10)
        with pytest.raises(rc.RunLocked):
            rc.begin(tmp_path, ttl=10)

    def test_an_unreadable_lock_counts_as_stale(self, tmp_path):
        (tmp_path / rc.LOCK).write_text("not json")
        rc.begin(tmp_path)

    def test_the_lock_never_travels_into_previous(self, tmp_path):
        fill(tmp_path, **{"a.txt": "x"})
        rc.begin(tmp_path)
        assert not (tmp_path / rc.PREVIOUS / rc.LOCK).exists()


class TestFailure:
    def test_failure_json_records_the_reason_and_releases_the_lock(self, tmp_path):
        rc.begin(tmp_path)
        rc.fail(tmp_path, "baseline never became ready")
        data = json.loads((tmp_path / rc.FAILURE).read_text())
        assert data["reason"] == "baseline never became ready" and data["schemaVersion"] == 1 and data["failedAt"].endswith("Z")
        assert not (tmp_path / rc.LOCK).exists()

    def test_the_next_run_rotates_failure_json_away(self, tmp_path):
        rc.begin(tmp_path)
        rc.fail(tmp_path, "x")
        rc.begin(tmp_path)
        assert (tmp_path / rc.PREVIOUS / rc.FAILURE).exists() and not (tmp_path / rc.FAILURE).exists()

    def test_cli_fail_and_end(self, tmp_path):
        assert rc.main(["begin", "--out-dir", str(tmp_path)]) == 0
        assert rc.main(["fail", "--out-dir", str(tmp_path), "--reason", "boom"]) == 0
        assert rc.main(["begin", "--out-dir", str(tmp_path)]) == 0
        assert rc.main(["end", "--out-dir", str(tmp_path)]) == 0


class TestPrepare:
    def test_prepare_writes_the_context_only_and_the_next_run_keeps_it(self, tmp_path, monkeypatch):
        seen = {}

        def fake(argv):
            seen["argv"] = argv
            (tmp_path / "pr-context.json").write_text("{}")
            return 0

        monkeypatch.setattr(rc.pr_context, "main", fake)
        assert rc.prepare("org/repo#1", tmp_path) == 0
        assert seen["argv"][:3] == ["org/repo#1", "--out", str(tmp_path / "pr-context.json")]
        assert not (tmp_path / rc.LOCK).exists() and sorted(p.name for p in tmp_path.iterdir()) == [rc.PREPARED, "pr-context.json"]
        rc.begin(tmp_path)
        assert (tmp_path / "pr-context.json").exists() and not (tmp_path / rc.PREPARED).exists() and not (tmp_path / rc.PREVIOUS).exists()

    def test_a_failed_prepare_ends_in_failure_json(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rc.pr_context, "main", lambda argv: 2)
        assert rc.main(["prepare", "bad", "--out-dir", str(tmp_path)]) == 2
        assert "pr_context exit 2" in json.loads((tmp_path / rc.FAILURE).read_text())["reason"] and not (tmp_path / rc.PREPARED).exists()
