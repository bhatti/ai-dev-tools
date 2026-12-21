"""A test run must never leave live API data (PR dumps, reports) inside the repository."""

from pathlib import Path

import pytest

from scripts.analyze import pr_fetcher

REPO = Path(__file__).resolve().parents[1]


def test_reports_are_written_outside_the_repository():
    assert REPO not in pr_fetcher._reports_dir().resolve().parents


@pytest.fixture(scope="module")
def module_scoped_reports_dir():
    """Module fixtures (the live-API tests build their data in one) are created before any function-scoped fixture runs."""
    return pr_fetcher._reports_dir().resolve()


def test_module_scoped_fixtures_are_hermetic_too(module_scoped_reports_dir):
    assert REPO not in module_scoped_reports_dir.parents
