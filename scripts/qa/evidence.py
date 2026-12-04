"""Evidence for the QA report: Gate 2 (a PASS needs recorded proof), a clean evidence folder per render, self-contained HTML."""

from __future__ import annotations

import base64
import re
import shutil
from collections import Counter
from pathlib import Path

from scripts.qa.model import AUTOMATED_TYPES, whole_token, expected_http_codes

EMBED_PER_FILE = 300_000   # bytes: larger images stay links
EMBED_TOTAL = 3_000_000    # bytes of images inlined into one report
_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
_SRC = re.compile(r'src="(evidence/[^"]+)"')
_EXCHANGE = re.compile(r"^HTTP ([1-5]\d\d)\b")  # the ``observed`` text helpers.sh records for a response
_TEXT_KEYS = ("message", "observed", "command")


def by_case(records: list[dict]) -> dict[str, list[dict]]:
    """Group result records by case id."""
    grouped: dict[str, list[dict]] = {}
    for r in records:
        grouped.setdefault(r["case"], []).append(r)
    return grouped


def has_proof(records: list[dict]) -> bool:
    """A record holds something a reader can check: a screenshot, an evidence file, a response or command output."""
    return any(r.get("screenshot") or r.get("evidence") or (r.get("observed") and not r["observed"].startswith("HTTP 0")) or r.get("command")
               for r in records)


def _missing(case: dict, records: list[dict]) -> str:
    """Why the recorded evidence cannot back a PASS of this case (empty when it can)."""
    kind = case.get("type")
    codes = expected_http_codes(case)
    seen = Counter(m.group(1) for r in records if (m := _EXCHANGE.match(r.get("observed", ""))))
    if codes:
        short = [f"{code} x{need} (seen x{seen[code]})" for code, need in codes.items() if seen[code] < need]
        if short:
            return f"the exchange log lacks HTTP {', '.join(short)}"
    elif kind == "API" and not seen:
        return "no HTTP exchange was recorded"
    elif kind == "UI" and not any(r.get("screenshot") for r in records):
        return "no screenshot was recorded"
    elif kind in ("CLI", "UNIT") and not has_proof(records):
        return "no command or output was recorded"
    text = " ".join(str(r.get(k, "")) for r in records for k in _TEXT_KEYS)
    absent = [k for k in case.get("required_checkpoints", []) if not whole_token(k).search(text)]
    return f"required checkpoint(s) {', '.join(absent)} not recorded" if absent else ""


def unproven(plan: dict, outcomes: dict[str, dict], records: list[dict]) -> dict[str, str]:
    """Gate 2: automated cases recorded as PASS whose evidence does not back it, with the reason. Such a PASS is not accepted."""
    grouped = by_case(records)
    found = {c["id"]: _missing(c, grouped.get(c["id"], [])) for c in plan.get("cases", [])
             if c.get("id") and c.get("type") in AUTOMATED_TYPES and outcomes.get(c["id"], {}).get("outcome") == "pass"}
    return {cid: why for cid, why in found.items() if why}


def reset(out_dir: Path) -> None:
    """Remove evidence copied by an earlier render of this report: a rerun replaces it instead of piling up ``name-2.png``."""
    shutil.rmtree(out_dir / "evidence", ignore_errors=True)


def embed_images(html: str, out_dir: Path, per_file: int = EMBED_PER_FILE, total: int = EMBED_TOTAL) -> str:
    """Inline small evidence images as data URIs so ``report.html`` can be shared on its own; big ones stay links."""
    used = 0

    def swap(m: re.Match) -> str:
        nonlocal used
        rel = m.group(1)
        path = (out_dir / rel)
        mime = _MIME.get(path.suffix.lower())
        try:
            if not mime or not path.resolve().is_relative_to((out_dir / "evidence").resolve()) or not path.is_file():
                return m.group(0)
            size = path.stat().st_size
            if size > per_file or used + size > total:
                return m.group(0)
            used += size
            return f'src="data:{mime};base64,{base64.b64encode(path.read_bytes()).decode("ascii")}"'
        except OSError:
            return m.group(0)

    return _SRC.sub(swap, html)
