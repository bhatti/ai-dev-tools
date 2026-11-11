# SPDX-License-Identifier: LGPL-2.1-or-later
"""The audit's changelog, breaking-change candidates and blast radius: merge the model's judgement with deterministic facts.

The model (specialist ``changelog-blast-radius``) writes ``reports/changelog_model.json``: themes with a one-line summary per
PR, plain-language breaking-change descriptions and test ideas. Owners, blast radius and signals come from ``change_impact``
and always win: the model cannot lower a blast radius or remove a signal. Every PR the model did not place is still listed
(grouped by owning team, typed from its title), and without a usable model file the whole changelog is built that way, so
the report always shows what changed.

Two documents come out of one merge: ``changelog.{md,html}`` (what changed, what may break) and ``blast_radius.{md,html}``
(who is affected, which tests to run); the audit report carries both as one section.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from scripts.analyze.breaking_changes import TEST_HINTS, WHAT_BROKE
from scripts.common.report_bundle import md_cell
from scripts.common.report_renderer import write_markdown_report

_CONF = ("high", "medium", "low")
_BLAST = ("low", "medium", "high")
TYPES = {"feature": "New", "improvement": "Improved", "fix": "Fixed", "security": "Security", "platform": "Platform", "change": "Changed"}
_PREFIX = re.compile(r"^\s*(?:\[?[A-Z][A-Z0-9]+-\d+\]?\s*[:\-]?\s*)?([A-Za-z]+)(?:\([^)]*\))?!?\s*:\s*")
_TICKET = re.compile(r"^\s*\[?[A-Z][A-Z0-9]+-\d+\]?\s*[:\-]?\s*")
_PREFIX_TYPE = {"feat": "feature", "feature": "feature", "add": "feature", "fix": "fix", "bugfix": "fix", "hotfix": "fix", "perf": "improvement",
                "refactor": "improvement", "improve": "improvement", "security": "security", "sec": "security", "revert": "change",
                "chore": "maintenance", "docs": "maintenance", "doc": "maintenance", "test": "maintenance", "tests": "maintenance", "ci": "maintenance",
                "build": "maintenance", "style": "maintenance", "deps": "maintenance", "dep": "maintenance", "bump": "maintenance", "lint": "maintenance"}
_MAINTENANCE = re.compile(r"(?i)\b(bump|dependabot|renovate|dependenc|lockfile|typo|flaky|fix(?:es)? tests?|update tests?|add tests?)\b")
_FIXISH = re.compile(r"(?i)^\s*(?:fix|fixes|fixed|hotfix|bugfix|resolve[sd]?|correct)\b|\b(bug|regression|crash|npe|leak)\b")
_SECURITY = re.compile(r"(?i)\b(cve-\d|vulnerab|security|xss|csrf|injection|authz|rbac|secret)\b")



def _ints(v) -> list[int]:
    out = []
    for x in v if isinstance(v, list) else [v]:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    return list(dict.fromkeys(out))


def _strs(v) -> list[str]:
    return [str(x) for x in (v if isinstance(v, list) else [v] if v else []) if isinstance(x, (str, int)) and str(x).strip()]


def _coerce(data) -> dict | None:
    """The model's changelog coerced to the expected shape; None when it is not usable."""
    if not isinstance(data, dict) or not isinstance(data.get("themes"), list):
        return None
    themes = []
    for t in data["themes"]:
        if not isinstance(t, dict) or not t.get("title"):
            continue
        items = []
        for i in t.get("items") or []:
            pr = (_ints(i.get("pr")) or [0])[0] if isinstance(i, dict) else 0
            if pr:
                items.append({"pr": pr, "type": i["type"] if i.get("type") in TYPES else "", "summary": str(i.get("summary") or "").strip(),
                              "verify": str(i.get("verify") or "").strip()})
        themes.append({"title": str(t["title"]).strip(), "summary": str(t.get("summary") or "").strip(), "items": items})
    breaking = [{"pr": (_ints(b.get("pr")) or [0])[0], "kind": str(b.get("kind") or "semantic"), "confidence": b["confidence"] if b.get("confidence") in _CONF else "low",
                 "summary": str(b.get("summary") or "").strip(), "evidence": str(b.get("evidence") or ""), "consumers": _strs(b.get("consumers")),
                 "migration": str(b.get("migration") or "")} for b in data.get("breaking") or [] if isinstance(b, dict)]
    tests = [{"team": str(t["team"]), "what": str(t["what"])} for t in data.get("tests") or [] if isinstance(t, dict) and t.get("team") and t.get("what")]
    impact = [{"pr": (_ints(i.get("pr")) or [0])[0], "functionality": str(i.get("functionality") or "").strip(), "apis": _strs(i.get("apis")),
               "depends_on": _strs(i.get("depends_on")), "tests": _strs(i.get("tests"))} for i in data.get("impact") or [] if isinstance(i, dict)]
    return {"themes": themes, "breaking": breaking, "tests": tests, "impact": [i for i in impact if i["pr"]]}


def load_model(reports_dir: Path) -> dict | None:
    """``reports/changelog_model.json`` coerced; None when absent, malformed or without themes."""
    try:
        return _coerce(json.loads((reports_dir / "changelog_model.json").read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return None


def classify_change(title: str, labels: list[str] | None = None) -> str:
    """feature | improvement | fix | security | platform | change | maintenance, from a conventional-commit prefix, labels and wording."""
    m = _PREFIX.match(title or "")
    if m and m.group(1).lower() in _PREFIX_TYPE:
        return _PREFIX_TYPE[m.group(1).lower()]
    text = f"{title} {' '.join(labels or [])}"
    if _SECURITY.search(text):
        return "security"
    if _MAINTENANCE.search(text):
        return "maintenance"
    return "fix" if _FIXISH.search(text) else "change"


def plain_title(title: str) -> str:
    """The PR title without its conventional-commit prefix and ticket key."""
    t = _PREFIX.sub("", title or "", count=1) if (m := _PREFIX.match(title or "")) and m.group(1).lower() in _PREFIX_TYPE else _TICKET.sub("", title or "", count=1)
    return t.strip() or (title or "").strip()


def _pr(n: int, url: str = "") -> str:
    return f"[#{n}]({url})" if url else f"#{n}"


def what_broke(kind: str, evidence: str, file: str = "") -> str:
    """One plain-language sentence for a breaking-change signal."""
    e = " ".join(evidence.split()) or file.rsplit("/", 1)[-1]   # escaping happens once, where the sentence is rendered
    return WHAT_BROKE.get(kind, "Possible incompatible change ({e})").format(e=e[:110])


def _breaking_rows(facts: dict, model: dict | None) -> list[dict]:
    """Breaking-change candidates, one row per (PR, kind, file) with the evidence of repeated hits collapsed into one sentence."""
    by_num = {r["number"]: r for r in facts["prs"]}
    groups: dict[tuple, dict] = {}
    for r in facts["prs"]:
        for s in r["signals"]:
            if s["confidence"] == "low" and s["kind"] != "declared_breaking":
                continue
            g = groups.setdefault((r["number"], s["kind"], s["file"]), {"pr": r["number"], "kind": s["kind"], "file": s["file"], "confidence": s["confidence"],
                                                                    "evidence": [], "consumers": r["blast"]["internal"], "migration": "", "summary": "", "source": "signal"})
            g["confidence"] = min(g["confidence"], s["confidence"], key=_CONF.index)
            if s["evidence"] not in g["evidence"]:
                g["evidence"].append(s["evidence"])
    rows = list(groups.values())
    for b in (model or {}).get("breaking", []):
        if b["pr"] not in by_num:
            continue
        match = next((g for g in rows if g["pr"] == b["pr"] and g["kind"] == b["kind"]), None)
        if match:
            match["summary"], match["migration"] = b["summary"] or match["summary"], b["migration"] or match["migration"]
            match["consumers"] = b["consumers"] or match["consumers"]
        else:
            rows.append({"pr": b["pr"], "kind": b["kind"], "file": "", "confidence": b["confidence"], "evidence": [b["evidence"]] if b["evidence"] else [],
                         "consumers": b["consumers"] or by_num[b["pr"]]["blast"]["internal"], "migration": b["migration"], "summary": b["summary"], "source": "model"})
    out = []
    for g in rows:
        r = by_num[g["pr"]]
        ev = "; ".join(g["evidence"][:4]) + (f" (+{len(g['evidence']) - 4} more)" if len(g["evidence"]) > 4 else "")
        out.append({"pr": g["pr"], "title": r["title"], "url": r["url"], "confidence": g["confidence"], "kind": g["kind"], "file": g["file"],
                    "what": g["summary"] or what_broke(g["kind"], ev, g["file"]), "evidence": ev, "consumers": g["consumers"], "teams": r["teams"][:2],
                    "migration": g["migration"] or TEST_HINTS.get(g["kind"], "")})
    out.sort(key=lambda b: (_CONF.index(b["confidence"]), -b["pr"]))
    return out


def _themes(facts: dict, model: dict | None) -> tuple[list[dict], list[dict]]:
    """``(themes, maintenance)``: the model's themes first, then every other PR grouped by owning team; chores are only counted."""
    by_num = {r["number"]: r for r in facts["prs"]}
    placed: set[int] = set()

    def item(r: dict, typ: str = "", summary: str = "", verify: str = "") -> dict:
        return {"pr": r["number"], "url": r["url"], "title": r["title"], "type": typ or classify_change(r["title"], r.get("labels")),
                "summary": summary or plain_title(r["title"]), "verify": verify, "team": (r["teams"] or [""])[0], "blast": r["blast"]["level"]}

    themes = []
    for t in (model or {}).get("themes", []):
        items = []
        for i in t["items"]:
            if i["pr"] in by_num and i["pr"] not in placed:
                placed.add(i["pr"])
                items.append(item(by_num[i["pr"]], i["type"], i["summary"], i["verify"]))
        if items:
            themes.append({"title": t["title"], "summary": t["summary"], "items": items, "source": "model"})
    rest: dict[str, list[dict]] = {}
    maintenance = []
    for r in facts["prs"]:
        if r["number"] in placed:
            continue
        it = item(r)
        if it["type"] == "maintenance":   # decided by title and labels: a bot-authored PR can still be a real change
            maintenance.append({"pr": r["number"], "url": r["url"], "title": r["title"]})
        else:
            rest.setdefault(it["team"] or "Other", []).append(it)
    label = "More changes" if themes else "Changes"
    for team, items in sorted(rest.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        themes.append({"title": f"{label}: {team}", "summary": "", "items": sorted(items, key=lambda i: -i["pr"]), "source": "facts"})
    return themes, maintenance


def _risk_rows(facts: dict, model: dict | None, items: dict[int, dict], breaking: list[dict]) -> list[dict]:
    """The high- and medium-risk PRs, riskiest first, each with what is changing, what it touches, what may break, who depends on it and what to test."""
    by_impact = {i["pr"]: i for i in (model or {}).get("impact", [])}
    broke: dict[int, list[str]] = {}
    for b in breaking:
        broke.setdefault(b["pr"], []).append(b["what"])
    rows = []
    for r in facts["prs"]:
        if r["blast"]["level"] == "low":
            continue
        m = by_impact.get(r["number"], {})
        depends = m.get("depends_on") or [f"{c['team']} ({c['symbol']})" for c in r["consumers"]]
        tests = [t["what"] for t in r["tests"]] + [t for t in m.get("tests", []) if t not in {x["what"] for x in r["tests"]}]
        rows.append({"pr": r["number"], "title": r["title"], "url": r["url"], "team": r["team"], "team_source": r["team_source"], "level": r["blast"]["level"],
                     "score": r["blast"].get("score", 0), "reasons": r["blast"]["reasons"][:5],
                     "functionality": m.get("functionality") or (items.get(r["number"]) or {}).get("summary") or plain_title(r["title"]),
                     "apis": m.get("apis") or r["surface"][:6], "depends_on": list(dict.fromkeys(depends))[:6], "breaking": broke.get(r["number"], []), "tests": tests[:5]})
    rows.sort(key=lambda x: (-_BLAST.index(x["level"]), -x["score"], -x["pr"]))
    return rows


def merge(facts: dict, model: dict | None) -> dict:
    model = _coerce(model) if model is not None else None
    themes, maintenance = _themes(facts, model)
    breaking = _breaking_rows(facts, model)
    summaries = {i["pr"]: i for t in themes for i in t["items"]}
    risky = {b["pr"] for b in breaking if b["confidence"] in ("high", "medium")}
    for i in summaries.values():
        i["breaking"] = i["pr"] in risky
    risk = _risk_rows(facts, model, summaries, breaking)
    chores = {m["pr"] for m in maintenance}
    summaries.update({m["pr"]: {"summary": plain_title(m["title"])} for m in maintenance})
    types: dict[str, dict[str, int]] = {}
    for r in facts["prs"]:
        t = summaries.get(r["number"], {}).get("type") or classify_change(r["title"], r.get("labels"))
        d = types.setdefault(r["team"], {})
        d[t] = d.get(t, 0) + 1
    teams = {}
    for t, st in facts["teams"].items():   # a team's notable changes: real changes before chores, then by blast radius
        owned = sorted((r for r in facts["prs"] if r["team"] == t and r["number"] in summaries),
                       key=lambda r: (r["number"] in chores, -_BLAST.index(r["blast"]["level"]), -r["number"]))
        teams[t] = {**st, "types": types.get(t, {}), "affected_by_others": (facts.get("consumed") or {}).get(t, 0),
                    "changes": [{"pr": r["number"], "url": r["url"], "summary": summaries[r["number"]]["summary"], "blast": r["blast"]["level"]} for r in owned[:3]]}
    tests: dict[tuple[str, str], list[int]] = {}
    for t in (model or {}).get("tests", []):
        tests.setdefault((t["team"], t["what"]), [])
    for row in risk:
        for r in (x for x in facts["prs"] if x["number"] == row["pr"]):
            for t in r["tests"]:
                tests.setdefault((t["team"], t["what"]), []).append(r["number"])
    for b in breaking:
        for team in b["consumers"] or b["teams"]:
            if b["migration"]:
                tests.setdefault((team, b["migration"]), []).append(b["pr"])
    levels = [r["blast"]["level"] for r in facts["prs"]]
    return {"mode": "model" if model is not None else "facts", "themes": themes, "maintenance": maintenance, "breaking_changes": breaking, "risk": risk, "teams": teams,
            "downstream": dict(sorted((facts.get("consumed") or {}).items(), key=lambda kv: -kv[1])),
            "tests": [{"team": t, "what": w, "prs": sorted(set(p))} for (t, w), p in sorted(tests.items())][:60], "meta": facts["meta"],
            "summary": {"changes": sum(len(t["items"]) for t in themes), "themes": len(themes), "maintenance": len(maintenance), "teams": len(teams),
                        "high": levels.count("high"), "medium": levels.count("medium"), "low": levels.count("low"),
                        "breaking_high": sum(b["confidence"] == "high" for b in breaking), "breaking_medium": sum(b["confidence"] == "medium" for b in breaking),
                        "candidates_low": sum(1 for r in facts["prs"] for s in r["signals"] if s["confidence"] == "low")}}


def _badges(level: str, breaking: bool) -> str:
    return "".join(f" · **{x}**" for x in ((level.upper() + " RISK",) if level in ("high", "medium") else ()) + (("BREAKING",) if breaking else ()))


def _list(items: list[str], limit: int = 4) -> str:
    return "; ".join(md_cell(x)[:90] for x in items[:limit]) + (f" (+{len(items) - limit} more)" if len(items) > limit else "")


def _risk_table(out: dict) -> list[str]:
    s = out["summary"]
    lines = ["### High-risk changes", "",
             f"*{s['high']} high and {s['medium']} medium risk of {s['high'] + s['medium'] + s['low']} PRs. Risk comes from evidence (sensitive areas, migrations, breaking signals, "
             "consumers, source size without tests, thin review), not from size alone.*", ""]
    if not out["risk"]:
        return lines + ["None: no PR reached medium risk.", ""]
    lines += ["| Risk | PR | Team | What is changing | Touches | May break | Depends on / test with |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for r in out["risk"][:60]:
        lines.append(f"| {r['level']} | {_pr(r['pr'], r['url'])} {md_cell(plain_title(r['title']))[:50]} | {md_cell(r['team'] or '?')} | {md_cell(r['functionality'])[:140]} | "
                     f"{_list(r['apis'], 3)} | {_list(r['breaking'], 2) or 'none found'} | {_list(r['depends_on'], 3) or 'no other team found'} |")
    if len(out["risk"]) > 60:
        lines.append(f"| | | | {len(out['risk']) - 60} more medium-risk PRs are in `changelog.json` | | | |")
    lines += ["", "#### Details of the highest-risk PRs", ""]
    for r in [x for x in out["risk"] if x["level"] == "high"][:30]:
        lines += [f"**{_pr(r['pr'], r['url'])} {md_cell(plain_title(r['title']))[:90]}** · {md_cell(r['team'] or '?')}" + _badges(r["level"], bool(r["breaking"])),
                  f"- Changing: {md_cell(r['functionality'])}",
                  f"- Why {r['level']}: {_list(r['reasons'], 5)}"]
        lines += [f"- Touches: {_list(r['apis'], 6)}"] if r["apis"] else []
        lines += [f"- May break: {_list(r['breaking'], 3)}"] if r["breaking"] else []
        lines += [f"- Depends on: {_list(r['depends_on'], 6)}"] if r["depends_on"] else []
        lines += [f"- Test: {_list(r['tests'], 4)}"] if r["tests"] else []
        lines.append("")
    return lines


def _changelog_md(out: dict, heading: str) -> str:
    s, m = out["summary"], out["meta"]
    lines = [heading, "", f"*{s['changes']} change(s) in {s['themes']} group(s)" + (f" and {s['maintenance']} maintenance PR(s)" if s["maintenance"] else "")
             + f" across {m['prs']} PRs.*", ""]
    if not out["themes"] and not out["maintenance"]:
        return "\n".join(lines + ["No merged PRs in this audit.", ""])
    lines += _risk_table(out) + ["### Changes", ""]
    for t in out["themes"]:
        lines += [f"#### {md_cell(t['title'])}", ""]
        lines += [md_cell(t["summary"]), ""] if t["summary"] else []
        for i in t["items"]:
            lines.append(f"- **{TYPES.get(i['type'], 'Changed')}**: {md_cell(i['summary'])} ({_pr(i['pr'], i['url'])})" + (f" · {md_cell(i['team'])}" if i["team"] else "")
                         + _badges(i["blast"], i.get("breaking", False)))
            lines += [f"  - Verify: {md_cell(i['verify'])}"] if i["verify"] else []
        lines.append("")
    if out["maintenance"]:
        links = ", ".join(_pr(x["pr"], x["url"]) for x in out["maintenance"][:60])
        lines += ["#### Maintenance", "", f"Dependency bumps, tests, docs, CI and other chores: {links}" + (f" and {len(out['maintenance']) - 60} more" if len(out["maintenance"]) > 60 else ""), ""]
    lines += ["### Breaking-change candidates", ""]
    if not out["breaking_changes"]:
        return "\n".join(lines + ["None found: no declared breaking change and no medium or high confidence signal in the PRs examined.", ""])
    lines += ["| Confidence | What may break | PR | Affected | What to do |", "| --- | --- | --- | --- | --- |"]
    for b in out["breaking_changes"][:40]:
        pr = f"{_pr(b['pr'], b['url'])} {md_cell(plain_title(b['title']))[:70]}"
        lines.append(f"| {b['confidence']} | {md_cell(b['what'])[:260]} | {pr} | {md_cell(', '.join(b['consumers'] or b['teams']) or 'unknown')} | {md_cell(b['migration'])[:200]} |")
    lines += ["", f"*{len(out['breaking_changes'])} candidate(s). They are a review aid, not a gate: heuristics over the diffs read plus a model's judgement.*", ""]
    return "\n".join(lines)


def _ratio(types: dict[str, int]) -> str:
    return f"{types.get('feature', 0) + types.get('improvement', 0)}:{types.get('fix', 0)}"


def _blast_md(out: dict, heading: str) -> str:
    m = out["meta"]
    order = sorted(out["teams"].items(), key=lambda kv: (-kv[1]["high_blast"], -kv[1]["medium_blast"], -kv[1]["prs"], kv[0]))
    lines = [heading, "", "| Team | PRs | High | Medium | Breaking | Source LOC | Code owners | Notable changes |", "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for t, st in order:
        notable = "; ".join(f"{_pr(c['pr'], c['url'])} {md_cell(c['summary'])[:80]}" for c in st["changes"])
        lines.append(f"| {md_cell(t)} | {st['prs']} | {st['high_blast']} | {st['medium_blast']} | {st['breaking_candidates']} | {st['src_loc']} | "
                     f"{_list(st['code_owners'], 3) or '-'} | {notable} |")
    lines += ["", "### Team delivery metrics", "", "| Team | Changes : fixes | Lead time p50 | No substantive review | Reverts / hotfixes | Affected by other teams' PRs |",
              "| --- | --- | --- | --- | --- | --- |"]
    for t, st in order:
        lead = f"{st['lead_hours_p50']:g} h" if st["lead_hours_p50"] is not None else "-"
        lines.append(f"| {md_cell(t)} | {_ratio(st['types'])} | {lead} | {st['unreviewed']} of {st['prs']} | {st['defects']} | {st['affected_by_others']} |")
    if out["tests"]:
        lines += ["", "### Suggested tests", "", "| Team | Test | PRs |", "| --- | --- | --- |"]
        lines += [f"| {md_cell(t['team'])} | {md_cell(t['what'])} | {', '.join('#' + str(p) for p in t['prs'][:6])} |" for t in out["tests"]]
    lines += ["", "### How this was computed", "",
              "- Team: the Jira Eng Scrum Team of the linked issue; else the PR author's team; else the CODEOWNERS group owning most files; else a `team/` label; else the top-level "
              f"directory. Code owners are shown separately ({m['codeowners_rules']} CODEOWNERS rules). {m['note']}",
              "- Risk: source lines and modules only (tests, docs, lock and generated files are excluded); auth, security, billing and SRE source paths, database migrations, "
              "breaking-change signals and public contracts used by other teams are always high; otherwise points for size, spread, consumers, missing tests, thin review, "
              "reverts, failed CI, urgent Jira priority and release branches.",
              f"- Breaking changes: diff heuristics for the top {m['diff_limit']} PRs by priority ({m['diff_prs']} read, {len(m['diff_errors'])} failed to fetch), path-only candidates for the rest, "
              "declared breaking changes in titles, bodies and labels." + (f" {m['files_truncated_prs']} PR(s) have more files than the tracker returned." if m["files_truncated_prs"] else ""), ""]
    return "\n".join(lines)


def render_markdown(out: dict, heading: str = "## Changelog & Blast Radius") -> str:
    """Both documents as one section (the audit report)."""
    return f"{heading}\n\n{_changelog_md(out, '### Changelog')}\n\n{_blast_md(out, '### Blast radius by team')}"


def digest_line(out: dict) -> str:
    """One Slack line ("" when there is nothing to say)."""
    s = out["summary"]
    if not (out["themes"] or out["maintenance"]):
        return ""
    n = s["breaking_high"] + s["breaking_medium"]
    top = out["breaking_changes"][0] if out["breaking_changes"] else None
    return (f"{s['changes']} change(s) in {s['themes']} group(s) · {s['high']} high and {s['medium']} medium risk · {n} breaking-change candidate{'s' if n != 1 else ''} "
            f"({s['breaking_high']} high confidence)" + (f" · first: {top['what'][:90]} (PR #{top['pr']})" if top else ""))


def write_outputs(out: dict, reports_dir: Path, label: str) -> str:
    """changelog.json, changelog.{md,html} and blast_radius.{md,html}; returns the combined markdown section for the main report."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "changelog.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    write_markdown_report(reports_dir, "changelog", f"Changelog -- {label}", _changelog_md(out, "## Changelog"))
    write_markdown_report(reports_dir, "blast_radius", f"Blast radius -- {label}", _blast_md(out, "## Blast radius by team"))
    return render_markdown(out)
