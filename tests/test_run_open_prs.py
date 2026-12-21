"""Flag parsing for ``@bot open-prs``: the route passes the whole Slack text through as SLACK_MESSAGE."""

import pytest

from scripts.analyze.run_open_prs import _parse_slack_flags


@pytest.mark.parametrize("message,expected", [
    ("", {}),
    ("--repo https://github.com/o/r", {"repo": "https://github.com/o/r"}),
    ("https://github.com/o/r", {"repo": "https://github.com/o/r"}),
    ("https://github.com/o/r --target-branch main --label ai-merge-ready",
     {"repo": "https://github.com/o/r", "target_branch": "main", "label": "ai-merge-ready"}),
    ("--target-branch release/1.2", {"target_branch": "release/1.2"}),
    ("--repo https://github.com/o/r https://github.com/x/y", {"repo": "https://github.com/o/r"}),
])
def test_parse_slack_flags(message, expected):
    assert _parse_slack_flags(message) == expected
