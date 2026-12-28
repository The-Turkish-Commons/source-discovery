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
from collections.abc import Awaitable, Callable, Collection, Mapping
from typing import Any, ClassVar
from urllib.parse import quote, urlencode, urlsplit

from pydantic import Field

from source_discovery.core.languages import (
    config_languages,
    language_parts,
    name_languages,
    normalize_languages,
    sibling_languages,
)
from source_discovery.core.models import ArtifactRef, EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.core.urls import host_matches
from source_discovery.extract.archives import stream_kind
from source_discovery.extract.documents import document_kind
from source_discovery.extract.formats import (  # noqa: F401 - re-exported
    ARCHIVE_EXTENSIONS,
    DOCUMENT_EXTENSIONS,
    TABLE_EXTENSIONS,
    TEXT_EXTENSIONS,
    file_role,
    file_text,
    row_text,
)
from source_discovery.extract.opener import ExtractFn, OpenedFile, OpenLimits, container_kind, open_remote
from source_discovery.extract.runner import large_file_slots
from source_discovery.http.fetcher import FetchResult
from source_discovery.verification.base import Probe, ProbeContext, Sample

_PRE = re.compile(r"<pre\b[^<>]*>(.*?)(?:</pre>|$)", re.IGNORECASE | re.DOTALL)  # [^<>]: linear
_TEXT_FORMATS = {"djvutxt", "text", "plain text"}

_ZENODO_RECORD = re.compile(r"^/(?:records?|api/records)/(\d+)/?$")


def _extension(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else "(none)"


def _ocr_summary(opened: list[OpenedFile], state: dict[str, Any] | None) -> dict[str, Any] | None:
    """What OCR read in the opened files (pages, mean confidence), or why scanned pages were not read."""
    pages = sum(item.ocr_pages for item in opened)
    notes = [item.ocr_note for item in opened if item.ocr_note]
    if not pages and not notes:
        return None
    summary: dict[str, Any] = {}
    if pages:
        rated = [item for item in opened if item.ocr_pages and item.ocr_confidence is not None]
        weight = sum(item.ocr_pages for item in rated)
        summary["pages"] = pages
        summary["confidence"] = (
            round(sum((item.ocr_confidence or 0.0) * item.ocr_pages for item in rated) / weight, 1) if weight else None
        )
        summary["languages"] = (state or {}).get("languages")
    if notes:
        summary["note"] = notes[0]
    return summary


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


_TEXT_ROLES = ("text", "archive", "document", "table")  # files that can hold text
# Files of a dataset repository that describe it rather than hold its data: hidden files, the
# documentation and scripts of the repository, and metadata files (dataset_info.json, stats.json …).
_HF_NOT_DATA = re.compile(
    r"(?:^|/)\.|(?:^|/)(?:docs?|scripts?|assets|images?|figures?|examples?|src)/"
    r"|^[^/]+\.(?:md|markdown|rst|html?|cff|py|ya?ml|toml)$|(?:^|/)requirements[^/]*\.txt$"
    r"|(?:^|/)[^/]*(?:info|infos|dict|state|config|stats|statistics|metadata|features|schema|manifest)\.json$",
    re.IGNORECASE,
)


def _hf_data_rank(path: str) -> int:
    """How surely a repository file holds the rows of the dataset: 0 (Parquet, JSON Lines …) to 3."""
    stream = stream_kind(path)
    inner = (stream[1] if stream else path).rsplit("/", 1)[-1].lower()
    extension = inner.rsplit(".", 1)[-1] if "." in inner else ""
    if extension in ("parquet", "jsonl", "ndjson", "csv", "tsv", "txt", "text"):
        return 0
    if extension in ("json", "xml", "tei", "conllu", "conll", "srt", "vtt"):
        return 1
    if container_kind(path) is not None:  # archives and documents
        return 2
    return 3


_HF_DATA_FOLDERS = frozenset(
    {"data", "corpus", "corpora", "texts", "text", "languages", "langs", "raw", "processed", "packaged"}
)
_LINK_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="?next"?')


def _api_error(result: FetchResult) -> str:
    """Why an API refused: the ``error`` message of its JSON answer, else the HTTP status."""
    try:
        found = result.json() if result.content else None
    except ValueError:
        found = None
    message = found.get("error") if isinstance(found, dict) else None
    return f"HTTP {result.status}: {str(message)[:200]}" if message else f"HTTP {result.status}"


_REFUSAL = re.compile(r"\b(?:HTTP|http error:) 40[13]\b")


def _refused(entry: dict[str, Any]) -> bool:
    """Whether a sample attempt was refused (401/403): a login is needed, or the host refuses us."""
    error = entry.get("error") or (entry.get("opened") or {}).get("error") or ""
    return entry.get("status") in (401, 403) or bool(_REFUSAL.search(str(error)))


def _next_link(header: str | None) -> str | None:
    match = _LINK_NEXT.search(header or "")
    return match.group(1) if match else None


def _archive_languages(opened: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Text per language in opened archives that hold a folder or file per language."""
    parts: dict[str, dict[str, Any]] = {}
    for item in opened:
        languages: dict[str, dict[str, Any]] = item.get("languages") or {}
        total = int(item.get("language_bytes") or 0)
        text = int(item.get("text_bytes") or 0)
        if not languages or not total:
            continue
        for code, part in languages.items():
            entry = parts.setdefault(code, {"bytes": 0, "files": 0, "separate": []})
            entry["bytes"] += round(text * int(part.get("bytes") or 0) / total)
            entry["files"] += int(part.get("files") or 0)
            members = list(part.get("separate") or [])
            folders = sorted({name.rsplit("/", 1)[0] + "/" for name in members if "/" in name})
            for name in folders if folders and len(folders) <= 3 else members:
                if len(entry["separate"]) < 10:
                    entry["separate"].append(f"{item.get('file')}:{name}")
    return parts if len(parts) >= 2 else {}


def _tree_parts(entries: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Sizes per language of folder entries named after languages, and the entries by path."""
    named = {
        str(e["path"]): e
        for e in entries
        if e.get("type") == "directory" or (e.get("type") == "file" and file_role(str(e["path"])) in _TEXT_ROLES)
    }
    folders = any(entry.get("type") == "directory" for entry in named.values())
    parts = language_parts([(path, int(entry.get("size") or 0)) for path, entry in named.items()], by_count=folders)
    return parts, named


class ContentParams(Params):
    max_samples: int = Field(default=2, ge=0, le=10, description="Content samples per record.")
    max_chars: int = Field(default=40_000, description="Characters kept per content sample.")
    max_bytes: int = Field(default=2_000_000, description="Download limit per content sample.")
    internet_archive: bool = True
    huggingface: bool = True
    licence_statements: bool = Field(
        default=True,
        description=(
            "Look for licence statements in the text of the documents opened (a PDF's copyright page, "
            '"Tüm hakları saklıdır", a CC BY-NC line) and keep them (licence_statements); archives and '
            "data files are not looked at. A document can state other terms than its record: the "
            "licence criterion compares them."
        ),
    )
    zenodo: bool = True
    hf_rows_api: str | None = Field(
        default="https://datasets-server.huggingface.co",
        description="Hugging Face dataset viewer API used for first rows; null to disable.",
    )
    prefer_languages: list[str] = Field(
        default_factory=list,
        description="Configurations in these languages are sampled first; defaults to vars.languages.",
    )
    hf_tree: bool = Field(
        default=True,
        description=(
            "When a Hugging Face dataset's configurations name no language, read its file tree: a "
            "dataset split into folders or files per language (data/tr/, corpus_tr.jsonl) is sized per "
            "language, and a file in the wanted language is sampled."
        ),
    )
    hf_api: str = Field(default="https://huggingface.co", description="Hugging Face Hub (tree API and downloads).")
    hf_tree_pages: int = Field(
        default=3, ge=1, le=20, description="Pages of 1,000 files listed per folder of a wanted language."
    )
    hf_files: bool = Field(
        default=True,
        description=(
            "When the dataset viewer gives no sample (viewer disabled, no configuration listed, rows "
            "without text), sample a data file of the repository: Parquet, JSON Lines, text, an "
            "archive or a document, in a wanted language first."
        ),
    )


class ContentProbe(Probe):
    """Samples the content and reads the declared sizes of records on data platforms."""

    name: ClassVar[str] = "content"
    provides: ClassVar[str] = "content"
    version: ClassVar[str] = "1.1.0"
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
        # A record split into files per language (corpus_tr.zip, corpus_en.zip): sizes per
        # language, and the files in the wanted languages are sampled and opened first.
        bearing = [(str(f["key"]), int(f.get("size") or 0)) for f in files if file_role(str(f["key"])) in _TEXT_ROLES]
        named = sibling_languages([name for name, _size in bearing])
        parts = language_parts(bearing, named)
        preferred = set(self._preferred(ctx))
        wanted_files = {name for name, codes in named.items() if parts and preferred.intersection(codes)}
        # The largest files say most about the content.
        texts.sort(key=lambda f: (str(f["key"]) not in wanted_files, -int(f.get("size") or 0)))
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
        weighted += await self._open_containers(ctx, containers, data, artifacts, purpose="api", prefer=wanted_files)
        weighted.sort(key=lambda pair: -pair[0])
        samples = [sample for _weight, sample in weighted]
        if not parts:
            # No file per language: an opened archive may hold a folder per language.
            parts = _archive_languages(data.get("opened") or [])
            bearing = []
            if parts:
                data["languages_from"] = "archive folders"
        if parts and bearing:
            # Text per language, in proportion to the size of each language's files.
            total_text = (data.get("text_bytes") or 0) + (data.get("contained_text_bytes") or 0)
            sized = sum(size for _name, size in bearing) or 1
            data["by_language"] = {
                code: {**part, "bytes": round(total_text * part["bytes"] / sized)}
                for code, part in sorted(parts.items(), key=lambda kv: -kv[1]["bytes"])
            }
            data["data_bytes"] = total_text or None
            data["languages_from"] = "file names"
        elif parts:
            data["by_language"] = dict(sorted(parts.items(), key=lambda kv: -kv[1]["bytes"]))
            data["data_bytes"] = ((data.get("text_bytes") or 0) + (data.get("contained_text_bytes") or 0)) or None
        ctx.scratch["content_samples"] = samples
        return self.draft(ctx, data, artifacts=artifacts, confidence=0.9 if samples else 0.6)

    # -- Hugging Face repository tree --------------------------------------------------
    async def _hf_list(
        self, ctx: ProbeContext, repo: str, path: str, artifacts: list[ArtifactRef | None], *, recursive: bool = False
    ) -> list[dict[str, Any]] | None:
        """Entries of a folder of a dataset repository (``type``, ``path``, ``size``), following pages."""
        base = f"{self.params.hf_api.rstrip('/')}/api/datasets/{repo}/tree/main"
        url: str | None = f"{base}/{quote(path)}" if path else base
        if recursive:
            url = f"{url}?recursive=true"
        entries: list[dict[str, Any]] = []
        pages = self.params.hf_tree_pages if recursive else 1
        for _ in range(pages):
            if url is None:
                break
            result, ref = await ctx.fetch(url, purpose="api", max_bytes=20_000_000)
            if not result.ok:
                return entries or None
            artifacts.append(ref)
            try:
                found = result.json()
            except ValueError:
                return entries or None
            if not isinstance(found, list):
                return entries or None
            entries.extend(e for e in found if isinstance(e, dict) and isinstance(e.get("path"), str))
            url = _next_link(result.header("link"))
        if url is not None:
            entries.append({"type": "more", "path": "", "size": 0})  # the listing was cut
        return entries

    async def _huggingface_tree(
        self,
        ctx: ProbeContext,
        repo: str,
        preferred: list[str],
        data: dict[str, Any],
        artifacts: list[ArtifactRef | None],
        samples: list[Sample],
    ) -> None:
        """Languages of a dataset split into folders or files per language (``data/tr/…``)."""
        listing = await self._hf_list(ctx, repo, "", artifacts)
        if not listing:
            return
        parts, named = _tree_parts(listing)
        if not parts:
            # The language folders are often one level down: data/, corpus/ …
            folders = [e for e in listing if e.get("type") == "directory" and e["path"].lower() in _HF_DATA_FOLDERS]
            if len(folders) == 1:
                deeper = await self._hf_list(ctx, repo, folders[0]["path"], artifacts)
                if deeper:
                    parts, named = _tree_parts(deeper)
        if not parts:
            return
        wanted = [code for code in preferred if code in parts]
        files: list[tuple[str, int]] = []  # files in a wanted language, for the sample
        for code in wanted:
            part = parts[code]
            for path in list(part["separate"]):
                if named.get(path, {}).get("type") != "directory":
                    files.append((path, int(named[path].get("size") or 0)))
                    continue
                inside = await self._hf_list(ctx, repo, path, artifacts, recursive=True)
                if inside is None:
                    continue
                complete = not any(e.get("type") == "more" for e in inside)
                listed = [(e["path"], int(e.get("size") or 0)) for e in inside if e.get("type") == "file"]
                part["bytes"] += sum(size for _p, size in listed)
                part["files"] += len(listed) - 1  # the folder was counted as one entry
                part["complete"] = part.get("complete", True) and complete
                files.extend(sorted(listed)[:3])
        data["by_language"] = dict(sorted(parts.items(), key=lambda kv: -kv[1]["bytes"])[:60])
        data["languages_from"] = "repository folders"
        if not data.get("data_bytes"):
            listed_bytes = sum(int(e.get("size") or 0) for e in named.values())
            if listed_bytes and all(e.get("type") == "file" for e in named.values()):
                data["data_bytes"] = listed_bytes  # every part is a file: their sizes are the record's
        if self.params.max_samples <= 0:
            return
        for path, size in files:
            if file_role(path) not in ("text", "archive", "table") and container_kind(path) is None:
                continue
            link = f"{self.params.hf_api.rstrip('/')}/datasets/{repo}/resolve/main/{quote(path)}"
            entry: dict[str, Any] = {"url": link, "file": path}
            found = await self._sample_file(ctx, path, link, size, artifacts, entry)
            data["samples"].append(entry)
            if found:
                samples.extend(found)
                break
            if _refused(entry):
                break  # the other files are refused alike (a gated dataset, a blocked download host)

    async def _sample_file(
        self,
        ctx: ProbeContext,
        name: str,
        link: str,
        size: int,
        artifacts: list[ArtifactRef | None],
        entry: dict[str, Any],
    ) -> list[Sample]:
        """Text from the start of a plain-text file, or from inside an archive or a Parquet file."""
        if container_kind(name) is not None:
            if not ctx.config.extraction.enabled:
                entry["error"] = "extraction disabled"
                return []
            fetch, extract, limits = await self._opener(ctx, "api")
            opened = await open_remote(name, link, size or None, fetch=fetch, extract=extract, limits=limits)
            entry.update({"opened": opened.summary()})
            found: list[Sample] = []
            for inner in opened.samples:
                url = f"{link}#{quote(inner.name)}" if inner.name else link
                ref = None
                if ctx.config.store_bodies:
                    ref = ctx.archive(inner.text.encode("utf-8"), media_type="text/plain; charset=utf-8", url=url)
                    artifacts.append(ref)
                found.append(Sample(url, None, None, inner.text, ref, kind="content", ocr=inner.ocr))
            return found
        result, ref = await ctx.fetch(
            link,
            purpose="api",
            headers={"Range": f"bytes=0-{self.params.max_bytes - 1}"},
            max_bytes=self.params.max_bytes,
            archive=ctx.config.store_bodies,
            use_cache=False,
        )
        entry["status"] = result.status
        if not result.ok:
            entry["error"] = result.error or f"HTTP {result.status}"
            return []
        partial = result.status == 206 or result.truncated
        text = file_text(name, result.text(), max_chars=self.params.max_chars, complete=not partial)
        entry["chars"] = len(text)
        if not text:
            return []
        artifacts.append(ref)
        return [Sample(link, result, None, text, ref, kind="content")]

    # -- archives and documents ------------------------------------------------------
    async def _opener(
        self, ctx: ProbeContext, purpose: str
    ) -> tuple[Callable[[str, Mapping[str, str], int], Awaitable[FetchResult]], ExtractFn, OpenLimits]:
        """What :func:`open_remote` needs: ranged fetches, isolated extraction (with OCR) and limits."""
        config = ctx.config.extraction

        async def fetch(url: str, headers: Mapping[str, str], max_bytes: int) -> FetchResult:
            result, _ref = await ctx.fetch(
                url, purpose=purpose, headers=headers, max_bytes=max_bytes, archive=False, use_cache=False
            )
            return result

        extract = await ctx.extractor(max_chars=self.params.max_chars, languages=self._preferred(ctx))
        limits = OpenLimits(
            max_requests=config.max_requests_per_file,
            max_download=config.max_download_bytes,
            max_member_bytes=config.max_member_bytes,
            max_stream_input=config.max_stream_bytes,
            max_output=config.max_output_bytes,
            max_chars=self.params.max_chars,
            prefer_languages=tuple(self._preferred(ctx)),
            slots=large_file_slots(config.concurrency),
        )
        return fetch, extract, limits

    async def _open_containers(
        self,
        ctx: ProbeContext,
        containers: list[tuple[str, str, int]],
        data: dict[str, Any],
        artifacts: list[ArtifactRef | None],
        *,
        purpose: str,
        prefer: Collection[str] = (),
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

        fetch, extract, limits = await self._opener(ctx, purpose)
        # Files in the wanted languages first (*prefer*), then the largest.
        openable = sorted((c for c in containers if container_kind(c[0])), key=lambda c: (c[0] not in prefer, -c[2]))
        chosen = openable[: config.max_files]
        opened: list[OpenedFile] = []
        for name, link, size in chosen:
            opened.append(await open_remote(name, link, size or None, fetch=fetch, extract=extract, limits=limits))
        # The files not opened hold as much text, by size, as the opened files of their format.
        shares: dict[str, list[int]] = {}  # extension: [size, text, scanned, unopened, ocr]
        for item in opened:
            if item.size and item.text_bytes is not None:
                total = shares.setdefault(_extension(item.name), [0, 0, 0, 0, 0])
                values = (item.size, item.text_bytes, item.scanned_bytes, item.unopened_bytes, item.ocr_bytes)
                for index, value in enumerate(values):
                    total[index] += value
        contained = sum(item.text_bytes or 0 for item in opened)
        scanned = sum(item.scanned_bytes for item in opened)
        unopened = sum(item.unopened_bytes for item in opened)
        ocr_bytes = sum(item.ocr_bytes for item in opened)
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
                ocr_bytes += round(size * share[4] / share[0])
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
                "ocr_bytes": ocr_bytes or None,
                "ocr": _ocr_summary(opened, ctx.scratch.get("ocr")),
                "unopened_bytes": unopened or None,
                "text_exact": all(item.exact for item in opened if item.text_bytes) and not extrapolated,
                "inner_formats": sorted(inner_formats, key=lambda e: -inner_formats[e])[:5],
                "unopened_formats": sorted(unopened_formats, key=lambda e: -unopened_formats[e])[:5],
            }
        )
        weighted: list[tuple[int, Sample]] = []
        statements: list[dict[str, Any]] = []
        for item in opened:
            for inner in item.samples:
                url = f"{item.url}#{quote(inner.name)}" if inner.name else item.url
                ref = None
                if ctx.config.store_bodies:
                    ref = ctx.archive(inner.text.encode("utf-8"), media_type="text/plain; charset=utf-8", url=url)
                    artifacts.append(ref)
                if self.params.licence_statements and document_kind(item.name):
                    _licence_statements(ctx, inner.text, item.name, ref, statements)
                weighted.append(
                    (item.size or 0, Sample(url, None, None, inner.text, ref, kind="content", ocr=inner.ocr))
                )
        documents = [item for item in opened if item.text_bytes is not None and document_kind(item.name)]
        if self.params.licence_statements and documents:
            data["licence_statements"] = statements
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
        preferred = self._preferred(ctx)
        if self.params.hf_tree and not by_language:
            await self._huggingface_tree(ctx, repo, preferred, data, artifacts, samples)
        chosen: tuple[str, str] | None = None
        if self.params.hf_rows_api and self.params.max_samples > 0 and sizes and not samples:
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
            chosen = (config, split)
        elif self.params.hf_rows_api and self.params.max_samples > 0 and not samples:
            chosen = await self._hf_split(ctx, repo, preferred, data, artifacts)
        if chosen is not None and self.params.hf_rows_api:
            config, split = chosen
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
                entry["error"] = result.error or _api_error(result)
            data["samples"].append(entry)
        if self.params.hf_files and self.params.max_samples > 0 and not samples:
            await self._huggingface_files(ctx, repo, preferred, data, artifacts, samples)
        ctx.scratch["content_samples"] = samples
        confidence = 0.9 if samples else (0.7 if sizes else 0.3)
        return self.draft(ctx, data, artifacts=artifacts, confidence=confidence)

    async def _hf_split(
        self,
        ctx: ProbeContext,
        repo: str,
        preferred: list[str],
        data: dict[str, Any],
        artifacts: list[ArtifactRef | None],
    ) -> tuple[str, str] | None:
        """A configuration and split to sample, from the viewer's list of splits (a wanted language first)."""
        url = f"{str(self.params.hf_rows_api).rstrip('/')}/splits?{urlencode({'dataset': repo})}"
        result, ref = await ctx.fetch(url, purpose="api", max_bytes=5_000_000)
        try:
            listed = (result.json() or {}).get("splits") if result.ok else None
        except ValueError:
            listed = None
        pairs = [
            (str(item["config"]), str(item["split"]))
            for item in listed or []
            if isinstance(item, dict) and item.get("config") and item.get("split")
        ]
        if not pairs:
            data["samples"].append({"url": url, "status": result.status, "error": result.error or _api_error(result)})
            return None
        artifacts.append(ref)

        def rank(pair: tuple[str, str]) -> tuple[bool, bool]:
            return (not any(code in preferred for code in name_languages(pair[0])), pair[1] != "train")

        return min(pairs, key=rank)

    async def _huggingface_files(
        self,
        ctx: ProbeContext,
        repo: str,
        preferred: list[str],
        data: dict[str, Any],
        artifacts: list[ArtifactRef | None],
        samples: list[Sample],
    ) -> None:
        """A sample from the repository's data files, when the dataset viewer gave none.

        A file named after a wanted language comes first, then files that name no language; a file
        of another language is not sampled when languages are wanted (its text would say nothing
        about the wanted part). Files tried before (by the language-folder reader) are left out.
        """
        if any(_refused(entry) for entry in data["samples"]):
            return  # private or gated, or downloads refused: the other files would be too
        listing = await self._hf_list(ctx, repo, "", artifacts, recursive=True) or []
        tried = {entry.get("file") for entry in data["samples"]}
        wanted = set(preferred)
        ranked: list[tuple[int, int, int, str]] = []
        for e in listing:
            path, size = str(e["path"]), int(e.get("size") or 0)
            if e.get("type") != "file" or size < 64 or path in tried or _HF_NOT_DATA.search(path):
                continue
            if file_role(path) != "text" and container_kind(path) is None:
                continue  # a format the sampler cannot read (Arrow, audio, images …)
            named = {code for segment in path.split("/") for code in name_languages(segment)}
            if named and wanted and not named & wanted:
                continue
            ranked.append((0 if named & wanted else 1, _hf_data_rank(path), -size, path))
        for _language, _rank, size, path in sorted(ranked)[:2]:
            link = f"{self.params.hf_api.rstrip('/')}/datasets/{repo}/resolve/main/{quote(path)}"
            entry: dict[str, Any] = {"url": link, "file": path, "from": "repository files"}
            found = await self._sample_file(ctx, path, link, -size, artifacts, entry)
            data["samples"].append(entry)
            if found:
                samples.extend(found[: self.params.max_samples])
                return
            if _refused(entry):
                return  # the repository's files need a login, or their host is refused


MAX_LICENCE_STATEMENTS = 10


def _licence_statements(
    ctx: ProbeContext, text: str, name: str, ref: ArtifactRef | None, found: list[dict[str, Any]]
) -> None:
    """Licence statements in the text of an opened document, one per licence (the first found)."""
    for match in ctx.knowledge.licenses.match_text(text):
        if len(found) >= MAX_LICENCE_STATEMENTS:
            return
        if any(item["id"] == match.license.id for item in found):
            continue
        found.append(
            {
                "id": match.license.id,
                "family": match.license.family,
                "raw": match.matched,
                "file": name,
                **ctx.excerpt(ref, text, match.start, match.end),
            }
        )
