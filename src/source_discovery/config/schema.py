"""Profile schema.

A profile is a YAML/JSON document validated by :class:`Profile`. Every section is
optional; defaults give a small, polite, general-purpose configuration. Plugin
parameters are validated by the plugins themselves when they are instantiated.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from source_discovery import __version__

__all__ = [
    "ClassificationConfig",
    "CriterionConfig",
    "DataConfig",
    "DiscoveryConfig",
    "EvidenceConfig",
    "HttpConfig",
    "PluginInstance",
    "PluginsConfig",
    "PrioritizationConfig",
    "Profile",
    "ProfileMeta",
    "ReportingConfig",
    "VerificationConfig",
    "parse_duration",
    "parse_size",
]

DEFAULT_USER_AGENT = f"SourceDiscoveryBot/{__version__} (+https://github.com/The-Turkish-Commons/source-discovery)"


def parse_size(value: Any) -> int:
    """Parse ``"5MB"``, ``"512 KiB"`` or an integer number of bytes."""
    if isinstance(value, bool):
        raise ValueError("size must be a number or a string such as '5MB'")
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError(f"size must not be negative: {value!r}")
        return int(value)
    text = str(value).strip().lower().replace(" ", "")
    units = {
        "b": 1,
        "k": 1000,
        "kb": 1000,
        "kib": 1024,
        "m": 1000**2,
        "mb": 1000**2,
        "mib": 1024**2,
        "g": 1000**3,
        "gb": 1000**3,
        "gib": 1024**3,
    }
    number = text.rstrip("abcdefghijklmnopqrstuvwxyz")
    unit = text[len(number) :] or "b"
    if unit not in units or not number:
        raise ValueError(f"invalid size {value!r}")
    try:
        amount = float(number)
    except ValueError:
        raise ValueError(f"invalid size {value!r}") from None
    if amount < 0 or amount != amount:
        raise ValueError(f"invalid size {value!r}")
    return int(amount * units[unit])


def parse_duration(value: Any) -> float:
    """Parse ``"30d"``, ``"12h"``, ``"15m"``, ``"10s"`` or seconds into seconds."""
    if isinstance(value, bool):
        raise ValueError("duration must be a number or a string such as '30d'")
    if isinstance(value, (int, float)):
        seconds = float(value)
    else:
        text = str(value).strip().lower().replace(" ", "")
        units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
        try:
            seconds = float(text[:-1]) * units[text[-1]] if text and text[-1] in units else float(text)
        except ValueError:
            raise ValueError(f"invalid duration {value!r}; use e.g. '30s', '15m', '12h' or '30d'") from None
    if seconds < 0 or seconds != seconds:
        raise ValueError(f"duration must not be negative: {value!r}")
    return seconds


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)


class PluginInstance(_Section):
    """A configured plugin instance."""

    id: str | None = Field(default=None, description="Instance id; defaults to the plugin name.")
    plugin: str | None = Field(
        default=None, description="Registered plugin name or 'module:Class'; defaults to the id."
    )
    enabled: bool = True
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _defaults(self) -> PluginInstance:
        if not self.id and not self.plugin:
            raise ValueError("a plugin instance needs an 'id' or a 'plugin'")
        if not self.id:
            self.id = str(self.plugin).rsplit(":", 1)[-1]
        if not self.plugin:
            self.plugin = self.id
        return self

    @property
    def instance_id(self) -> str:
        return str(self.id)

    @property
    def ref(self) -> str:
        return str(self.plugin)


class ProfileMeta(_Section):
    name: str = "unnamed"
    description: str = ""
    version: str = "1"
    maintainer: str | None = None
    tags: list[str] = Field(default_factory=list)


class HttpConfig(_Section):
    user_agent: str = DEFAULT_USER_AGENT
    api_user_agent: str | None = Field(
        default=None,
        description=(
            "User agent for API requests (discovery back-ends, platform APIs): these are documented "
            "programmatic interfaces, not crawling, and some (Zenodo, DOAJ) refuse user agents "
            "containing 'Bot'. Default: the user agent without 'Bot' in its product token "
            "('SourceDiscovery/x.y.z (…)')."
        ),
    )
    robots_agent: str = Field(default="SourceDiscoveryBot", description="Product token used for robots.txt matching.")
    accept_language: str | None = Field(
        default="auto",
        description=(
            "Accept-Language header: sites that negotiate the language serve the wanted one. 'auto': "
            "built from vars.languages (none without them); null or '' to send none."
        ),
    )
    contact: str | None = Field(default=None, description="Contact URL or address added to the user agent.")
    timeout: float = 20.0
    connect_timeout: float = 10.0
    max_bytes: int = 5_000_000
    max_redirects: int = 5
    retries: int = 2
    backoff: float = 1.5
    max_retry_after: float = 120.0
    per_host_delay: float = 1.0
    host_delays: dict[str, float] = Field(
        default_factory=dict,
        description=(
            "Longer delays for some hosts, e.g. {zenodo.org: 3.0} where another program on the same "
            "machine also sends requests to it; never shorter than per_host_delay."
        ),
    )
    per_host_concurrency: int = 1
    max_concurrency: int = 8
    respect_robots: bool = Field(
        default=True, description="Obey robots.txt for verification fetches. Disable only for your own sites."
    )
    respect_robots_for_apis: bool = Field(
        default=False,
        description="Also apply robots.txt to documented discovery APIs (CKAN, Zenodo, …).",
    )
    respect_crawl_delay: bool = True
    max_crawl_delay: float = 30.0
    block_private_networks: bool = True
    allow_private_hosts: list[str] = Field(
        default_factory=list,
        description="Host patterns exempt from block_private_networks, e.g. a local SearXNG at '127.0.0.1'.",
    )
    verify_tls: bool = True
    trust_env: bool = Field(default=True, description="Honour HTTP(S)_PROXY environment variables.")
    cache: bool = Field(
        default=True, description="Share responses within a run (the probes of a source ask for the same URLs)."
    )
    cache_mb: float = Field(
        default=48,
        ge=0,
        description=(
            "Memory for shared responses; the least recently used are dropped first, and a response "
            "larger than a quarter of it is not kept. The cache lives as long as the run."
        ),
    )
    headers: dict[str, str] = Field(default_factory=dict)
    headers_by_host: dict[str, dict[str, str]] = Field(default_factory=dict)

    @field_validator("max_bytes", mode="before")
    @classmethod
    def _size(cls, value: Any) -> int:
        return parse_size(value)

    @property
    def full_user_agent(self) -> str:
        return self._with_contact(self.user_agent)

    @property
    def full_api_user_agent(self) -> str:
        agent = self.api_user_agent or re.sub(r"^(\S*?)Bot(?=/|\s|$)", r"\1", self.user_agent, count=1)
        return self._with_contact(agent or self.user_agent)

    def _with_contact(self, agent: str) -> str:
        if self.contact and self.contact not in agent:
            return f"{agent} contact: {self.contact}"
        return agent


class DataConfig(_Section):
    licenses: list[str | dict[str, Any]] = Field(default_factory=list)
    ai_agents: list[str | dict[str, Any]] = Field(default_factory=list)
    stopwords: dict[str, list[str]] | list[str | dict[str, Any]] = Field(default_factory=dict)
    public_suffixes: list[str] = Field(default_factory=list)
    replace: dict[str, bool] = Field(default_factory=dict)


class PluginsConfig(_Section):
    modules: list[str] = Field(default_factory=list)
    paths: list[str] = Field(default_factory=list)
    allow_module_refs: bool = True


class DiscovererConfig(PluginInstance):
    max_candidates: int | None = None
    unit: Literal["keep", "site", "page"] | None = Field(
        default=None, description="Normalise candidates to site roots, pages, or keep as emitted."
    )
    kind: str | None = Field(default=None, description="Override the kind of emitted candidates.")
    priority_hint: float | None = None


class DiscoveryConfig(_Section):
    enabled: bool = True
    max_candidates: int = Field(default=1000, description="New sources per run, shared by all discoverers.")
    reserve_share: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description=(
            "Share of max_candidates kept for the discoverers that have not run yet, split equally "
            "among them, so that the first ones cannot use up the whole budget."
        ),
    )
    concurrency: int = 2
    unit: Literal["keep", "site", "page"] = "keep"
    include_hosts: list[str] = Field(default_factory=list)
    exclude_hosts: list[str] = Field(default_factory=list)
    include_kinds: list[str] = Field(default_factory=list)
    exclude_url_patterns: list[str] = Field(default_factory=list)
    exclude_uri_files: list[str] = Field(
        default_factory=list,
        description=(
            "Files listing sources to leave out, one URI per line ('#' starts a comment): those "
            "already taken or judged elsewhere, such as the records of earlier releases."
        ),
    )
    store_responses: bool = Field(
        default=True, description="Archive raw discovery API responses in the evidence store."
    )
    discoverers: list[DiscovererConfig] = Field(default_factory=list)


class CriterionConfig(PluginInstance):
    applies_when: Any = Field(default=None, description="Condition; the criterion is skipped when false.")
    description: str = ""


class RenderConfig(_Section):
    """Rendering JavaScript pages in a headless browser (the ``render`` extra)."""

    enabled: bool = Field(
        default=True,
        description=(
            "Render pages whose text is written by scripts. Needs the 'render' extra and a browser "
            "('playwright install chromium'); without them such pages are reported as unrendered."
        ),
    )
    mode: Literal["auto", "always", "never"] = Field(
        default="auto",
        description="auto: only pages that look like an application shell; always: every HTML page; never.",
    )
    hosts: list[str] = Field(default_factory=list, description="Host patterns whose pages are always rendered.")
    min_text_chars: int = Field(
        default=300, ge=0, description="A page with less visible text, and scripts, may be an application shell."
    )
    timeout: float = Field(default=30.0, gt=0, description="Seconds to load a page.")
    idle_timeout: float = Field(
        default=6.0, ge=0, description="Seconds to wait for the page's network to fall quiet once loaded."
    )
    max_pages: int = Field(
        default=6, ge=0, description="Pages rendered per source: the landing page, its language version and samples."
    )
    max_requests: int = Field(default=80, ge=1, description="Requests one rendered page may make.")
    concurrency: int = Field(default=2, ge=1, description="Pages rendered at the same time (all sources).")
    close_after: float = Field(
        default=60.0,
        ge=0,
        description=(
            "Seconds without a page to render after which the browser is closed, freeing its memory; "
            "it starts again when a page needs it. 0 keeps it open until verification ends."
        ),
    )
    block_resources: list[str] = Field(
        default_factory=lambda: ["image", "media", "font", "stylesheet"],
        description="Resource types not loaded: they hold no text.",
    )
    executable_path: str | None = Field(default=None, description="A Chromium binary other than Playwright's.")


class OcrConfig(_Section):
    """Reading scanned pages (PDFs without a text layer) with Tesseract and Poppler's pdftoppm."""

    enabled: bool = Field(
        default=True,
        description=(
            "Read the scanned pages of PDFs without a text layer. Needs the programs tesseract and "
            "pdftoppm and a Tesseract model of the wanted languages; without them such PDFs are "
            "reported as needing OCR."
        ),
    )
    languages: list[str] = Field(
        default_factory=list,
        description="Tesseract models to read with (tur, eng, script/Arabic …); empty: the profile's languages.",
    )
    max_pages: int = Field(
        default=3, ge=1, description="Pages read per document, spread over it; the others are extrapolated."
    )
    dpi: int = Field(default=200, ge=50, le=600, description="Resolution the pages are drawn at for Tesseract.")
    max_side: int = Field(
        default=5000, ge=500, description="Largest side of a drawn page in pixels; a larger page is cropped."
    )
    timeout: float = Field(default=60.0, gt=0, description="Seconds to read the pages of one document.")
    min_confidence: float = Field(
        default=30.0, ge=0, le=100, description="Words Tesseract is less sure of (0–100) are left out of the text."
    )
    tesseract: str = Field(default="tesseract", description="The tesseract program: a name on PATH or a path.")
    pdftoppm: str = Field(default="pdftoppm", description="Poppler's pdftoppm program: a name on PATH or a path.")
    tessdata: str | None = Field(default=None, description="Directory of the Tesseract models, if not its own.")

    @field_validator("timeout", mode="before")
    @classmethod
    def _duration(cls, value: Any) -> float:
        return parse_duration(value)


class ExtractionConfig(_Section):
    """Opening the archives and documents of records (zip, gzip, tar, PDF, Word, EPUB …)."""

    enabled: bool = True
    isolate: bool = Field(
        default=True,
        description="Parse documents in a separate process limited in memory and CPU time (POSIX).",
    )
    timeout: float = Field(default=60.0, description="Seconds one document may take to parse.")
    memory_mb: int = Field(default=1024, ge=64, description="Address space of the parsing process.")
    concurrency: int = Field(default=2, ge=1, description="Documents parsed at the same time.")
    max_files: int = Field(default=3, ge=0, description="Archives and documents opened per record.")
    max_download_bytes: int = Field(
        default=50_000_000, description="Largest document (or archive member) downloaded whole to read it."
    )
    max_requests_per_file: int = Field(default=16, ge=1, description="Range requests per archive or document.")
    max_member_bytes: int = Field(
        default=4_000_000, description="Decompressed bytes sampled from one member of an archive."
    )
    max_stream_bytes: int = Field(
        default=8_000_000, description="Compressed bytes read from the start of a gzip, bzip2 or xz file."
    )
    max_output_bytes: int = Field(
        default=16_000_000, description="Decompressed bytes from one stream: the decompression bomb guard."
    )
    max_pages: int = Field(default=30, ge=1, description="PDF pages read; the others are extrapolated.")
    ocr: OcrConfig = Field(default_factory=OcrConfig)

    @field_validator("timeout", mode="before")
    @classmethod
    def _duration(cls, value: Any) -> float:
        return parse_duration(value)

    @field_validator("max_download_bytes", "max_member_bytes", "max_stream_bytes", "max_output_bytes", mode="before")
    @classmethod
    def _size(cls, value: Any) -> int:
        return parse_size(value)


class VerificationConfig(_Section):
    enabled: bool = True
    concurrency: int = 4
    max_sources: int = 200
    reverify_after: float = Field(default=30 * 86400, description="Seconds (or '30d').")
    retry_errors_after: float = Field(
        default=86400,
        description=(
            "Sources whose last verification failed for a temporary reason (timeout, connection "
            "failure, HTTP 5xx/429, unavailable robots.txt, a page the browser could not show) are "
            "verified again after this long."
        ),
    )
    keep_verdicts_for: float = Field(
        default=90 * 86400,
        description=(
            "A verification cut short (the landing page could not be fetched for a temporary "
            "reason, or the browser could not show it) leaves criteria undecided: they keep the "
            "verdict of an earlier verification if it is not older than this. 0: they do not."
        ),
    )
    order: Literal["priority", "oldest", "newest", "random"] = "priority"
    source_timeout: float = 300.0
    sample_pages: int = 3
    scope: Literal["auto", "site", "record"] = Field(
        default="auto",
        description=(
            "What a source stands for. 'site': the whole host (sample pages anywhere on it, "
            "estimate volume from its sitemaps). 'record': one page or catalogue record, e.g. a "
            "dataset on a data platform (samples come from the record's content or its own pages, "
            "never from unrelated pages of the platform). 'auto': a source whose URL has a path is "
            "a record, a site root is a site."
        ),
    )
    record_sample_pages: int = Field(
        default=2, description="Extra pages of a record sampled when no content sample is available."
    )
    render: RenderConfig = Field(default_factory=RenderConfig)
    document_samples: int = Field(
        default=1,
        ge=0,
        description=(
            "Documents (PDF, Word, OpenDocument, EPUB, RTF) linked from the sampled pages that are "
            "opened and sampled as well (see verification.extraction); 0 to sample pages only."
        ),
    )
    store_bodies: bool = True
    max_artifact_bytes: int = 5_000_000
    extraction: ExtractionConfig = Field(default_factory=ExtractionConfig)
    probes: list[PluginInstance] = Field(default_factory=list)
    criteria: list[CriterionConfig] = Field(default_factory=list)

    @field_validator("reverify_after", "retry_errors_after", "keep_verdicts_for", "source_timeout", mode="before")
    @classmethod
    def _duration(cls, value: Any) -> float:
        return parse_duration(value)

    @field_validator("max_artifact_bytes", mode="before")
    @classmethod
    def _size(cls, value: Any) -> int:
        return parse_size(value)


class ClassificationConfig(_Section):
    enabled: bool = True
    classifiers: list[PluginInstance] = Field(default_factory=list)


class PrioritizationConfig(_Section):
    enabled: bool = True
    prioritizer: PluginInstance = Field(default_factory=lambda: PluginInstance(plugin="weighted"))


class ReportingConfig(_Section):
    enabled: bool = True
    output_dir: str = "reports/{run_id}"
    title: str | None = None
    include_excluded: bool = True
    include_unverified: bool = False
    top: int | None = None
    latest_link: bool = Field(
        default=True,
        description="Maintain a 'reports/latest' copy of the newest report (hard links where possible).",
    )
    compress_older: bool = Field(
        default=True,
        description=(
            "Compress (gzip) the JSON and JSON Lines reports of the older report directories named "
            "after their run, which hold every reported source."
        ),
    )
    keep: int = Field(
        default=30,
        ge=0,
        description=(
            "Report directories kept: the newest of those named after their run (as by default, "
            "'reports/{run_id}'); older ones are deleted when a report is written. 0 keeps all."
        ),
    )
    reporters: list[PluginInstance] = Field(default_factory=list)


class EvidenceConfig(_Section):
    store: PluginInstance = Field(default_factory=lambda: PluginInstance(plugin="local"))
    keep_artifacts_for: float = Field(
        default=90 * 86400,
        description=(
            "Seconds (or '90d'). The raw artifacts (pages, files, API responses) whose content was "
            "not stored again for this long are deleted after each run that discovers or verifies, "
            "unless the latest evidence of a source or a discovery in the catalog cites them. The "
            "evidence records, with the artifacts' SHA-256 digests, are kept. 0 keeps every artifact."
        ),
    )

    @field_validator("keep_artifacts_for", mode="before")
    @classmethod
    def _duration(cls, value: Any) -> float:
        return parse_duration(value)


class Profile(_Section):
    """Root of a configuration profile."""

    profile: ProfileMeta = Field(default_factory=ProfileMeta)
    extends: str | list[str] | None = None
    vars: dict[str, Any] = Field(default_factory=dict)
    workspace: str | None = None
    http: HttpConfig = Field(default_factory=HttpConfig)
    data: DataConfig = Field(default_factory=DataConfig)
    plugins: PluginsConfig = Field(default_factory=PluginsConfig)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    verification: VerificationConfig = Field(default_factory=VerificationConfig)
    classification: ClassificationConfig = Field(default_factory=ClassificationConfig)
    prioritization: PrioritizationConfig = Field(default_factory=PrioritizationConfig)
    reporting: ReportingConfig = Field(default_factory=ReportingConfig)
    evidence: EvidenceConfig = Field(default_factory=EvidenceConfig)

    @property
    def name(self) -> str:
        return self.profile.name

    def enabled_criteria(self) -> list[CriterionConfig]:
        return [c for c in self.verification.criteria if c.enabled]
