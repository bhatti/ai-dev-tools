# SPDX-License-Identifier: LGPL-2.1-or-later
"""Review learnings as their own model run: a deterministic digest of every substantive review comment, in chunks.

The gap audit has to share one prompt with hundreds of PRs, so the comments never reached the model at 500 PRs. Here the
comments are the whole input: ``collect`` keeps the human, non-trivial comments (all reviewers, or only the requested ones),
``chunks`` packs them into prompts of ``CHUNK_CHARS`` (best comments first, ``MAX_CHUNKS`` at most), ``merge`` joins the
per-chunk answers, and ``stats`` always describes what existed, so an empty result can say why.
"""

from __future__ import annotations

import re

from scripts.analyze.pr_fetcher import is_rubber_stamp_comment
from scripts.analyze.kb_writer import normalize_category

CHUNK_CHARS = 100_000
MAX_CHUNKS = 6
COMMENT_CHARS = 1500
MIN_CHARS = 25          # shorter comments carry no rule
INLINE_MIN_CHARS = 15   # an inline comment on code can be short and still be a rule ("use a lock here")


def _names(c: dict) -> set[str]:
    return {str(c.get(k) or "").strip().lower() for k in ("author", "author_alias")} - {""}


def collect(prs: list[dict], aliases: dict[str, list[str]] | None = None) -> list[dict]:
    """Substantive human comments ``{pr, title, author, path, type, body}``; with ``aliases`` only the requested reviewers'.

    ``aliases`` is ``{requested name: [identities in the PR data]}``; None means every reviewer."""
    wanted = {i.strip().lower() for ids in (aliases or {}).values() for i in ids} | {k.strip().lower() for k in (aliases or {})}
    out = []
    for pr in prs:
        for c in pr.get("human_comments") or []:
            body = (c.get("body") or "").strip()
            if not body or is_rubber_stamp_comment(body):
                continue
            if len(body) < (INLINE_MIN_CHARS if c.get("path") else MIN_CHARS):
                continue
            if aliases is not None and not (wanted & _names(c)):
                continue
            out.append({"pr": pr["number"], "title": str(pr.get("title") or "")[:80], "author": c.get("author") or "?", "path": c.get("path") or "",
                        "type": c.get("type") or "comment", "body": body})
    return out


def stats(prs: list[dict], comments: list[dict]) -> dict:
    """What existed, whatever the model made of it: counts per reviewer and overall."""
    total = sum(len(pr.get("human_comments") or []) for pr in prs)
    per: dict[str, dict] = {}
    for c in comments:
        r = per.setdefault(c["author"], {"comments": 0, "prs": set(), "inline": 0})
        r["comments"] += 1
        r["prs"].add(c["pr"])
        r["inline"] += bool(c["path"])
    return {"prs": len(prs), "human_comments": total, "substantive": len(comments), "reviewers": len(per),
            "per_reviewer": {a: {"comments": r["comments"], "prs": len(r["prs"]), "inline": r["inline"]} for a, r in sorted(per.items(), key=lambda kv: -kv[1]["comments"])}}


def _line(c: dict) -> str:
    body = re.sub(r"\s+", " ", c["body"])[:COMMENT_CHARS]
    where = f" on `{c['path']}`" if c["path"] else ""
    return f"PR #{c['pr']} ({c['title']}) @{c['author']}{where}: {body}"


def chunks(comments: list[dict]) -> tuple[list[str], int]:
    """``(prompts' comment blocks, omitted)``: best comments first (inline on code, then longer), packed to ``CHUNK_CHARS``,
    at most ``MAX_CHUNKS`` blocks; inside a block grouped by reviewer so the model sees each person's pattern together."""
    ranked = sorted(comments, key=lambda c: (not c["path"], -len(c["body"]), -c["pr"]))
    blocks: list[list[dict]] = [[]]
    used = 0
    kept = 0
    for c in ranked:
        n = min(len(c["body"]), COMMENT_CHARS) + len(c["title"]) + len(c["path"]) + 40
        if used + n > CHUNK_CHARS and blocks[-1]:
            if len(blocks) == MAX_CHUNKS:
                break
            blocks.append([])
            used = 0
        blocks[-1].append(c)
        used += n
        kept += 1
    return ["\n".join(_line(c) for c in sorted(b, key=lambda c: (c["author"].lower(), c["pr"]))) for b in blocks if b], len(comments) - kept


def _key(rule: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", rule.lower()).strip()[:90]


def merge(parts: list[dict]) -> dict:
    """One ``{entries, reviewer_profiles}`` from the per-chunk answers: entries with the same rule are joined, profiles per reviewer."""
    entries: dict[str, dict] = {}
    for part in parts:
        for e in part.get("entries") or []:
            if not isinstance(e, dict) or not str(e.get("rule") or "").strip():
                continue
            cur = entries.get(_key(str(e["rule"])))
            if cur is None:
                entries[_key(str(e["rule"]))] = {**e, "category": normalize_category(str(e.get("category") or "")), "reviewers": list(e.get("reviewers") or []),
                                                 "prs": list(e.get("prs") or [])}
                continue
            cur["reviewers"] = list(dict.fromkeys(cur["reviewers"] + list(e.get("reviewers") or [])))
            cur["prs"] = list(dict.fromkeys(cur["prs"] + list(e.get("prs") or [])))
            cur["tribal"] = bool(cur.get("tribal") or e.get("tribal"))
    for e in entries.values():
        e["pr_count"] = len(e["prs"]) or int(e.get("pr_count") or 0)
    profiles: dict[str, dict] = {}
    for part in parts:
        for p in part.get("reviewer_profiles") or []:
            if not isinstance(p, dict) or not p.get("reviewer"):
                continue
            cur = profiles.setdefault(str(p["reviewer"]), {"reviewer": str(p["reviewer"]), "focus_areas": {}, "signature_concerns": [], "quotes": []})
            for a in p.get("focus_areas") or []:
                if isinstance(a, dict) and a.get("category"):
                    cat = normalize_category(str(a["category"]))
                    cur["focus_areas"][cat] = cur["focus_areas"].get(cat, 0) + int(a.get("count") or 0)
            cur["signature_concerns"] = list(dict.fromkeys(cur["signature_concerns"] + [str(c) for c in p.get("signature_concerns") or []]))[:6]
            cur["quotes"] = (cur["quotes"] + [q for q in p.get("quotes") or [] if isinstance(q, dict)])[:3]
    for p in profiles.values():
        p["focus_areas"] = [{"category": c, "count": n} for c, n in sorted(p["focus_areas"].items(), key=lambda kv: -kv[1])]
    return {"entries": sorted(entries.values(), key=lambda e: -e["pr_count"]), "reviewer_profiles": list(profiles.values())}
