"""A test run must never leave live API data (PR dumps, reports) inside the repository."""

from pathlib import Path

from scripts.analyze import pr_fetcher

REPO = Path(__file__).resolve().parents[1]


def test_reports_are_written_outside_the_repository():
    assert REPO not in pr_fetcher._reports_dir().resolve().parents
