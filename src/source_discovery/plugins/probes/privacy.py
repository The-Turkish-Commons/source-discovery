"""Privacy probe: counts personal-data patterns in sampled text (examples are masked).

Detectors are configurable regular expressions with optional checksum validators
(``luhn`` for payment cards, ``iban`` (ISO 13616 mod-97), ``tckn`` for Turkish identity
numbers). Raw matches are never stored, only counts and masked examples.
"""

from __future__ import annotations

import re
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Probe, ProbeContext


def luhn_valid(value: str) -> bool:
    digits = [int(c) for c in value if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for index, digit in enumerate(reversed(digits)):
        if index % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def iban_valid(value: str) -> bool:
    compact = re.sub(r"\s+", "", value).upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{10,30}", compact):
        return False
    rearranged = compact[4:] + compact[:4]
    numeric = "".join(str(int(ch, 36)) for ch in rearranged)
    return int(numeric) % 97 == 1


def tckn_valid(value: str) -> bool:
    digits = [int(c) for c in value if c.isdigit()]
    if len(digits) != 11 or digits[0] == 0:
        return False
    odd = sum(digits[0:9:2])
    even = sum(digits[1:8:2])
    if (odd * 7 - even) % 10 != digits[9]:
        return False
    return sum(digits[:10]) % 10 == digits[10]


VALIDATORS = {"luhn": luhn_valid, "iban": iban_valid, "tckn": tckn_valid}


class Detector(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    pattern: str
    validator: Literal["none", "luhn", "iban", "tckn"] = "none"
    ignore_case: bool = False
    enabled: bool = True


#: Card numbers as they are written: an issuer prefix (Visa, Mastercard, Amex, Discover,
#: JCB, UnionPay, Troy) and 4-4-4-4 (Amex: 4-6-5) digits with one consistent separator.
#: Any long digit run passes the Luhn check one time in ten, so the format matters.
PAYMENT_CARD_PATTERN = (
    r"(?<![\w.,/-])(?:"
    r"(?:4\d{3}|5[1-5]\d{2}|2(?:22[1-9]|2[3-9]\d|[3-6]\d{2}|7[01]\d|720)|6(?:011|5\d{2}|4[4-9]\d)|"
    r"9792|35(?:2[89]|[3-8]\d)|62\d{2})([ -]?)\d{4}\1\d{4}\1\d{4}"
    r"|3[47]\d{2}([ -]?)\d{6}\2\d{5}"
    r")(?!\w|[ .,/-]\d)"
)

DEFAULT_DETECTORS = [
    Detector(name="email", pattern=r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}"),
    Detector(name="phone", pattern=r"(?<![\w+])\+\d{1,3}[\s.\-]?\(?\d{1,4}\)?(?:[\s.\-]?\d{2,4}){2,4}(?!\d)"),
    Detector(name="payment_card", pattern=PAYMENT_CARD_PATTERN, validator="luhn"),
    Detector(name="iban", pattern=r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,3})?\b", validator="iban"),
]

_PRIVACY_LINK = re.compile(
    r"privacy|gizlilik|kvkk|kişisel veri|aydınlatma metni|datenschutz|"
    r"confidentialité|privacidad|privacy-policy",
    re.IGNORECASE,
)
_UGC_PATH = re.compile(
    r"/(?:forum|forums|topic|thread|konu|profile|profil|user|users|member|members|"
    r"uye|comments?|yorum)(?:/|$|\?)",
    re.IGNORECASE,
)
_UGC_GENERATORS = ("phpbb", "vbulletin", "discourse", "xenforo", "mybb", "smf", "invision")


def mask(value: str) -> str:
    """Keep the first and last character of each alphanumeric run."""

    def repl(match: re.Match[str]) -> str:
        token = match.group(0)
        if len(token) <= 2:
            return "*" * len(token)
        return token[0] + "*" * (len(token) - 2) + token[-1]

    return re.sub(r"[A-Za-z0-9]+", repl, value)


class PrivacyParams(Params):
    detectors: list[Detector] = Field(default_factory=lambda: list(DEFAULT_DETECTORS))
    extra_detectors: list[Detector] = Field(default_factory=list)
    max_examples: int = 3
    sample_pages: int | None = None


class PrivacyProbe(Probe):
    """Measures the density of personal data patterns and user-generated content signals."""

    name: ClassVar[str] = "privacy"
    provides: ClassVar[str] = "privacy"
    version: ClassVar[str] = "1.0.0"
    Params = PrivacyParams
    params: PrivacyParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        samples = await ctx.samples(self.params.sample_pages)
        meta = await ctx.require("html_meta")
        detectors = [d for d in [*self.params.detectors, *self.params.extra_detectors] if d.enabled]
        texts = [s.text for s in samples if s.text]
        chars = sum(len(t) for t in texts)
        results: dict[str, Any] = {}
        total = 0
        for detector in detectors:
            pattern = re.compile(detector.pattern, re.IGNORECASE if detector.ignore_case else 0)
            validator = VALIDATORS.get(detector.validator)
            seen: set[str] = set()
            examples: list[str] = []
            for text in texts:
                for match in pattern.finditer(text):
                    value = match.group(0).strip()
                    if validator is not None and not validator(value):
                        continue
                    if value in seen:
                        continue
                    seen.add(value)
                    if len(examples) < self.params.max_examples:
                        examples.append(mask(value))
            count = len(seen)
            total += count
            results[detector.name] = {
                "count": count,
                "per_10k_chars": round(count / chars * 10_000, 3) if chars else 0.0,
                "examples": examples,
            }
        privacy_policy = None
        ugc_signals: list[str] = []
        document = await ctx.document()
        if document is not None:
            for anchor in document.anchors:
                if anchor.url and (_PRIVACY_LINK.search(anchor.text or "") or _PRIVACY_LINK.search(anchor.url)):
                    privacy_policy = anchor.url
                    break
            ugc_links = sum(1 for u in document.internal_links() if _UGC_PATH.search(u))
            if ugc_links >= 5:
                ugc_signals.append(f"{ugc_links} links to forum/profile/comment pages")
        if meta is not None and not meta.is_error:
            generators = " ".join(meta.data.get("generator", [])).lower()
            for name in _UGC_GENERATORS:
                if name in generators:
                    ugc_signals.append(f"forum software: {name}")
        data: dict[str, Any] = {
            "pages": len(samples),
            "scope": ctx.scope,
            "basis": "content" if any(s.kind == "content" for s in samples) else "pages",
            "chars": chars,
            "detectors": results,
            "total": total,
            "density_per_10k": round(total / chars * 10_000, 3) if chars else 0.0,
            "privacy_policy": privacy_policy,
            "ugc_signals": ugc_signals,
            "ugc_score": min(1.0, 0.5 * len(ugc_signals)),
        }
        derived = [meta.id] if meta else []
        return self.draft(
            ctx,
            data,
            artifacts=[s.artifact for s in samples],
            derived_from=derived,
            method="heuristic",
            confidence=min(1.0, chars / 5000) if chars else 0.0,
        )
