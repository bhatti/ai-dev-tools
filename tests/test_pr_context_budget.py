"""build_pr_context at large PR counts: review comments must reach the model (they used to be cut away at 500 PRs)."""

from scripts.analyze.pr_fetcher import build_pr_context


def pr(n, comments=2, risk=0):
    return {"number": n, "title": f"Change {n}", "author": "dev", "state": "merged", "merged_at": "2026-01-01", "branch": f"b{n}", "files_changed": 20,
            "additions": 300, "deletions": 20, "review_decision": "APPROVED", "linked_issue": None, "bot_comments": [], "risk_score": risk,
            "file_paths": [f"src/module{i}/file.py" for i in range(20)], "substantive_human_comment_count": comments,
            "human_comments": [{"author": f"rev{i}", "body": f"PR {n} comment {i}: check tenant isolation here " * 3, "type": "review_comment", "path": "a.py"}
                               for i in range(comments)]}


def test_comments_reach_the_model_at_500_prs_with_the_default_budget():
    text = build_pr_context([pr(i) for i in range(1, 501)], max_chars=250_000)
    assert text.count("check tenant isolation") >= 100
    assert "Human comments" in text and "in detail" in text and "compact below" in text


def test_every_pr_is_listed_and_nothing_is_cut_mid_section():
    text = build_pr_context([pr(i) for i in range(1, 501)], max_chars=250_000)
    assert sum(f"#{i} " in text or f"#{i}:" in text for i in range(1, 501)) == 500
    assert "_(truncated)_" not in text


def test_detail_goes_to_the_riskiest_prs():
    prs = [pr(i, risk=1) for i in range(1, 400)] + [pr(900, risk=99)]
    text = build_pr_context(prs, max_chars=250_000)
    assert "### PR #900" in text


def test_small_sets_are_unchanged_all_in_detail():
    text = build_pr_context([pr(i) for i in range(1, 21)], max_chars=250_000)
    assert text.count("### PR #") == 20 and "compact below" not in text
