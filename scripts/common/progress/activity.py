"""Activity feed: PR events and ticket comments in one newest-first list for ``dashboard.components.feed``."""

from __future__ import annotations

from datetime import datetime, timezone

from scripts.common.actors import is_bot

_PHRASE = {"merged": "merged", "approved": "approved", "reviewed": "reviewed", "authored": "opened", "bugs": "filed"}
_TONE = {"merged": "success", "approved": "success", "bugs": "warning"}
CLIP = 140


def _parse(when: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def ago(now: datetime, when: str) -> str:
    """``now`` / ``5m`` / ``3h`` / ``2d`` since ``when``; "—" when the time cannot be read."""
    t = _parse(when)
    if t is None:
        return "—"
    minutes = int((now - t).total_seconds() // 60)
    return "now" if minutes < 1 else f"{minutes}m" if minutes < 60 else f"{minutes // 60}h" if minutes < 1440 else f"{minutes // 1440}d"


def _who(name: str) -> str:
    return f"{name} (bot)" if is_bot(name) else name


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= CLIP else text[:CLIP - 1] + "…"


def feed(events: list[dict], comments: list[dict], now: datetime, limit: int = 30) -> list[dict]:
    """Newest-first items ``{when, who, text, tone}``; ``comments`` are ``{key, author, text, created}``. Unreadable times are dropped."""
    items = []
    for e in events:
        if (t := _parse(e.get("when", ""))) is not None:
            items.append((t, {"who": _who(e.get("who", "")), "text": f"{_PHRASE.get(e.get('kind'), e.get('kind', ''))} {e.get('ref', '')} {e.get('title', '')}".strip(),
                              "tone": _TONE.get(e.get("kind"), "info")}))
    for c in comments:
        if (t := _parse(c.get("created", ""))) is not None:
            items.append((t, {"who": _who(c.get("author", "")), "text": _clip(f"commented on {c.get('key', '')}: {c.get('text', '')}"), "tone": "info"}))
    items.sort(key=lambda x: x[0], reverse=True)
    return [{"when": ago(now, t.isoformat()), **item} for t, item in items[:limit]]
