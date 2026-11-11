"""scripts/analyze/learnings_run.py: the digest, chunking, merging and stats behind the separate review-learnings run."""

from scripts.analyze import learnings_run as lr


def pr(n, comments):
    return {"number": n, "title": f"Change {n}", "human_comments": comments}


def c(author, body, path="", alias=""):
    return {"author": author, "author_alias": alias, "body": body, "path": path, "type": "review_comment" if path else "comment"}


class TestCollect:
    def test_trivial_empty_and_short_comments_are_dropped(self):
        prs = [pr(1, [c("a", "LGTM"), c("a", ""), c("a", "ok"), c("a", "Please hold the lock across the whole update here"), c("b", "fix", path="x.py"), c("b", "use a mutex here", path="x.py")])]
        assert [x["body"] for x in lr.collect(prs)] == ["Please hold the lock across the whole update here", "use a mutex here"]

    def test_everyone_when_no_reviewers_requested(self):
        prs = [pr(1, [c("a", "Check tenant isolation on every query path"), c("b", "Add a regression test for the empty case please")])]
        assert {x["author"] for x in lr.collect(prs, None)} == {"a", "b"}

    def test_only_the_requested_reviewers_by_any_identity(self):
        prs = [pr(1, [c("Dana Dev", "Check tenant isolation on every query path", alias="ddev"), c("b", "Add a regression test for the empty case please")])]
        assert [x["author"] for x in lr.collect(prs, {"DD": ["ddev"]})] == ["Dana Dev"]
        assert lr.collect(prs, {"nobody": ["nobody"]}) == []


class TestStats:
    def test_counts_what_existed(self):
        prs = [pr(1, [c("a", "LGTM"), c("a", "Check tenant isolation on every query path", path="q.py")]), pr(2, [c("b", "Add a regression test for the empty case please")])]
        s = lr.stats(prs, lr.collect(prs))
        assert (s["prs"], s["human_comments"], s["substantive"], s["reviewers"]) == (2, 3, 2, 2)
        assert s["per_reviewer"]["a"] == {"comments": 1, "prs": 1, "inline": 1}


class TestChunks:
    def test_500_prs_of_comments_reach_the_prompts_best_first(self, monkeypatch):
        prs = [pr(i, [c(f"r{i % 7}", f"PR {i}: check tenant isolation on every query path " * 4, path="q.py" if i % 2 else "")]) for i in range(1, 501)]
        blocks, omitted = lr.chunks(lr.collect(prs))
        text = "\n".join(blocks)
        assert 1 <= len(blocks) <= lr.MAX_CHUNKS and all(len(b) <= lr.CHUNK_CHARS + 2000 for b in blocks)
        shown = sum(1 for line in text.splitlines() if line.startswith("PR #"))
        assert shown + omitted == 500 and shown >= 250

    def test_blocks_are_capped_and_the_rest_counted(self, monkeypatch):
        monkeypatch.setattr(lr, "CHUNK_CHARS", 3000)
        monkeypatch.setattr(lr, "MAX_CHUNKS", 2)
        prs = [pr(i, [c("a", "x" * 400)]) for i in range(1, 60)]
        blocks, omitted = lr.chunks(lr.collect(prs))
        assert len(blocks) == 2 and omitted > 0

    def test_no_comments_no_blocks(self):
        assert lr.chunks([]) == ([], 0)


class TestMerge:
    def test_same_rule_is_joined_and_counted(self):
        a = {"entries": [{"category": "Security", "rule": "Check tenant on every query.", "why": "w", "reviewers": ["a"], "prs": ["#1"], "tribal": False}]}
        b = {"entries": [{"category": "security", "rule": "check tenant on every query", "why": "w2", "reviewers": ["b"], "prs": ["#2", "#1"], "tribal": True}, {"rule": ""}, "bad"]}
        m = lr.merge([a, b])
        (e,) = m["entries"]
        assert e["reviewers"] == ["a", "b"] and e["prs"] == ["#1", "#2"] and e["pr_count"] == 2 and e["tribal"] is True and e["category"] == "security"

    def test_profiles_are_merged_per_reviewer(self):
        p1 = {"reviewer_profiles": [{"reviewer": "a", "focus_areas": [{"category": "security", "count": 2}], "signature_concerns": ["tenants"], "quotes": [{"pr": "#1", "text": "q"}]}]}
        p2 = {"reviewer_profiles": [{"reviewer": "a", "focus_areas": [{"category": "security", "count": 3}, {"category": "testing", "count": 1}], "signature_concerns": ["tenants", "tests"]}]}
        (p,) = lr.merge([p1, p2])["reviewer_profiles"]
        assert p["focus_areas"] == [{"category": "security", "count": 5}, {"category": "testing", "count": 1}] and p["signature_concerns"] == ["tenants", "tests"]

    def test_nothing_in_nothing_out(self):
        assert lr.merge([]) == {"entries": [], "reviewer_profiles": []}
