"""Content probe: samples the actual content of records on data platforms.

The page of a dataset on Hugging Face or of an item on the Internet Archive describes
the content; most of its text is the platform's interface. For such records this
probe reads the content itself, or the sizes the platform declares for it, so that
language, quality, privacy and volume describe the *record* and not the platform:

* **Internet Archive** items: the item's text files (OCR ``_djvu.txt`` or plain
  text), listed by the metadata API and served by ``archive.org/stream/…``. They give
  text samples and the exact text volume.
* **Hugging Face** datasets: the row counts and Parquet sizes per configuration that
  the dataset page embeds (no extra request), grouped by language when
  configurations are named after languages (``tr``, ``tur_Latn``, ``20231101.tr``,
  ``en-tr``); plus, when the dataset viewer API is reachable, the first rows of a
  configuration in the wanted language as a text sample.
* **Zenodo** records: the file list of the REST API record. Text files (plain text,
  CSV, JSON Lines, XML, HTML …) give text samples, read through the files API that
  Zenodo's robots.txt opens to crawlers, and the text volume; compressed archives,
  documents (PDF, Word) and spreadsheets or tabular files (Excel, Parquet, SPSS …) are
  reported by size but not opened; README, licence and citation files are not taken
  for content. A record with none of these (audio, images, code only) holds no text.

Only record-scope sources (see ``verification.scope``) are sampled. Other platforms
can be supported by any probe plugin that provides the ``content`` evidence kind with
the same fields and puts :class:`~source_discovery.verification.base.Sample` objects
with ``kind='content'`` into ``ctx.scratch['content_samples']``.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Mapping
from typing import Any, ClassVar
from urllib.parse import quote, urlencode, urlsplit

from pydantic import Field

from source_discovery.core.languages import config_languages, normalize_languages
from source_discovery.core.models import ArtifactRef, EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.core.urls import host_matches
from source_discovery.extract.documents import Extracted
from source_discovery.extract.formats import (  # noqa: F401 - re-exported
    ARCHIVE_EXTENSIONS,
    DOCUMENT_EXTENSIONS,
    TABLE_EXTENSIONS,
    TEXT_EXTENSIONS,
    file_role,
    file_text,
    row_text,
)
from source_discovery.extract.opener import OpenedFile, OpenLimits, container_kind, open_remote
from source_discovery.extract.runner import extract_isolated
from source_discovery.http.fetcher import FetchResult
from source_discovery.verification.base import Probe, ProbeContext, Sample

_PRE = re.compile(r"<pre[^>]*>(.*?)(?:</pre>|$)", re.IGNORECASE | re.DOTALL)
_TEXT_FORMATS = {"djvutxt", "text", "plain text"}

_ZENODO_RECORD = re.compile(r"^/(?:records?|api/records)/(\d+)/?$")


def _extension(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else "(none)"


def viewer_props(page: str) -> dict[str, Any]:
    """The ``data-props`` JSON of the dataset viewer embedded in a Hugging Face page."""
    marker = page.find('data-target="DatasetViewer"')
    if marker < 0:
        return {}
    start = page.rfind("<", 0, marker)
    attr = page.find('data-props="', start)
    # The attribute must belong to the same element: no other tag may start in between.
    if start < 0 or attr < 0 or (attr > marker and "<" in page[marker:attr]):
        return {}
    attr += len('data-props="')
    end = page.find('"', attr)
    if end < 0:
        return {}
    try:
        props = json.loads(html.unescape(page[attr:end]))
    except ValueError:
        return {}
    data = props.get("data") if isinstance(props, dict) else None
    return data if isinstance(data, dict) else {}


def config_sizes(props: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Rows and Parquet bytes per configuration, from the viewer's split summaries."""
    sizes: dict[str, dict[str, int]] = {}
    for item in props.get("splitSizeSummaries") or []:
        if not isinstance(item, dict) or not isinstance(item.get("config"), str):
            continue
        entry = sizes.setdefault(item["config"], {"rows": 0, "bytes": 0})
        entry["rows"] += int(item.get("numRows") or 0)
        entry["bytes"] += int(item.get("numBytesParquet") or 0)
    if not sizes:
        for item in (props.get("configsData") or {}).get("configInfos") or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                sizes[item["name"]] = {"rows": int(item.get("numRows") or 0), "bytes": 0}
    return sizes


def _sized(sizes: dict[str, dict[str, int]]) -> bool:
    return any(size["rows"] or size["bytes"] for size in sizes.values())


def claimed_sizes(claims: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Configuration sizes from discovery claims (the dataset card's ``dataset_info``)."""
    for claim in claims.values():
        found = claim.get("config_sizes") if isinstance(claim, dict) else None
        if isinstance(found, dict) and found:
            return {
                str(name): {"bytes": int(size[0] or 0), "rows": int(size[1] or 0)}
                for name, size in found.items()
                if isinstance(size, list) and len(size) == 2
            }
    return {}


def languages_by_config(sizes: dict[str, dict[str, int]]) -> dict[str, dict[str, Any]]:
    """Size per language of configurations named after languages.

    A configuration in several languages (``en-tr``) counts in equal parts for each.
    ``separate`` lists the configurations in that language alone: a part of the record
    that can be collected on its own.
    """
    by_language: dict[str, dict[str, Any]] = {}
    for name, size in sizes.items():
        languages = config_languages(name)
        for lang in languages:
            part = by_language.setdefault(lang, {"rows": 0, "bytes": 0, "configs": [], "separate": []})
            part["rows"] += round(size["rows"] / len(languages))
            part["bytes"] += round(size["bytes"] / len(languages))
            if len(part["configs"]) < 10:
                part["configs"].append(name)
            if len(languages) == 1 and len(part["separate"]) < 10:
                part["separate"].append(name)
    return by_language


class ContentParams(Params):
    max_samples: int = Field(default=2, ge=0, le=10, description="Content samples per record.")
    max_chars: int = Field(default=40_000, description="Characters kept per content sample.")
    max_bytes: int = Field(default=2_000_000, description="Download limit per content sample.")
    internet_archive: bool = True
    huggingface: bool = True
    zenodo: bool = True
    hf_rows_api: str | None = Field(
        default="https://datasets-server.huggingface.co",
        description="Hugging Face dataset viewer API used for first rows; null to disable.",
    )
    prefer_languages: list[str] = Field(
        default_factory=list,
        description="Configurations in these languages are sampled first; defaults to vars.languages.",
    )


class ContentProbe(Probe):
    """Samples the content and reads the declared sizes of records on data platforms."""

    name: ClassVar[str] = "content"
    provides: ClassVar[str] = "content"
    version: ClassVar[str] = "1.0.0"
    Params = ContentParams
    params: ContentParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft | None:
        ctx.scratch.setdefault("content_samples", [])
        if ctx.scope != "record":
            return None
        host = ctx.source.host
        if self.params.internet_archive and host_matches(host, "archive.org"):
            return await self._internet_archive(ctx)
        if self.params.huggingface and host_matches(host, "huggingface.co"):
            return await self._huggingface(ctx)
        if self.params.zenodo and host_matches(host, "zenodo.org"):
            return await self._zenodo(ctx)
        return None

    def _preferred(self, ctx: ProbeContext) -> list[str]:
        return normalize_languages(self.params.prefer_languages or ctx.variables.get("languages") or [])

    # -- Internet Archive ----------------------------------------------------------
    async def _internet_archive(self, ctx: ProbeContext) -> EvidenceDraft | None:
        parts = [p for p in urlsplit(ctx.source.uri).path.split("/") if p]
        if len(parts) < 2 or parts[0] != "details":
            return None
        identifier = parts[1]
        listing, listing_ref = await ctx.fetch(
            f"https://archive.org/metadata/{quote(identifier)}/files", purpose="api", max_bytes=20_000_000
        )
        data: dict[str, Any] = {"platform": "internet_archive", "identifier": identifier, "samples": []}
        artifacts: list[ArtifactRef | None] = [listing_ref]
        if not listing.ok:
            data["error"] = listing.error or f"HTTP {listing.status}"
            return self.draft(ctx, data, artifacts=artifacts, confidence=0.2)
        try:
            files = [f for f in (listing.json() or {}).get("result", []) if isinstance(f, dict)]
        except ValueError:
            files = []
        texts = [
            f
            for f in files
            if str(f.get("name", "")).endswith("_djvu.txt")
            or (str(f.get("format", "")).lower() in _TEXT_FORMATS and str(f.get("name", "")).lower().endswith(".txt"))
        ]
        texts.sort(key=lambda f: str(f.get("name")))
        data["files"] = len(files)
        data["text_files"] = len(texts)
        data["text_bytes"] = sum(int(f.get("size") or 0) for f in texts) or None
        count = min(self.params.max_samples, len(texts))
        picks = [texts[i * len(texts) // count] for i in range(count)] if count else []
        samples: list[Sample] = []
        for item in picks:
            name = str(item["name"])
            url = f"https://archive.org/stream/{quote(identifier)}/{quote(name)}"
            result, ref = await ctx.fetch(url, max_bytes=self.params.max_bytes, archive=ctx.config.store_bodies)
            entry: dict[str, Any] = {"url": url, "file": name, "status": result.status}
            if result.ok:
                body = result.text()
                match = _PRE.search(body)
                text = html.unescape(match.group(1)) if match else ""
                text = re.sub(r"[ \t]+", " ", text).strip()[: self.params.max_chars]
                entry.update({"chars": len(text), "truncated": result.truncated})
                if text:
                    samples.append(Sample(url, result, None, text, ref, kind="content"))
                    artifacts.append(ref)
            else:
                entry["error"] = result.error or f"HTTP {result.status}"
            data["samples"].append(entry)
        ctx.scratch["content_samples"] = samples
        return self.draft(ctx, data, artifacts=artifacts, confidence=0.9 if samples else 0.6)

    # -- Zenodo --------------------------------------------------------------------
    async def _zenodo(self, ctx: ProbeContext) -> EvidenceDraft | None:
        match = _ZENODO_RECORD.match(urlsplit(ctx.source.uri).path)
        if not match:
            return None
        record_id = match.group(1)
        url = f"https://zenodo.org/api/records/{record_id}"
        listing, listing_ref = await ctx.fetch(url, purpose="api", max_bytes=20_000_000)
        data: dict[str, Any] = {"platform": "zenodo", "record": record_id, "samples": []}
        artifacts: list[ArtifactRef | None] = [listing_ref]
        if not listing.ok:
            data["error"] = listing.error or f"HTTP {listing.status}"
            return self.draft(ctx, data, artifacts=artifacts, confidence=0.2)
        try:
            record = listing.json() or {}
        except ValueError:
            record = {}
        files = [f for f in record.get("files") or [] if isinstance(f, dict) and f.get("key")]
        bytes_by_role: dict[str, int] = {}
        texts: list[dict[str, Any]] = []
        other_formats: dict[str, int] = {}
        for item in files:
            key = str(item["key"])
            role = file_role(key)
            size = int(item.get("size") or 0)
            bytes_by_role[role] = bytes_by_role.get(role, 0) + size
            if role == "text":
                texts.append(item)
            elif role == "other":
                extension = key.rsplit(".", 1)[-1].lower() if "." in key.rsplit("/", 1)[-1] else "(none)"
                other_formats[extension] = other_formats.get(extension, 0) + 1
        data.update(
            {
                "files": len(files),
                "text_files": len(texts),
                # Only plain text formats count as text; archives and documents are not opened.
                "text_bytes": bytes_by_role.get("text") or None,
                "archive_bytes": bytes_by_role.get("archive") or None,
                "document_bytes": bytes_by_role.get("document") or None,
                "table_bytes": bytes_by_role.get("table") or None,
                "other_bytes": bytes_by_role.get("other") or None,
                "other_formats": sorted(other_formats, key=lambda e: -other_formats[e])[:5],
                "files_classified": True,
            }
        )
        texts.sort(key=lambda f: -int(f.get("size") or 0))  # the largest files say most about the content
        weighted: list[tuple[int, Sample]] = []
        for item in texts[: self.params.max_samples]:
            name = str(item["key"])
            link = (item.get("links") or {}).get("self") or f"{url}/files/{quote(name)}/content"
            result, ref = await ctx.fetch(
                str(link), purpose="api", max_bytes=self.params.max_bytes, archive=ctx.config.store_bodies
            )
            entry: dict[str, Any] = {"url": str(link), "file": name, "status": result.status}
            if result.ok:
                text = file_text(name, result.text(), max_chars=self.params.max_chars, complete=not result.truncated)
                entry.update({"chars": len(text), "truncated": result.truncated})
                if text:
                    weighted.append(
                        (int(item.get("size") or 0), Sample(str(link), result, None, text, ref, kind="content"))
                    )
                    artifacts.append(ref)
            else:
                entry["error"] = result.error or f"HTTP {result.status}"
            data["samples"].append(entry)
        containers = [
            (str(f["key"]), str((f.get("links") or {}).get("self") or f"{url}/files/{quote(str(f['key']))}/content"),
             int(f.get("size") or 0))
            for f in files
            if file_role(str(f["key"])) in ("archive", "document", "table")
        ]  # fmt: skip
        weighted += await self._open_containers(ctx, containers, data, artifacts, purpose="api")
        weighted.sort(key=lambda pair: -pair[0])
        samples = [sample for _weight, sample in weighted]
        ctx.scratch["content_samples"] = samples
        return self.draft(ctx, data, artifacts=artifacts, confidence=0.9 if samples else 0.6)

    # -- archives and documents ------------------------------------------------------
    async def _open_containers(
        self,
        ctx: ProbeContext,
        containers: list[tuple[str, str, int]],
        data: dict[str, Any],
        artifacts: list[ArtifactRef | None],
        *,
        purpose: str,
    ) -> list[tuple[int, Sample]]:
        """Open the largest archives and documents of a record (``(name, url, size)``).

        Adds to *data*: ``opened`` (what each opened file holds), ``contained_text_bytes``
        (text in the archives and documents, opened or extrapolated by format from the
        opened ones), ``scanned_bytes`` (documents without a text layer), ``unopened_bytes``
        and ``text_exact``. Returns the text samples found, weighted by their file's size.
        """
        config = ctx.config.extraction
        if not containers:
            return []
        if not config.enabled or not config.max_files:
            data["unopened_bytes"] = sum(size for _name, _url, size in containers) or None
            data["unopened_formats"] = sorted({_extension(name) for name, _url, _size in containers})[:5]
            return []

        async def fetch(url: str, headers: Mapping[str, str], max_bytes: int) -> FetchResult:
            result, _ref = await ctx.fetch(
                url, purpose=purpose, headers=headers, max_bytes=max_bytes, archive=False, use_cache=False
            )
            return result

        async def extract(name: str, body: bytes) -> Extracted:
            return await extract_isolated(
                name,
                body,
                max_chars=self.params.max_chars,
                max_pages=config.max_pages,
                timeout=config.timeout,
                memory_mb=config.memory_mb,
                isolate=config.isolate,
                concurrency=config.concurrency,
            )

        limits = OpenLimits(
            max_requests=config.max_requests_per_file,
            max_download=config.max_download_bytes,
            max_member_bytes=config.max_member_bytes,
            max_stream_input=config.max_stream_bytes,
            max_output=config.max_output_bytes,
            max_chars=self.params.max_chars,
        )
        openable = sorted((c for c in containers if container_kind(c[0])), key=lambda c: -c[2])
        chosen = openable[: config.max_files]
        opened: list[OpenedFile] = []
        for name, link, size in chosen:
            opened.append(await open_remote(name, link, size or None, fetch=fetch, extract=extract, limits=limits))
        # The files not opened hold as much text, by size, as the opened files of their format.
        shares: dict[str, list[int]] = {}  # extension: [size, text, scanned, unopened]
        for item in opened:
            if item.size and item.text_bytes is not None:
                total = shares.setdefault(_extension(item.name), [0, 0, 0, 0])
                for index, value in enumerate((item.size, item.text_bytes, item.scanned_bytes, item.unopened_bytes)):
                    total[index] += value
        contained = sum(item.text_bytes or 0 for item in opened)
        scanned = sum(item.scanned_bytes for item in opened)
        unopened = sum(item.unopened_bytes for item in opened)
        extrapolated = 0
        unopened_formats: dict[str, int] = {}
        for item in opened:
            for extension, count in item.unopened_formats.items():
                unopened_formats[extension] = unopened_formats.get(extension, 0) + count
        chosen_names = {name for name, _link, _size in chosen}
        for name, _link, size in containers:
            if name in chosen_names:
                continue
            share = shares.get(_extension(name))
            if share and share[0]:
                extrapolated += round(size * share[1] / share[0])
                scanned += round(size * share[2] / share[0])
                unopened += round(size * share[3] / share[0])
            else:
                unopened += size
                unopened_formats[_extension(name)] = unopened_formats.get(_extension(name), 0) + 1
        inner_formats: dict[str, int] = {}
        for item in opened:
            for extension, count in item.formats.items():
                inner_formats[extension] = inner_formats.get(extension, 0) + count
        any_opened = any(item.text_bytes is not None for item in opened)
        data.update(
            {
                "opened": [item.summary() for item in opened],
                "contained_text_bytes": (contained + extrapolated) if any_opened else None,
                "extrapolated_text_bytes": extrapolated or None,
                "scanned_bytes": scanned or None,
                "unopened_bytes": unopened or None,
                "text_exact": all(item.exact for item in opened if item.text_bytes) and not extrapolated,
                "inner_formats": sorted(inner_formats, key=lambda e: -inner_formats[e])[:5],
                "unopened_formats": sorted(unopened_formats, key=lambda e: -unopened_formats[e])[:5],
            }
        )
        weighted: list[tuple[int, Sample]] = []
        for item in opened:
            for inner in item.samples:
                url = f"{item.url}#{quote(inner.name)}" if inner.name else item.url
                ref = None
                if ctx.config.store_bodies:
                    ref = ctx.archive(inner.text.encode("utf-8"), media_type="text/plain; charset=utf-8", url=url)
                    artifacts.append(ref)
                weighted.append((item.size or 0, Sample(url, None, None, inner.text, ref, kind="content")))
        return weighted

    # -- Hugging Face --------------------------------------------------------------
    async def _huggingface(self, ctx: ProbeContext) -> EvidenceDraft | None:
        parts = [p for p in urlsplit(ctx.source.uri).path.split("/") if p]
        if len(parts) < 3 or parts[0] != "datasets":
            return None
        repo = f"{parts[1]}/{parts[2]}"
        landing = await ctx.landing()
        props = viewer_props(landing.text()) if landing is not None and landing.ok and landing.is_html else {}
        claims = ctx.source.claims() or {}
        listed = config_sizes(props)  # configuration names, with sizes when the viewer has them
        sizes: dict[str, dict[str, int]] = listed
        basis: str | None = "viewer"
        if not _sized(sizes):
            sizes, basis = claimed_sizes(claims), "card"
        if not _sized(sizes):
            sizes, basis = listed, None
        by_language = languages_by_config(sizes) if basis else {}
        data_bytes = sum(s["bytes"] for s in sizes.values()) if basis else 0
        repo_bytes = next(
            (c["repo_bytes"] for c in claims.values() if isinstance(c, dict) and isinstance(c.get("repo_bytes"), int)),
            None,
        )
        if not data_bytes and repo_bytes:
            data_bytes, basis = repo_bytes, basis or "repository"  # all files of the repository
        data: dict[str, Any] = {
            "platform": "huggingface",
            "repo": repo,
            "sizes_from": basis,
            "configs": len(sizes),
            "records": (sum(s["rows"] for s in sizes.values()) if basis in ("viewer", "card") else 0) or None,
            "data_bytes": data_bytes or None,
            "repo_bytes": repo_bytes,
            "by_language": dict(sorted(by_language.items(), key=lambda kv: -kv[1]["bytes"])[:60]),
            "samples": [],
        }
        artifacts: list[ArtifactRef | None] = [ctx.landing_artifact]
        samples: list[Sample] = []
        if self.params.hf_rows_api and self.params.max_samples > 0 and sizes:
            preferred = self._preferred(ctx)
            wanted: str | None = next(
                (
                    str(c)
                    for lang in preferred
                    for key in ("separate", "configs")
                    for c in (by_language.get(lang) or {}).get(key, [])
                ),
                None,
            )
            found = props.get("sampleData")
            sample_data: dict[str, Any] = found if isinstance(found, dict) else {}
            config = wanted or str(sample_data.get("config") or next(iter(sizes)))
            split = next(
                (
                    str(item.get("split"))
                    for item in props.get("splitSizeSummaries") or []
                    if isinstance(item, dict) and item.get("config") == config and item.get("split")
                ),
                sample_data.get("split") or "train",
            )
            query = urlencode({"dataset": repo, "config": config, "split": split})
            url = f"{self.params.hf_rows_api.rstrip('/')}/first-rows?{query}"
            result, ref = await ctx.fetch(url, purpose="api", max_bytes=self.params.max_bytes)
            entry: dict[str, Any] = {"url": url, "config": config, "split": split, "status": result.status}
            if result.ok:
                try:
                    rows = (result.json() or {}).get("rows") or []
                except ValueError:
                    rows = []
                text = row_text(rows, self.params.max_chars)
                entry.update({"rows": len(rows), "chars": len(text)})
                if text:
                    samples.append(Sample(url, result, None, text, ref, kind="content"))
                    artifacts.append(ref)
            else:
                entry["error"] = result.error or f"HTTP {result.status}"
            data["samples"].append(entry)
        ctx.scratch["content_samples"] = samples
        confidence = 0.9 if samples else (0.7 if sizes else 0.3)
        return self.draft(ctx, data, artifacts=artifacts, confidence=confidence)
