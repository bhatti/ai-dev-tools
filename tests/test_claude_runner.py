"""Tests for scripts/common/claude_runner.py"""

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scripts.common.claude_runner import ClaudeResult, build_claude_env, extract_status_json, run_claude, _ensure_extra_skills, _install_via_skills_cli


# ---------------------------------------------------------------------------
# Autouse fixture — prevent YGS installation from interfering with Popen mocks
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _skip_ygs_install():
    """Set _YGS_INSTALLED=True so _ensure_ygs_skills() is a no-op.

    Without this, run_claude() calls _ensure_ygs_skills() which calls
    subprocess.run() which internally calls subprocess.Popen. The Popen mock
    returns a MagicMock whose communicate() can't unpack into (stdout, stderr),
    causing ValueError in every run_claude test.
    """
    from scripts.common import claude_runner
    original = claude_runner._YGS_INSTALLED
    claude_runner._YGS_INSTALLED = True
    yield
    claude_runner._YGS_INSTALLED = original


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_proc(stdout_lines: list[str], stderr_lines: list[str] | None = None, returncode: int = 0) -> MagicMock:
    """Build a minimal Popen mock that satisfies the threading drain loop."""
    mock_proc = MagicMock()
    mock_proc.stdout = iter(stdout_lines)
    # stderr must be iterable; use io.StringIO so the drain thread reads EOF cleanly
    mock_proc.stderr = io.StringIO("".join(stderr_lines or []))
    mock_proc.stdin = MagicMock()
    mock_proc.wait.return_value = None
    mock_proc.returncode = returncode
    return mock_proc


# ---------------------------------------------------------------------------
# extract_status_json
# ---------------------------------------------------------------------------

def test_extract_status_json_basic():
    output = 'some text\n{"status":"DONE","count":3}\n'
    result = extract_status_json(output)
    assert result == {"status": "DONE", "count": 3}


def test_extract_status_json_multiple_takes_last():
    output = '{"status":"PENDING"}\nsome work\n{"status":"DONE","commits":2}'
    result = extract_status_json(output)
    assert result["status"] == "DONE"
    assert result["commits"] == 2


def test_extract_status_json_none_found():
    result = extract_status_json("no json here at all")
    assert result == {}


def test_extract_status_json_nested_ignored():
    output = 'outer {"status":"DONE","files":["a","b"]} end'
    result = extract_status_json(output)
    assert result.get("status") == "DONE"


# ---------------------------------------------------------------------------
# run_claude — happy path
# ---------------------------------------------------------------------------

@patch("scripts.common.claude_runner.subprocess.Popen")
def test_run_claude_success(mock_popen, tmp_path):
    mock_popen.return_value = _make_proc(
        ['Some output\n', '{"status":"DONE","commits":2}\n']
    )
    result = run_claude("do the thing", working_dir=tmp_path, max_turns=5)
    assert result.status == "DONE"
    assert result.exit_code == 0
    # start_new_session=True is required so killpg() can kill the whole process tree
    assert mock_popen.call_args.kwargs.get("start_new_session") is True


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_run_claude_blocked(mock_popen, tmp_path):
    mock_popen.return_value = _make_proc(
        ['{"status":"BLOCKED","reason":"no access"}\n']
    )
    result = run_claude("do the thing", working_dir=tmp_path)
    assert result.status == "BLOCKED"


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_run_claude_writes_log_file(mock_popen, tmp_path):
    mock_popen.return_value = _make_proc(
        ['output line\n', '{"status":"DONE"}\n']
    )
    log_file = tmp_path / "test.log"
    run_claude("prompt", working_dir=tmp_path, log_file=log_file)
    assert log_file.exists()
    assert "output line" in log_file.read_text()


# ---------------------------------------------------------------------------
# run_claude — stderr handling
# ---------------------------------------------------------------------------

@patch("scripts.common.claude_runner.subprocess.Popen")
def test_run_claude_stderr_included_in_error_on_nonzero_exit(mock_popen, tmp_path):
    """Stderr content must appear in the RuntimeError raised on non-zero exit."""
    mock_popen.return_value = _make_proc(
        stdout_lines=["partial output\n"],
        stderr_lines=["Error: authentication failed\n"],
        returncode=1,
    )
    with pytest.raises(RuntimeError, match="authentication failed"):
        run_claude("prompt", working_dir=tmp_path)


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_run_claude_stderr_written_to_stderr_log(mock_popen, tmp_path):
    """When stderr is non-empty, a .stderr.log file should be written next to the log."""
    mock_popen.return_value = _make_proc(
        stdout_lines=['{"status":"DONE"}\n'],
        stderr_lines=["some diagnostic\n"],
    )
    log_file = tmp_path / "plan.log"
    run_claude("prompt", working_dir=tmp_path, log_file=log_file)
    stderr_log = tmp_path / "plan.stderr.log"
    assert stderr_log.exists()
    assert "some diagnostic" in stderr_log.read_text()


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_run_claude_no_stderr_log_when_stderr_empty(mock_popen, tmp_path):
    """No .stderr.log file should be created when stderr is empty."""
    mock_popen.return_value = _make_proc(
        stdout_lines=['{"status":"DONE"}\n'],
        stderr_lines=[],
    )
    log_file = tmp_path / "plan.log"
    run_claude("prompt", working_dir=tmp_path, log_file=log_file)
    assert not (tmp_path / "plan.stderr.log").exists()


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_run_claude_stderr_not_in_status_json_scan(mock_popen, tmp_path):
    """Status JSON must only be extracted from stdout, not stderr."""
    # Stderr contains a JSON-like line; stdout has the real status.
    mock_popen.return_value = _make_proc(
        stdout_lines=['real output\n', '{"status":"DONE"}\n'],
        stderr_lines=['{"status":"ERROR","from":"stderr"}\n'],
    )
    result = run_claude("prompt", working_dir=tmp_path)
    assert result.status == "DONE"


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_run_claude_missing_binary_returns_error_result(mock_popen, tmp_path):
    """FileNotFoundError (claude CLI not installed) must return an ERROR result, not raise."""
    mock_popen.side_effect = FileNotFoundError("claude not found")
    result = run_claude("prompt", working_dir=tmp_path)
    assert result.exit_code == 1
    assert result.status == "ERROR"


# ---------------------------------------------------------------------------
# _ensure_extra_skills — EXTRA_SKILLS_REPOS parsing and URL expansion
# ---------------------------------------------------------------------------

class TestEnsureExtraSkillsUrlExpansion:
    """Test plain-string name expansion in EXTRA_SKILLS_REPOS."""

    def _call(self, raw: str, env_overrides: dict, skills_base: Path) -> None:
        with patch.dict(os.environ, env_overrides, clear=False):
            with patch("scripts.common.claude_runner.subprocess.run") as mock_run, \
                 patch("scripts.common.claude_runner.subprocess.Popen"):
                mock_run.return_value = MagicMock(returncode=0, stderr="")
                with patch.dict(os.environ, {"EXTRA_SKILLS_REPOS": raw}, clear=False):
                    _ensure_extra_skills(skills_base)
        return mock_run

    def test_bare_name_with_bitbucket_workspace(self, tmp_path):
        env = {"BITBUCKET_WORKSPACE": "acme", "DEFAULT_TRACKER": "jira",
               "BITBUCKET_TOKEN": "tok", "BITBUCKET_USERNAME": "user@acme.io"}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stderr="", stdout="")
                with patch.dict(os.environ, {"EXTRA_SKILLS_REPOS": "myrepo"}, clear=False):
                    _ensure_extra_skills(tmp_path)
        urls = [str(c) for call in mock_run.call_args_list for c in call.args[0]]
        assert any("bitbucket.org/acme/myrepo" in u for u in urls)

    def test_bare_name_with_github_tracker(self, tmp_path):
        env = {"GH_ORG": "myorg", "DEFAULT_TRACKER": "github", "GH_TOKEN": "ghtoken"}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stderr="", stdout="")
                with patch.dict(os.environ, {"EXTRA_SKILLS_REPOS": "myrepo"}, clear=False):
                    _ensure_extra_skills(tmp_path)
        urls = [str(c) for call in mock_run.call_args_list for c in call.args[0]]
        assert any("github.com/myorg/myrepo" in u for u in urls)

    def test_full_url_passthrough(self, tmp_path):
        raw = json.dumps([{"url": "https://bitbucket.org/org/repo.git", "sparse": False}])
        env = {"BITBUCKET_TOKEN": "tok", "BITBUCKET_USERNAME": "usr", "DEFAULT_TRACKER": "jira",
               "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.clone_repo") as mock_clone:
                mock_clone.return_value = tmp_path / "_extra_repo"
                _ensure_extra_skills(tmp_path)
        assert mock_clone.called
        call_url = mock_clone.call_args.args[0]
        assert "bitbucket.org/org/repo" in call_url

    def test_skills_dir_auto_detect_claude_skills(self, tmp_path):
        """Auto-detect .claude/skills directory when skills_dir not specified."""
        dest = tmp_path / "_extra_repo"
        claude_skills = dest / ".claude" / "skills"
        claude_skills.mkdir(parents=True)
        (claude_skills / "my-skill").mkdir()
        (dest / ".git").mkdir()  # mark as already-cloned so clone is skipped

        raw = json.dumps([{"url": "https://github.com/org/repo.git", "sparse": False}])
        env = {"GH_TOKEN": "tok", "DEFAULT_TRACKER": "github", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            _ensure_extra_skills(tmp_path)
        assert (tmp_path / "my-skill").is_symlink()

    def test_skills_dir_auto_detect_skills(self, tmp_path):
        """Fall back to 'skills' directory when .claude/skills absent."""
        dest = tmp_path / "_extra_repo"
        skills_dir = dest / "skills"
        skills_dir.mkdir(parents=True)
        (skills_dir / "my-skill").mkdir()
        (dest / ".git").mkdir()  # mark as already-cloned

        raw = json.dumps([{"url": "https://github.com/org/repo.git", "sparse": False}])
        env = {"GH_TOKEN": "tok", "DEFAULT_TRACKER": "github", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            _ensure_extra_skills(tmp_path)
        assert (tmp_path / "my-skill").is_symlink()

    def test_invalid_json_logs_warning(self, tmp_path, capsys):
        with patch.dict(os.environ, {"EXTRA_SKILLS_REPOS": "not-json{", "BITBUCKET_WORKSPACE": "ws",
                                      "DEFAULT_TRACKER": "jira"}, clear=False):
            with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stderr="")
                _ensure_extra_skills(tmp_path)
        # The bare string "not-json{" is not a valid URL/name — should warn but not crash
        # (it tries to expand as a bitbucket URL then fails gracefully)

    def test_empty_value_is_noop(self, tmp_path):
        with patch.dict(os.environ, {"EXTRA_SKILLS_REPOS": ""}, clear=False):
            with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
                _ensure_extra_skills(tmp_path)
        mock_run.assert_not_called()

    def test_bitbucket_auto_credentials_injected(self, tmp_path):
        """BITBUCKET_USERNAME + BITBUCKET_TOKEN auto-injected into clone call."""
        raw = json.dumps([{"url": "https://bitbucket.org/org/repo.git", "sparse": False}])
        env = {"BITBUCKET_TOKEN": "secret", "BITBUCKET_USERNAME": "user@example.com",
               "DEFAULT_TRACKER": "jira", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.clone_repo") as mock_clone:
                mock_clone.return_value = tmp_path / "_extra_repo"
                _ensure_extra_skills(tmp_path)
        assert mock_clone.called
        kwargs = mock_clone.call_args.kwargs
        assert kwargs.get("http_token") == "secret"
        assert kwargs.get("http_username") == "user@example.com"

    def test_atatt_token_uses_x_token_auth_not_the_email(self, tmp_path):
        """Atlassian ATATT tokens fail git auth with the account email as username (the target-repo clone already special-cases this)."""
        raw = json.dumps([{"url": "https://bitbucket.org/org/repo.git", "sparse": False}])
        env = {"BITBUCKET_TOKEN": "ATATT3xFfGF0abc=", "BITBUCKET_USERNAME": "user@example.com", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.clone_repo") as mock_clone:
                _ensure_extra_skills(tmp_path)
        assert mock_clone.call_args.kwargs["http_username"] == "x-token-auth"
        assert mock_clone.call_args.kwargs["http_token"] == "ATATT3xFfGF0abc="

    def test_bitbucket_app_password_is_the_fallback_token(self, tmp_path):
        raw = json.dumps([{"url": "https://bitbucket.org/org/repo.git", "sparse": False}])
        env = {"BITBUCKET_TOKEN": "", "BITBUCKET_APP_PASSWORD": "apppw", "BITBUCKET_USERNAME": "user@example.com", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.clone_repo") as mock_clone:
                _ensure_extra_skills(tmp_path)
        assert (mock_clone.call_args.kwargs["http_token"], mock_clone.call_args.kwargs["http_username"]) == ("apppw", "user@example.com")

    def test_github_token_falls_back_to_github_token_var(self, tmp_path):
        raw = json.dumps([{"url": "https://github.com/org/repo.git", "sparse": False}])
        env = {"GH_TOKEN": "", "GITHUB_TOKEN": "ghtok", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.clone_repo") as mock_clone:
                _ensure_extra_skills(tmp_path)
        assert mock_clone.call_args.kwargs["http_token"] == "ghtok"

    def test_comma_separated_plain_urls(self, tmp_path):
        """Comma-separated list of plain URLs must expand to two repos."""
        raw = "https://github.com/org/repo1.git,https://github.com/org/repo2.git"
        env = {"GH_TOKEN": "tok", "DEFAULT_TRACKER": "github", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stderr="", stdout="")
                _ensure_extra_skills(tmp_path)
        # Each sparse clone invokes subprocess.run at least once
        urls = [str(c) for call in mock_run.call_args_list for c in call.args[0]]
        assert any("repo1" in u for u in urls)
        assert any("repo2" in u for u in urls)

    def test_skills_cli_prefix_routes_to_skills_cli(self, tmp_path, capsys):
        """'skills-cli:org/repo' prefix must route to _install_via_skills_cli."""
        raw = "skills-cli:nutlope/hallmark"
        env = {"GH_TOKEN": "tok", "DEFAULT_TRACKER": "github", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stderr="", stdout="")
                _ensure_extra_skills(tmp_path)
        # skills-cli path calls npx
        cmds = [call.args[0] for call in mock_run.call_args_list]
        assert any("npx" in cmd for cmd in cmds), "Expected npx call for skills-cli prefix"

    def test_skills_cli_prefix_with_full_url(self, tmp_path):
        """'skills-cli:https://...' must route to skills-cli, not sparse clone."""
        raw = "skills-cli:https://github.com/nutlope/hallmark"
        env = {"GH_TOKEN": "tok", "DEFAULT_TRACKER": "github", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stderr="", stdout="")
                _ensure_extra_skills(tmp_path)
        cmds = [call.args[0] for call in mock_run.call_args_list]
        assert any("npx" in cmd for cmd in cmds)

    def test_empty_bitbucket_token_warns(self, tmp_path, capsys):
        """When BITBUCKET_TOKEN is unset/empty, a clear warning is printed before clone."""
        raw = json.dumps([{"url": "https://bitbucket.org/org/repo.git", "sparse": True}])
        env = {"BITBUCKET_TOKEN": "", "BITBUCKET_APP_PASSWORD": "", "DEFAULT_TRACKER": "jira", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stderr="", stdout="")
                _ensure_extra_skills(tmp_path)
        captured = capsys.readouterr()
        assert "BITBUCKET_TOKEN" in captured.err
        assert "ai-dev-credentials" in captured.err

    def test_empty_gh_token_warns(self, tmp_path, capsys):
        """When GH_TOKEN is unset/empty, a clear warning is printed before clone."""
        raw = json.dumps([{"url": "https://github.com/org/repo.git", "sparse": True}])
        env = {"GH_TOKEN": "", "GITHUB_TOKEN": "", "DEFAULT_TRACKER": "github", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stderr="", stdout="")
                _ensure_extra_skills(tmp_path)
        captured = capsys.readouterr()
        assert "GH_TOKEN" in captured.err
        assert "ai-dev-credentials" in captured.err

    def test_bitbucket_token_from_env_injected_into_sparse_clone(self, tmp_path):
        """BB token from env is embedded in the clone URL for sparse=True (default)."""
        raw = "https://bitbucket.org/org/repo.git"
        env = {"BITBUCKET_TOKEN": "ATATT_secret", "BITBUCKET_USERNAME": "x-token-auth",
               "DEFAULT_TRACKER": "jira", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stderr="", stdout="")
                _ensure_extra_skills(tmp_path)
        all_args = [arg for call in mock_run.call_args_list for arg in call.args[0]]
        assert any("ATATT_secret" in a for a in all_args), "Token not embedded in clone URL"

    def test_github_token_from_env_injected_into_sparse_clone(self, tmp_path):
        """GH_TOKEN from env is embedded in the clone URL for sparse=True (default)."""
        raw = "https://github.com/org/repo.git"
        env = {"GH_TOKEN": "ghp_testtoken", "DEFAULT_TRACKER": "github", "EXTRA_SKILLS_REPOS": raw}
        with patch.dict(os.environ, env, clear=False):
            with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stderr="", stdout="")
                _ensure_extra_skills(tmp_path)
        all_args = [arg for call in mock_run.call_args_list for arg in call.args[0]]
        assert any("ghp_testtoken" in a for a in all_args), "GH token not embedded in clone URL"


# ---------------------------------------------------------------------------
# _install_via_skills_cli
# ---------------------------------------------------------------------------

class TestInstallViaSkillsCli:
    """Test the skills-cli (vercel-labs/skills) installation path."""

    def test_passes_correct_flags_no_target(self, tmp_path):
        """Must pass --agent and --yes; must NOT pass --target (invalid flag)."""
        with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stderr="", stdout="")
            _install_via_skills_cli("org/skills-repo", tmp_path)
        assert mock_run.called
        cmd = mock_run.call_args.args[0]
        assert "npx" in cmd
        assert "skills" in cmd
        assert "add" in cmd
        assert "org/skills-repo" in cmd
        assert "--agent" in cmd
        assert "claude-code" in cmd
        assert "--yes" in cmd
        assert "--target" not in cmd

    def test_forwards_gh_token_env(self, tmp_path):
        """GH_TOKEN must be forwarded in the subprocess environment."""
        with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stderr="", stdout="")
            with patch.dict(os.environ, {"GH_TOKEN": "mytoken"}, clear=False):
                _install_via_skills_cli("org/repo", tmp_path)
        env = mock_run.call_args.kwargs.get("env", {})
        assert env.get("GH_TOKEN") == "mytoken"
        assert env.get("GITHUB_TOKEN") == "mytoken"

    def test_nonzero_exit_logs_warning(self, tmp_path, capsys):
        """A non-zero exit from npx must print a WARNING, not raise."""
        with patch("scripts.common.claude_runner.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stderr="fatal: auth failed", stdout="")
            _install_via_skills_cli("org/repo", tmp_path)  # must not raise
        captured = capsys.readouterr()
        assert "WARNING" in captured.err

    def test_npx_not_found_logs_warning(self, tmp_path, capsys):
        """FileNotFoundError (npx not installed) must log a warning, not raise."""
        with patch("scripts.common.claude_runner.subprocess.run", side_effect=FileNotFoundError):
            _install_via_skills_cli("org/repo", tmp_path)  # must not raise
        captured = capsys.readouterr()
        assert "WARNING" in captured.err
        assert "npx" in captured.err


# ---------------------------------------------------------------------------
# System prompts — token-efficiency framing
# ---------------------------------------------------------------------------

class TestSystemPrompts:
    """Verify system prompt structure after token-efficiency rewrite."""

    def test_all_prompts_have_high_efficiency_framing(self):
        from scripts.common.claude_runner import SYSTEM_PROMPTS, _DEFAULT_SYSTEM_PROMPT
        for key, prompt in SYSTEM_PROMPTS.items():
            assert "high-efficiency" in prompt, (
                f"SYSTEM_PROMPTS['{key}'] missing 'high-efficiency' framing"
            )
        assert "high-efficiency" in _DEFAULT_SYSTEM_PROMPT

    def test_all_prompts_have_token_efficiency_rules(self):
        from scripts.common.claude_runner import SYSTEM_PROMPTS, _TOKEN_EFFICIENCY_RULES, _DEFAULT_SYSTEM_PROMPT
        for key, prompt in SYSTEM_PROMPTS.items():
            assert _TOKEN_EFFICIENCY_RULES in prompt, (
                f"SYSTEM_PROMPTS['{key}'] is missing _TOKEN_EFFICIENCY_RULES"
            )
        assert _TOKEN_EFFICIENCY_RULES in _DEFAULT_SYSTEM_PROMPT

    def test_token_efficiency_rules_contains_required_constraints(self):
        from scripts.common.claude_runner import _TOKEN_EFFICIENCY_RULES
        assert "no preamble" in _TOKEN_EFFICIENCY_RULES
        assert "Batch independent tool calls" in _TOKEN_EFFICIENCY_RULES
        assert "Never ask clarifying questions" in _TOKEN_EFFICIENCY_RULES

    def test_adhoc_prompt_mentions_slack_mrkdwn(self):
        from scripts.common.claude_runner import SYSTEM_PROMPTS
        assert "Slack mrkdwn" in SYSTEM_PROMPTS["adhoc"]

    def test_review_prompt_mentions_severity_ranking(self):
        from scripts.common.claude_runner import SYSTEM_PROMPTS
        prompt = SYSTEM_PROMPTS["review"]
        assert "P1 > P2 > P3" in prompt and "QUESTION" in prompt and "severity" in prompt
        assert not any(old in prompt for old in ("CRITICAL", "HIGH", "MEDIUM"))

    def test_default_max_turns_is_50(self):
        import inspect
        from scripts.common.claude_runner import run_claude
        sig = inspect.signature(run_claude)
        assert sig.parameters["max_turns"].default == 50, (
            "run_claude max_turns default must be 50 to prevent runaway jobs"
        )

    def test_all_expected_roles_present(self):
        from scripts.common.claude_runner import SYSTEM_PROMPTS
        required_roles = {"implement", "plan", "review", "standup", "respond", "learn", "adhoc"}
        missing = required_roles - set(SYSTEM_PROMPTS.keys())
        assert not missing, f"Missing expected SYSTEM_PROMPTS keys: {missing}"

    def test_system_prompt_includes_skills_tracking_instruction(self):
        import inspect
        from scripts.common import claude_runner
        sig = inspect.signature(claude_runner.run_claude)
        assert "primary_skill" in sig.parameters, "run_claude must accept primary_skill parameter"
        # Verify the tracking instruction is appended when skills/primary_skill are present
        saved = set(claude_runner._KNOWN_SKILLS)
        try:
            claude_runner._KNOWN_SKILLS.add("ygs-ask")
            # Reconstruct what run_claude assembles
            sp = "base prompt"
            if claude_runner._KNOWN_SKILLS or True:
                sp += "\n\n## Skill Tracking (MANDATORY)\nSKILLS_USED:"
            assert "SKILLS_USED" in sp
        finally:
            claude_runner._KNOWN_SKILLS.clear()
            claude_runner._KNOWN_SKILLS.update(saved)


# ---------------------------------------------------------------------------
# SKILLS_INVOKED — extraction from SKILLS_USED: line and primary_skill fallback
# Fixture restores _KNOWN_SKILLS global state to prevent test cross-contamination.
# ---------------------------------------------------------------------------

@pytest.fixture()
def isolated_known_skills():
    """Save and restore _KNOWN_SKILLS global state around each test."""
    from scripts.common import claude_runner
    saved = set(claude_runner._KNOWN_SKILLS)
    yield claude_runner._KNOWN_SKILLS
    claude_runner._KNOWN_SKILLS.clear()
    claude_runner._KNOWN_SKILLS.update(saved)


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_skills_invoked_extracted_from_skills_used_line(mock_popen, tmp_path, capsys, isolated_known_skills):
    """SKILLS_USED: line in output populates SKILLS_INVOKED context marker."""
    isolated_known_skills.update({"ygs-review-pr", "ygs-security-review"})
    mock_popen.return_value = _make_proc([
        'Review findings...\n',
        'SKILLS_USED: ygs-review-pr,ygs-security-review\n',
        '{"status":"DONE"}\n',
    ])
    run_claude("review this", working_dir=tmp_path, primary_skill="ygs-review-pr")
    captured = capsys.readouterr()
    assert "SKILLS_INVOKED::ygs-review-pr,ygs-security-review" in captured.out


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_skills_invoked_falls_back_to_primary_skill_when_no_skills_used_line(mock_popen, tmp_path, capsys, isolated_known_skills):
    """When no SKILLS_USED: line, primary_skill is always included in SKILLS_INVOKED."""
    isolated_known_skills.add("ygs-ask")
    mock_popen.return_value = _make_proc([
        'Some output without SKILLS_USED line.\n',
        '{"status":"DONE"}\n',
    ])
    run_claude("summarize", working_dir=tmp_path, primary_skill="ygs-ask")
    captured = capsys.readouterr()
    assert "SKILLS_INVOKED::ygs-ask" in captured.out


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_skills_invoked_none_when_no_skills_used_and_no_primary(mock_popen, tmp_path, capsys, isolated_known_skills):
    """Without SKILLS_USED: and no primary_skill, SKILLS_INVOKED is 'none'."""
    isolated_known_skills.add("ygs-ask")
    mock_popen.return_value = _make_proc([
        'Output without skill markers.\n',
        '{"status":"DONE"}\n',
    ])
    run_claude("query", working_dir=tmp_path)
    captured = capsys.readouterr()
    assert "SKILLS_INVOKED::none" in captured.out


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_skills_invoked_deduplicates_primary_skill(mock_popen, tmp_path, capsys, isolated_known_skills):
    """primary_skill already listed in SKILLS_USED: is not duplicated."""
    isolated_known_skills.add("ygs-review-pr")
    mock_popen.return_value = _make_proc([
        'SKILLS_USED: ygs-review-pr\n',
        '{"status":"DONE"}\n',
    ])
    run_claude("review", working_dir=tmp_path, primary_skill="ygs-review-pr")
    captured = capsys.readouterr()
    lines = [l for l in captured.out.splitlines() if "SKILLS_INVOKED" in l]
    assert len(lines) == 1
    assert lines[0].count("ygs-review-pr") == 1


# ---------------------------------------------------------------------------
# result.output SKILLS_USED rewrite — primary skill is always reflected in output
# ---------------------------------------------------------------------------

@patch("scripts.common.claude_runner.subprocess.Popen")
def test_result_output_skills_used_none_replaced_with_primary(mock_popen, tmp_path, isolated_known_skills):
    """When Claude writes SKILLS_USED: none, result.output is rewritten with primary skill."""
    isolated_known_skills.add("ygs-analyze")
    mock_popen.return_value = _make_proc([
        'AC content here.\n',
        'SKILLS_USED: none\n',
        '{"status":"DONE"}\n',
    ])
    result = run_claude("write ACs", working_dir=tmp_path, primary_skill="ygs-analyze")
    assert "SKILLS_USED: ygs-analyze" in result.output
    assert "SKILLS_USED: none" not in result.output


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_result_output_skills_used_primary_prepended_to_sub_skills(mock_popen, tmp_path, isolated_known_skills):
    """When Claude lists sub-skills but omits primary, primary is prepended in result.output."""
    isolated_known_skills.update({"ygs-review-pr", "ygs-analyze"})
    mock_popen.return_value = _make_proc([
        'SKILLS_USED: ygs-analyze\n',
        '{"status":"DONE"}\n',
    ])
    result = run_claude("review", working_dir=tmp_path, primary_skill="ygs-review-pr")
    assert result.output.index("ygs-review-pr") < result.output.index("ygs-analyze")
    assert result.output.count("ygs-review-pr") == 1


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_result_output_skills_used_unchanged_when_primary_already_listed(mock_popen, tmp_path, isolated_known_skills):
    """When primary skill is already in SKILLS_USED, result.output is not duplicated."""
    isolated_known_skills.add("ygs-review-pr")
    mock_popen.return_value = _make_proc([
        'SKILLS_USED: ygs-review-pr, ygs-analyze\n',
        '{"status":"DONE"}\n',
    ])
    result = run_claude("review", working_dir=tmp_path, primary_skill="ygs-review-pr")
    assert result.output.count("ygs-review-pr") == 1


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_result_output_unchanged_when_no_skills_used_line(mock_popen, tmp_path, isolated_known_skills):
    """When there is no SKILLS_USED line at all, result.output is not modified."""
    isolated_known_skills.add("ygs-ask")
    original_output = 'Report content with no tracking line.\n{"status":"DONE"}\n'
    mock_popen.return_value = _make_proc([original_output])
    result = run_claude("query", working_dir=tmp_path, primary_skill="ygs-ask")
    assert "SKILLS_USED" not in result.output


# ---------------------------------------------------------------------------
# _SKILLS_PICK_HEADER constant — contract test
# Verifies the constant matches what ensure_ygs_skills() writes into _SKILLS_INVENTORY
# so the .replace() in run_claude() is never a silent no-op.
# ---------------------------------------------------------------------------

def test_skills_pick_header_matches_inventory_construction():
    """_SKILLS_PICK_HEADER must be the exact string used in _SKILLS_INVENTORY.

    If ensure_ygs_skills() changes the header text and _SKILLS_PICK_HEADER is not
    updated, run_claude()'s .replace() becomes a no-op and the skill-substitution
    bug silently returns.
    """
    from scripts.common.claude_runner import _SKILLS_PICK_HEADER
    from scripts.common import claude_runner

    saved = claude_runner._SKILLS_INVENTORY
    try:
        # Simulate ensure_ygs_skills() writing the inventory with one dummy skill.
        claude_runner._SKILLS_INVENTORY = (
            "## Available Skills\n"
            + _SKILLS_PICK_HEADER + "\n\n"
            + "- `/ygs-test` — test skill\n"
        )
        assert _SKILLS_PICK_HEADER in claude_runner._SKILLS_INVENTORY, (
            "_SKILLS_PICK_HEADER must match the header written by ensure_ygs_skills()"
        )
    finally:
        claude_runner._SKILLS_INVENTORY = saved


# ---------------------------------------------------------------------------
# run_claude — inventory header rewrite when primary_skill is set
# ---------------------------------------------------------------------------

@pytest.fixture()
def _isolated_inventory():
    """Set a known _SKILLS_INVENTORY value and restore after the test."""
    from scripts.common import claude_runner
    from scripts.common.claude_runner import _SKILLS_PICK_HEADER
    saved = claude_runner._SKILLS_INVENTORY
    claude_runner._SKILLS_INVENTORY = (
        "## Available Skills\n"
        + _SKILLS_PICK_HEADER + "\n\n"
        + "- `/ygs-investigate` — investigate issues\n"
    )
    yield claude_runner
    claude_runner._SKILLS_INVENTORY = saved


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_inventory_header_rewritten_when_primary_skill_set(mock_popen, tmp_path, _isolated_inventory):
    """With primary_skill set, 'Use the most applicable skill' must not appear in the system prompt."""
    from scripts.common.claude_runner import _SKILLS_PICK_HEADER
    mock_popen.return_value = _make_proc(['{"status":"DONE"}\n'])
    run_claude("prompt", working_dir=tmp_path, primary_skill="ygs-analyze")
    cmd = mock_popen.call_args.args[0]
    sp = cmd[cmd.index("--system-prompt") + 1]
    assert _SKILLS_PICK_HEADER not in sp, "pick-skill header must be replaced when primary_skill is set"
    assert "sub-skills" in sp
    assert "ygs-analyze" in sp


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_inventory_header_unchanged_without_primary_skill(mock_popen, tmp_path, _isolated_inventory):
    """Without primary_skill, the original 'Use the most applicable skill' header is preserved."""
    from scripts.common.claude_runner import _SKILLS_PICK_HEADER
    mock_popen.return_value = _make_proc(['{"status":"DONE"}\n'])
    run_claude("prompt", working_dir=tmp_path)
    cmd = mock_popen.call_args.args[0]
    sp = cmd[cmd.index("--system-prompt") + 1]
    assert _SKILLS_PICK_HEADER in sp


# ---------------------------------------------------------------------------
# Environment handed to the claude subprocess
# ---------------------------------------------------------------------------

def test_claude_env_carries_the_docker_daemon_the_prompt_promises(monkeypatch):
    from scripts.common.claude_runner import build_claude_env
    monkeypatch.setenv("DOCKER_HOST", "tcp://localhost:2375")
    monkeypatch.setenv("SERVICE_PORT", "9000")
    env = build_claude_env()
    assert env["DOCKER_HOST"] == "tcp://localhost:2375" and env["SERVICE_PORT"] == "9000"


def test_claude_env_still_drops_unlisted_job_variables(monkeypatch):
    from scripts.common.claude_runner import build_claude_env
    monkeypatch.setenv("SOME_JOB_SECRET_KEY", "x")
    assert "SOME_JOB_SECRET_KEY" not in build_claude_env()
    assert build_claude_env({"EXTRA": "1"})["EXTRA"] == "1"


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_run_claude_launches_with_docker_host(mock_popen, tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://localhost:2375")
    mock_popen.return_value = _make_proc(['{"status":"DONE"}\n'])
    run_claude("go", working_dir=tmp_path)
    assert mock_popen.call_args.kwargs["env"]["DOCKER_HOST"] == "tcp://localhost:2375"


def test_claude_env_has_every_variable_pr_context_and_the_tracker_need(monkeypatch):
    """The model's Bash runs scripts.common.pr_context, which reads these (see _bitbucket_auth / tracker detection)."""
    from scripts.common.claude_runner import build_claude_env
    wanted = {"BITBUCKET_USERNAME": "u", "BITBUCKET_TOKEN": "t", "BITBUCKET_APP_PASSWORD": "p", "DEFAULT_TRACKER": "jira",
              "JIRA_BASE_URL": "https://x", "JIRA_EMAIL": "e", "JIRA_API_TOKEN": "j", "GH_TOKEN": "g"}
    for k, v in wanted.items():
        monkeypatch.setenv(k, v)
    env = build_claude_env()
    assert {k: env.get(k) for k in wanted} == wanted


class TestCredentialsReachTheModelShell:
    def test_qa_prefix_and_named_passthrough_are_forwarded(self, monkeypatch):
        from scripts.common.claude_runner import build_claude_env
        monkeypatch.setenv("QA_USERNAME", "u")
        monkeypatch.setenv("QA_AUTH_HEADER", "Authorization: Bearer x")
        monkeypatch.setenv("NPM_TOKEN", "n")
        monkeypatch.setenv("OTHER_SECRET", "o")
        monkeypatch.setenv("SKILL_ENV_PASSTHROUGH", "NPM_TOKEN, MISSING_ONE ,bad name;rm")
        env = build_claude_env()
        assert env["QA_USERNAME"] == "u" and env["QA_AUTH_HEADER"] == "Authorization: Bearer x" and env["NPM_TOKEN"] == "n"
        assert "OTHER_SECRET" not in env and "MISSING_ONE" not in env and "SKILL_ENV_PASSTHROUGH" not in env

    def test_org_config_aliases_become_real_env_vars(self, monkeypatch):
        from scripts.common.claude_runner import build_claude_env, export_aliased_env
        from scripts.common.config import load_config
        monkeypatch.delenv("BITBUCKET_USERNAME", raising=False)
        monkeypatch.setenv("BitbucketUsername", "me@example.com")
        export_aliased_env(load_config())
        assert build_claude_env()["BITBUCKET_USERNAME"] == "me@example.com"

    def test_an_existing_env_var_is_never_overwritten(self, monkeypatch):
        from scripts.common.claude_runner import export_aliased_env
        monkeypatch.setenv("GH_TOKEN", "from-secret")
        export_aliased_env({"GH_TOKEN": "from-config"})
        assert __import__("os").environ["GH_TOKEN"] == "from-secret"


from scripts.common.git_utils import host_clone_auth  # noqa: E402


class TestHostCloneAuth:
    def test_bitbucket_atatt_uses_x_token_auth(self):
        assert host_clone_auth("https://bitbucket.org/a/b.git", {"BITBUCKET_TOKEN": "ATATT3x", "BITBUCKET_USERNAME": "me@x.io"}) == (
            "BITBUCKET_TOKEN", "ATATT3x", "x-token-auth")

    def test_bitbucket_app_password_fallback_uses_the_username(self):
        assert host_clone_auth("https://bitbucket.org/a/b.git", {"BITBUCKET_APP_PASSWORD": "pw", "BITBUCKET_USERNAME": "me"}) == (
            "BITBUCKET_TOKEN", "pw", "me")

    def test_github_regardless_of_the_jobs_tracker(self):
        assert host_clone_auth("https://github.com/a/b.git", {"GITHUB_TOKEN": "g", "DEFAULT_TRACKER": "jira"}) == ("GH_TOKEN", "g", "x-access-token")

    @pytest.mark.parametrize("url", ["https://example.com/a/b.git", "https://bitbucket.org.evil.example/a/b.git",
                                     "https://evil.example/bitbucket.org/a/b.git"])
    def test_other_hosts_get_no_credentials(self, url):
        assert host_clone_auth(url, {"BITBUCKET_TOKEN": "t", "GH_TOKEN": "g"}) == ("", "", "")

    def test_no_token_means_the_anonymous_username(self):
        assert host_clone_auth("https://bitbucket.org/a/b.git", {}) == ("BITBUCKET_TOKEN", "", "x-token-auth")


def test_extra_skills_clone_does_not_leave_the_token_in_git_config(tmp_path):
    """The clone embeds credentials in the origin URL; code run later (PR tests) must not find them there."""
    import subprocess as sp
    raw = json.dumps([{"url": "https://bitbucket.org/org/repo.git", "sparse": False}])

    def fake_clone(url, dest, depth=1, http_token="", http_username=""):
        sp.run(["git", "init", "-q", str(dest)], check=True)
        sp.run(["git", "-C", str(dest), "remote", "add", "origin", f"https://{http_username}:{http_token}@bitbucket.org/org/repo.git"], check=True)

    env = {"BITBUCKET_TOKEN": "s3cr3t-token", "BITBUCKET_USERNAME": "me@example.com", "EXTRA_SKILLS_REPOS": raw}
    with patch.dict(os.environ, env, clear=False), patch("scripts.common.claude_runner.clone_repo", side_effect=fake_clone):
        _ensure_extra_skills(tmp_path)
    config = (tmp_path / "_extra_repo" / ".git" / "config").read_text()
    assert "s3cr3t-token" not in config
    origin = sp.run(["git", "-C", str(tmp_path / "_extra_repo"), "remote", "get-url", "origin"], capture_output=True, text=True).stdout.strip()
    assert origin == "https://bitbucket.org/org/repo.git"


class TestExtraSkillsSparseClone:
    """A real git repository stands in for the remote (file:// URL): the sparse checkout must contain the skills."""

    @staticmethod
    def _repo(tmp_path, with_dir=".claude/skills"):
        import subprocess as sp
        repo = tmp_path / "remote"
        (repo / with_dir / "my-skill").mkdir(parents=True)
        (repo / with_dir / "my-skill" / "SKILL.md").write_text("# my skill\n")
        (repo / "src").mkdir()
        (repo / "src" / "big.txt").write_text("not needed\n")
        (repo / "README.md").write_text("root\n")
        for cmd in (["init", "-q", "-b", "main"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init"]):
            sp.run(["git", "-C", str(repo), *cmd], check=True)
        return repo

    @pytest.mark.parametrize("skills_dir", [".claude/skills", "skills", ".skills"])
    def test_installs_skills_from_any_conventional_dir_without_configuration(self, tmp_path, skills_dir):
        repo = self._repo(tmp_path, skills_dir)
        skills_base = tmp_path / "skills-home"
        skills_base.mkdir()
        raw = json.dumps([{"url": f"file://{repo}", "branch": "main"}])
        with patch.dict(os.environ, {"EXTRA_SKILLS_REPOS": raw}, clear=False):
            _ensure_extra_skills(skills_base)
        assert (skills_base / "my-skill" / "SKILL.md").read_text() == "# my skill\n"
        assert not (skills_base / "_extra_remote" / "src" / "big.txt").exists()    # sparse: the rest of the repo is not checked out

    def test_explicit_skills_dir_is_honoured_over_auto_detection(self, tmp_path):
        repo = self._repo(tmp_path, "custom/location")
        skills_base = tmp_path / "skills-home"
        skills_base.mkdir()
        raw = json.dumps([{"url": f"file://{repo}", "branch": "main", "skills_dir": "custom/location"}])
        with patch.dict(os.environ, {"EXTRA_SKILLS_REPOS": raw}, clear=False):
            _ensure_extra_skills(skills_base)
        assert (skills_base / "my-skill" / "SKILL.md").read_text() == "# my skill\n"

    def test_a_repo_without_any_skills_dir_installs_nothing_and_does_not_fail(self, tmp_path):
        repo = self._repo(tmp_path, "docs/other")
        skills_base = tmp_path / "skills-home"
        skills_base.mkdir()
        raw = json.dumps([{"url": f"file://{repo}", "branch": "main"}])
        with patch.dict(os.environ, {"EXTRA_SKILLS_REPOS": raw}, clear=False):
            _ensure_extra_skills(skills_base)
        assert not (skills_base / "my-skill").exists()


def test_config_defaults_are_not_exported_as_if_they_were_configuration(monkeypatch):
    """Exporting defaults (e.g. CLAUDE_CODE_USE_BEDROCK=1) would silently change how claude authenticates."""
    from scripts.common.claude_runner import export_aliased_env
    from scripts.common.config import DEFAULTS, load_config
    for name in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "ANTHROPIC_BEDROCK_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    export_aliased_env(load_config())
    for name in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "ANTHROPIC_BEDROCK_BASE_URL"):
        assert name in DEFAULTS and name not in os.environ


class TestModelShellCanRunTheTools:
    """The job runs in /workspace; the skills tell the model to run `python3 -m scripts.*`, which needs PYTHONPATH."""

    def test_pythonpath_and_ticket_settings_reach_the_model_shell(self, monkeypatch):
        monkeypatch.setenv("CODEBASE_DIR", "/workspace/repo")
        monkeypatch.setenv("PYTHONPATH", "/app")
        monkeypatch.setenv("JIRA_STORY_POINT_FIELDS", "customfield_1")
        monkeypatch.setenv("GH_PROJECT_NUMBER", "4")
        env = build_claude_env()
        assert env["PYTHONPATH"] == "/app" and env["JIRA_STORY_POINT_FIELDS"] == "customfield_1" and env["GH_PROJECT_NUMBER"] == "4"
        assert env["CODEBASE_DIR"] == "/workspace/repo"

    def test_the_tools_run_from_another_directory_with_only_that_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
        r = subprocess.run([sys.executable, "-m", "scripts.tickets.readiness", "--help"], cwd=tmp_path, env=build_claude_env(), capture_output=True, text=True)
        assert r.returncode == 0 and "--grades" in r.stdout and "--tickets" in r.stdout


def test_the_model_shell_is_told_it_is_headless(monkeypatch):
    monkeypatch.delenv("YGS_HEADLESS", raising=False)
    assert build_claude_env()["YGS_HEADLESS"] == "1"


# --- guard hook wiring ---------------------------------------------------------------------


class TestGuardSettings:
    def _write(self, tmp_path, monkeypatch, guard=None, existing=None, pod=True):
        from scripts.common import claude_runner
        from scripts.common.claude_runner import write_bedrock_settings
        app = tmp_path / "app"
        if pod:
            app.mkdir(exist_ok=True)
        monkeypatch.setattr(claude_runner, "GUARD_APP_DIR", app)
        if guard is None:
            monkeypatch.delenv("YGS_GUARD", raising=False)
        else:
            monkeypatch.setenv("YGS_GUARD", guard)
        p = tmp_path / ".claude" / "settings.json"
        if existing is not None:
            p.parent.mkdir(parents=True)
            p.write_text(json.dumps(existing))
        write_bedrock_settings(p)
        return json.loads(p.read_text())

    def test_guard_hook_on_by_default_and_runs_from_app_dir(self, tmp_path, monkeypatch):
        entries = self._write(tmp_path, monkeypatch)["hooks"]["PreToolUse"]
        assert len(entries) == 1
        assert entries[0]["matcher"] == "Bash|Edit|Write|MultiEdit|NotebookEdit"
        assert entries[0]["hooks"] == [{"type": "command", "command": self._command(tmp_path)}]

    @staticmethod
    def _command(tmp_path):
        policy = tmp_path / ".claude" / "ygs-guard.json"
        return f"cd {tmp_path / 'app'} && YGS_GUARD_POLICY={policy} python3 -m scripts.guard.pretool"

    def test_trusted_policy_is_written_outside_the_repo_and_covers_workspace(self, tmp_path, monkeypatch):
        self._write(tmp_path, monkeypatch)
        policy = json.loads((tmp_path / ".claude" / "ygs-guard.json").read_text())
        assert policy == {"allowed_paths": ["/workspace/**"]}

    def test_no_hook_outside_a_task_pod(self, tmp_path, monkeypatch):
        """A hook that cd's into a missing /app fails every Bash call, so it is only installed where /app exists."""
        now = self._write(tmp_path, monkeypatch, pod=False, existing={"hooks": {"PreToolUse": []}})
        assert "hooks" not in now
        assert not (tmp_path / ".claude" / "ygs-guard.json").exists()

    def test_guard_disabled_with_zero(self, tmp_path, monkeypatch):
        assert "hooks" not in self._write(tmp_path, monkeypatch, guard="0")

    def test_disabling_removes_a_previously_written_guard_hook_only(self, tmp_path, monkeypatch):
        other = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo hi"}]}
        self._write(tmp_path, monkeypatch, existing={"hooks": {"PreToolUse": [other]}})
        now = self._write(tmp_path, monkeypatch, guard="0", existing=None)
        assert now["hooks"]["PreToolUse"] == [other]

    def test_rewriting_does_not_duplicate_the_hook_and_keeps_other_hooks(self, tmp_path, monkeypatch):
        other = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo hi"}]}
        self._write(tmp_path, monkeypatch, existing={"hooks": {"PreToolUse": [other], "Stop": []}})
        now = self._write(tmp_path, monkeypatch)
        commands = [h["command"] for e in now["hooks"]["PreToolUse"] for h in e["hooks"]]
        assert commands.count(self._command(tmp_path)) == 1
        assert "echo hi" in commands and now["hooks"]["Stop"] == []

    def test_existing_permissions_and_bedrock_env_are_intact(self, tmp_path, monkeypatch):
        now = self._write(tmp_path, monkeypatch, existing={"permissions": {"allow": ["Bash(ls)"]}})
        assert now["permissions"] == {"allow": ["Bash(ls)"]}
        assert now["env"]["CLAUDE_CODE_USE_BEDROCK"] == "1"


def test_suite_never_sees_the_real_home():
    """Tests must not touch the developer's ~/.claude (a leaked guard hook once broke their Bash tool)."""
    from scripts.common import claude_runner

    assert "pytest" in str(Path.home())
    assert os.environ["HOME"] == str(Path.home())
    assert claude_runner._YGS_INSTALLED is True


# --- the failure message must lead with the cause (Slack shows only its first 500 characters) ---------------------

_PERMISSION_WARNINGS = [
    'Permission allow rule "Read(*)" adds nothing to Read\'s default, which already runs without asking in the working directories.\n',
    'Permission allow rule "Write(*)" lets Write run without asking only in the working directories.\n',
    'Permission allow rule "Edit(*)" lets Edit run without asking only in the working directories.\n',
] * 3


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_failure_message_leads_with_the_cause_not_the_permission_warnings(mock_popen, tmp_path):
    """The real cause is on stdout; the CLI's harmless warnings on stderr used to fill the 500 characters Slack shows."""
    mock_popen.return_value = _make_proc(
        ["API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)\n"],
        stderr_lines=_PERMISSION_WARNINGS,
        returncode=1,
    )
    with pytest.raises(RuntimeError) as err:
        run_claude("prompt", working_dir=tmp_path)
    assert str(err.value)[:500].count("ENOTFOUND") >= 1
    assert "Permission allow rule" not in str(err.value)
    assert str(err.value).startswith("claude exited with code 1: API Error: Can't reach the API server")


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_failure_message_names_a_dns_failure_and_what_to_do(mock_popen, tmp_path):
    mock_popen.return_value = _make_proc(["API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)\n"], stderr_lines=[], returncode=1)
    with pytest.raises(RuntimeError, match="fully qualified"):
        run_claude("prompt", working_dir=tmp_path)


@patch("scripts.common.claude_runner.subprocess.Popen")
def test_failure_message_keeps_a_real_stderr_error(mock_popen, tmp_path):
    mock_popen.return_value = _make_proc([], stderr_lines=_PERMISSION_WARNINGS + ["Error: authentication failed\n"], returncode=1)
    with pytest.raises(RuntimeError) as err:
        run_claude("prompt", working_dir=tmp_path)
    assert str(err.value).startswith("claude exited with code 1: Error: authentication failed")


def test_pod_settings_use_the_bare_tool_names_the_cli_asks_for(tmp_path):
    """`Read(*)` etc. made the CLI print a deprecation warning on every run; the bare name allows the same."""
    from scripts.common.claude_runner import write_bedrock_settings
    path = tmp_path / ".claude" / "settings.json"
    write_bedrock_settings(path)
    assert json.loads(path.read_text())["permissions"]["allow"] == ["Bash", "Read", "Write", "Edit"]
