import re
from datetime import datetime, timezone
from typing import List, Optional

_ANGLE = re.compile(r"[<>]")


def utcnow() -> datetime:
    """Naive UTC datetime (all DB timestamps are naive UTC)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def clean_title(text: Optional[str]) -> str:
    """YouTube titles: max 100 chars, no < or >."""
    return " ".join(_ANGLE.sub("", text or "").split())[:100]


def clean_description(text: Optional[str]) -> str:
    """YouTube descriptions: max 5000 bytes, no < or >."""
    text = _ANGLE.sub("", (text or "").replace("\r\n", "\n").replace("\r", "\n")).strip()
    raw = text.encode("utf-8")
    if len(raw) > 4900:
        text = raw[:4900].decode("utf-8", "ignore")
    return text


def parse_tags(raw: Optional[str]) -> List[str]:
    """Split a comma/newline separated string into YouTube-safe tags (~500 char total limit)."""
    out: List[str] = []
    seen = set()
    total = 0
    for part in re.split(r"[,\n]", raw or ""):
        tag = " ".join(_ANGLE.sub("", part).split()).lstrip("#").strip()[:50]
        if not tag or tag.lower() in seen:
            continue
        cost = len(tag) + (2 if " " in tag else 0) + 1
        if total + cost > 480:
            break
        out.append(tag)
        seen.add(tag.lower())
        total += cost
    return out


def parse_utc(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 string (e.g. 2026-11-29T15:00:00Z) into a naive UTC datetime."""
    try:
        parsed = datetime.fromisoformat((value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed.replace(microsecond=0)


def safe_next(target: Optional[str], default: str) -> str:
    """Only allow same-site relative redirects."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return default
