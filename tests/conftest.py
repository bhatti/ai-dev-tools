"""Shared test fixtures."""

# Exclude standalone runner scripts from pytest collection — they use their own
# argparse-based main() and take non-fixture parameters.
collect_ignore = ["test_pod_functional.py", "test_functional_workflows.py"]

import os
from pathlib import Path

import pytest

from scripts.common.models import resolve_model


@pytest.fixture(autouse=True)
def _isolated_environ():
    """Scripts publish resolved options to os.environ (as in a pod); keep one test's from reaching the next."""
    saved = os.environ.copy()
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture(scope="session", autouse=True)
def _hermetic_workspace(tmp_path_factory):
    """Scripts write reports and raw API dumps under $WORKSPACE_DIR (default ./reports): real PR data must not land in the repo.

    Session scope, so it also covers module-scoped fixtures (the live-API tests build their data in one), which pytest creates
    before any function-scoped fixture such as ``_hermetic_home`` runs. Tests that need their own workspace still override it.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("WORKSPACE_DIR", str(tmp_path_factory.mktemp("workspace")))
        yield


@pytest.fixture(autouse=True)
def _hermetic_home(tmp_path_factory, monkeypatch):
    """No test may read or write the developer's real ~/.claude (settings, hooks, skills) or clone skills over the network.

    Scripts call ensure_ygs_skills(), which installs skills and writes ~/.claude/settings.json. Tests that exercise it
    reset the module flag themselves; everything else sees an already-installed state under a throwaway HOME.
    """
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    # git's credential helper (osxkeychain) ignores HOME; without this a test that clones with an embedded token
    # would store it in the developer's keychain.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    from scripts.common import claude_runner
    monkeypatch.setattr(claude_runner, "_YGS_INSTALLED", True)


YGS_ROOT = Path(os.environ.get("YGS_SKILLS_DIR") or Path(__file__).resolve().parents[2] / "you-got-skills")


@pytest.fixture()
def installed_skills(tmp_path, monkeypatch):
    """Make the real skill inliner see the you-got-skills checkout as ~/.claude/skills/you-got-skills."""
    target = tmp_path / ".claude" / "skills"
    target.mkdir(parents=True)
    (target / "you-got-skills").symlink_to(YGS_ROOT)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))


@pytest.fixture
def tmp_workspace(tmp_path):
    """Provide a temporary workspace directory and set WORKSPACE_DIR env var."""
    old = os.environ.get("WORKSPACE_DIR")
    os.environ["WORKSPACE_DIR"] = str(tmp_path)
    yield tmp_path
    if old is None:
        os.environ.pop("WORKSPACE_DIR", None)
    else:
        os.environ["WORKSPACE_DIR"] = old


@pytest.fixture
def sample_issue():
    return {
        "id": "42",
        "number": 42,
        "title": "Add user authentication",
        "body": "We need OAuth2 login support",
        "url": "https://github.com/org/repo/issues/42",
        "org": "org",
        "repo": "repo",
        "labels": ["ai-ready"],
        "source": "github",
    }


@pytest.fixture
def sample_config(tmp_workspace):
    return {
        "WORKSPACE_DIR": str(tmp_workspace),
        "AI_MODEL": resolve_model(),
        "MAX_TURNS_PLAN": "30",
        "MAX_TURNS_IMPLEMENT": "100",
        "PICKUP_LABEL": "ai-ready",
        "INPROGRESS_LABEL": "ai-in-progress",
        "PR_OPEN_LABEL": "ai-pr-open",
        "NEEDS_HUMAN_LABEL": "needs-human",
        "GIT_USER_NAME": "Test Agent",
        "GIT_USER_EMAIL": "test@example.com",
        "MAX_ISSUES": "5",
        "POLL_INTERVAL": "120",
        "GH_ORG": "testorg",
        "GH_REPO": "testrepo",
        "GH_TOKEN": "ghp_test",
    }
