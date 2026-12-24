"""ai.txt probe (Spawning format): file-type based AI training opt-outs."""

from __future__ import annotations

import re
from typing import Any, ClassVar

from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import EmptyParams
from source_discovery.core.urls import origin_of
from source_discovery.verification.base import Probe, ProbeContext

_TEXT_PATTERNS = ("*.txt", "*.html", "*.htm", "*.pdf", "*.doc", "*.docx", "*.md", "*.xml", "*.json")
_IMAGE_PATTERNS = ("*.jpg", "*.jpeg", "*.png", "*.gif", "*.webp", "*.svg", "*.bmp", "*.tiff")


def parse_ai_txt(text: str) -> dict[str, Any]:
    agents: list[str] = []
    allow: list[str] = []
    disallow: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key in ("user-agent", "useragent"):
            agents.append(value)
        elif key == "allow" and value:
            allow.append(value)
        elif key == "disallow" and value:
            disallow.append(value)
    disallow_all = any(p in ("/", "*", "/*") for p in disallow)
    disallowed = {p.lower() for p in disallow}
    allowed = {p.lower() for p in allow}

    def remaining(patterns: tuple[str, ...]) -> list[str]:
        reserved = set(patterns) if disallow_all else disallowed & set(patterns)
        return sorted(reserved - allowed)

    text_reserved = remaining(_TEXT_PATTERNS)
    image_reserved = remaining(_IMAGE_PATTERNS)
    return {
        "agents": agents[:20],
        "allow": allow[:100],
        "disallow": disallow[:100],
        "disallow_all": disallow_all,
        "text_disallowed": bool(text_reserved),
        "text_disallowed_patterns": text_reserved,
        "images_disallowed": bool(image_reserved),
        "images_disallowed_patterns": image_reserved,
    }


class AiTxtProbe(Probe):
    """Fetches /ai.txt and records disallowed file types."""

    name: ClassVar[str] = "ai_txt"
    provides: ClassVar[str] = "ai_txt"
    version: ClassVar[str] = "1.0.0"
    Params = EmptyParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        url = origin_of(ctx.source.uri) + "/ai.txt"
        result, ref = await ctx.fetch(url, max_bytes=256_000, headers={"Accept": "text/plain"})
        data: dict[str, Any] = {"url": url, "status": result.status, "found": False, "error": result.error}
        text = result.text() if result.ok and result.content else ""
        looks_plain = (result.media_type or "text/plain").startswith("text/plain") or not re.match(r"\s*<", text[:200])
        if result.ok and text and looks_plain and re.search(r"(?im)^\s*(user-agent|disallow|allow)\s*:", text):
            data.update({"found": True, **parse_ai_txt(text)})
        else:
            ref = None
        return self.draft(ctx, data, subject=url, artifacts=[ref])
