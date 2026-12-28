"""Dataset scan discoverer: websites found in the rows of datasets, read from their Parquet files.

Corpora of web pages (FineWeb, HPLT, mogan-turkish-web …) keep the address of every page they
hold. This discoverer reads some of the Parquet files of a dataset split from the Hugging Face Hub
and looks in the text of each row for a list of phrases, for example those with which pages state
an open licence ("Creative Commons Atıf 4.0 Uluslararası Lisansı"); it emits the websites the
matching rows come from, the sites with the most matching pages first.

Unlike ``dataset_search``, it does not depend on the Dataset Viewer's search service, which
answers only for datasets whose search index it has loaded ("the dataset index is loading" for
hours, late in 2026, for every large Turkish web corpus): the files are read here, so the number
of phrases costs no request, and a run reads the same sample whenever it runs.

A split's files are listed by the Hub (``/api/datasets/<id>/parquet/<config>/<split>``) and read
in an order spread over all of them (the middle one first), up to ``max_bytes`` per split: a
corpus is often in the order of its crawls or of its sites, and a sample spread over its files is
not only the first of them. A file is downloaded by ranges to a temporary file, read a batch of
rows at a time and deleted: the memory needed is that of one batch, not of the file. A file larger
than ``max_file_bytes`` is passed over.

A phrase matches when the text of a row contains its words in order, letter case, accents and
punctuation aside. What a row says is not taken for what its site says now: the row is an old copy
made by someone else, and a sentence on one page does not license a whole site. Candidates carry
no licence claim; a site found here is verified like any other, on the site itself.

Reading Parquet needs ``pyarrow`` (``pip install 'source-discovery[parquet]'``). A split that
cannot be listed, or none of whose files could be read, is an error, which has the discovery done
again later; a file that fails is passed over with a warning.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, model_validator

from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.core.urls import host_matches, host_of, is_http_url, site_root
from source_discovery.discovery.base import Discoverer, DiscoveryContext, failure
from source_discovery.plugins.discoverers._util import log_hint
from source_discovery.plugins.discoverers.commoncrawl import spread
from source_discovery.plugins.discoverers.dataset_search import (
    _WORD,
    MAX_EXAMPLES,
    MAX_QUERIES_LISTED,
    TEXT_COLUMNS,
    URL_COLUMNS,
    find_phrase,
    fold,
    phrase_pattern,
)

_NOT_A_WORD = re.compile(r"[\W_]+")
#: Rows read from a Parquet file at a time.
BATCH_ROWS = 500
#: Bytes asked for in one range request.
CHUNK_BYTES = 16_000_000


def phrase_key(phrase: str) -> str:
    """*phrase* folded, its words separated by one space and the whole between spaces."""
    return " " + " ".join(_WORD.findall(fold(phrase))) + " "


def words_of(text: str) -> str:
    """*text* folded, every run of punctuation and spaces one space, the whole between spaces."""
    return " " + _NOT_A_WORD.sub(" ", fold(text)) + " "


class ScanTarget(BaseModel):
    """A split of a dataset to read."""

    model_config = ConfigDict(extra="forbid")

    dataset: str = Field(description="Repository id, e.g. 'HuggingFaceFW/fineweb-2'.")
    config: str = "default"
    split: str = "train"
    url_column: str | None = Field(default=None, description="Column of the page address; found by itself.")
    text_column: str | None = Field(default=None, description="Column of the text of the page; found by itself.")
    max_bytes: int | None = Field(default=None, gt=0, description="Bytes of files read in this split (max_bytes).")

    @property
    def label(self) -> str:
        return f"{self.dataset} {self.config}/{self.split}"


class DatasetScanParams(Params):
    datasets: list[ScanTarget] = Field(min_length=1, description="The dataset splits read.")
    queries: list[str] = Field(min_length=1, description="Phrases looked for in the text of each row.")
    max_bytes: int = Field(
        default=1_000_000_000, gt=0, description="Bytes of Parquet files read per split at most, spread over its files."
    )
    max_file_bytes: int = Field(
        default=600_000_000, gt=0, description="A file larger than this is passed over (it would take too long)."
    )
    min_pages: int = Field(default=1, ge=1, description="Matching pages a site needs to be emitted.")
    max_results: int = Field(default=1000, ge=1)
    exclude_hosts: list[str] = Field(
        default_factory=list,
        description="Hosts whose pages are left out (platforms where many authors share one host), e.g. 'tumblr.com'.",
    )
    hub: str = Field(default="https://huggingface.co", description="The Hugging Face Hub.")
    timeout: float = Field(default=120.0, gt=0, description="Seconds to wait for one answer (one range of a file).")
    token_env: str | None = Field(
        default="HF_TOKEN", description="Environment variable holding an optional Hugging Face token (gated datasets)."
    )
    tmp_dir: str | None = Field(default=None, description="Where files are downloaded while read (the system's).")

    @model_validator(mode="after")
    def _phrases_have_words(self) -> DatasetScanParams:
        if not any(phrase_key(q).strip() for q in self.queries):
            raise ValueError("give at least one phrase with words")
        return self


@dataclass
class _Site:
    url: str
    query: str
    excerpt: str | None = None
    pages: set[str] = field(default_factory=set)
    queries: set[str] = field(default_factory=set)
    datasets: set[str] = field(default_factory=set)
    examples: list[str] = field(default_factory=list)


@dataclass
class _Split:
    files: int = 0
    read: int = 0  # files read
    failed: int = 0
    rows: int = 0
    matches: int = 0
    bytes: int = 0


class DatasetScanDiscoverer(Discoverer):
    """Reads Parquet files of datasets and emits the websites of the rows that contain given phrases."""

    name: ClassVar[str] = "dataset_scan"
    version: ClassVar[str] = "1.0.0"
    Params = DatasetScanParams
    params: DatasetScanParams

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        try:
            import pyarrow.parquet  # noqa: F401
        except ImportError:
            ctx.errors.append("reading Parquet files needs pyarrow: pip install 'source-discovery[parquet]'")
            return
        limit = min(self.params.max_results, ctx.limit)
        token = os.environ.get(self.params.token_env, "").strip() if self.params.token_env else ""
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        phrases = list(dict.fromkeys(q.strip() for q in self.params.queries if phrase_key(q).strip()))
        keys = [(phrase, phrase_key(phrase)) for phrase in phrases]
        sites: dict[str, _Site] = {}
        for target in self.params.datasets:
            await self._scan_split(ctx, target, keys, headers, sites)
        ranked = sorted(sites.items(), key=lambda item: (-len(item[1].pages), -len(item[1].queries), item[0]))
        ctx.log.info(
            "discoverer %s: %d sites with %d matching pages%s",
            ctx.discoverer_id,
            len(ranked),
            sum(len(site.pages) for _, site in ranked),
            "; the most: " + ", ".join(f"{host} ({len(site.pages)})" for host, site in ranked[:10]) if ranked else "",
        )
        emitted = 0
        for rank, (_host, site) in enumerate(ranked, start=1):
            if len(site.pages) < self.params.min_pages:
                continue
            yield ctx.candidate(
                site_root(site.url),
                kind=SourceKind.WEBSITE,
                metadata={
                    "matching_pages": len(site.pages),
                    "matched_queries": sorted(site.queries)[:MAX_QUERIES_LISTED],
                    "found_in": sorted(site.datasets),
                    "example_pages": site.examples,
                    "excerpt": site.excerpt,
                },
                query=site.query,
                rank=rank,
                priority_hint=log_hint(len(site.pages) * len(site.queries), 100),
            )
            emitted += 1
            if emitted >= limit:
                return

    async def _scan_split(
        self,
        ctx: DiscoveryContext,
        target: ScanTarget,
        keys: list[tuple[str, str]],
        headers: dict[str, str],
        sites: dict[str, _Site],
    ) -> None:
        label = target.label
        listing = (
            f"{self.params.hub.rstrip('/')}/api/datasets/{target.dataset}/parquet/"
            f"{quote(target.config, safe='')}/{quote(target.split, safe='')}"
        )
        result = await ctx.get(listing, headers=headers, timeout=self.params.timeout)
        urls: list[str] = []
        if result.ok:
            try:
                data = result.json()
            except ValueError:
                data = None
            if isinstance(data, list):
                urls = [url for url in data if isinstance(url, str) and is_http_url(url)]
        if not urls:
            why = failure(result) if not result.ok else "no Parquet file listed"
            ctx.errors.append(f"{label}: files not listed: {why}")
            return
        budget = target.max_bytes or self.params.max_bytes
        split = _Split(files=len(urls))
        for index in spread(len(urls), len(urls)):
            if split.bytes >= budget:
                break
            url = urls[index]
            path = await self._download(ctx, label, url, headers, split)
            if path is None:
                continue
            try:
                for page, phrase, text in self._matches(ctx, label, target, path, keys, split):
                    self._record(sites, page, phrase, text, label)
                split.read += 1
                # A file takes a minute or more to download and read: each says how far the reading is.
                ctx.log.info(
                    "discoverer %s: %s: file %d read (%.0f of %.0f MB), %d rows, %d matching, %d sites so far",
                    ctx.discoverer_id,
                    label,
                    split.read,
                    split.bytes / 1e6,
                    budget / 1e6,
                    split.rows,
                    split.matches,
                    len(sites),
                )
            except Exception as exc:  # a damaged or unexpected file: pyarrow raises many kinds
                split.failed += 1
                ctx.log.warning("discoverer %s: %s: %s not read: %s", ctx.discoverer_id, label, url, exc)
            finally:
                path.unlink(missing_ok=True)
        ctx.log.info(
            "discoverer %s: %s: %d of %d files read (%.0f MB), %d rows, %d matching%s",
            ctx.discoverer_id,
            label,
            split.read,
            split.files,
            split.bytes / 1e6,
            split.rows,
            split.matches,
            f", {split.failed} files not read" if split.failed else "",
        )
        if not split.read:
            ctx.errors.append(f"{label}: none of its files could be read")

    async def _download(
        self, ctx: DiscoveryContext, label: str, url: str, headers: dict[str, str], split: _Split
    ) -> Path | None:
        """*url* in a temporary file, read by ranges; None when it fails or is too large (said)."""
        handle, name = tempfile.mkstemp(suffix=".parquet", dir=self.params.tmp_dir)
        path = Path(name)
        current, offset, size = url, 0, None
        try:
            with os.fdopen(handle, "wb") as out:
                while size is None or offset < size:
                    ctx.requests += 1
                    result = await ctx.fetcher.fetch(
                        current,
                        headers={**headers, "Range": f"bytes={offset}-{offset + CHUNK_BYTES - 1}"},
                        purpose="api",
                        max_bytes=CHUNK_BYTES,
                        use_cache=False,
                        timeout=self.params.timeout,
                    )
                    if not result.ok or not result.content:
                        raise _Failed(failure(result) if not result.ok else "empty answer")
                    if result.status == 200:  # no ranges: the whole file in one answer
                        if result.truncated:
                            raise _Failed(f"larger than {CHUNK_BYTES:,} bytes and no ranges served")
                        size = len(result.content)
                    elif size is None:
                        size = _total(result.header("content-range"))
                        if size is None:
                            raise _Failed("no size in the answer (Content-Range)")
                        if size > self.params.max_file_bytes:
                            ctx.log.info(
                                "discoverer %s: %s: %s passed over: %d MB, more than max_file_bytes",
                                ctx.discoverer_id,
                                label,
                                url,
                                size // 1_000_000,
                            )
                            path.unlink(missing_ok=True)
                            return None
                    current = result.final_url  # the signed address the Hub sent us to
                    out.write(result.content)
                    offset += len(result.content)
                    split.bytes += len(result.content)
        except _Failed as exc:
            split.failed += 1
            ctx.log.warning("discoverer %s: %s: %s not read: %s", ctx.discoverer_id, label, url, exc)
            path.unlink(missing_ok=True)
            return None
        return path

    def _matches(
        self,
        ctx: DiscoveryContext,
        label: str,
        target: ScanTarget,
        path: Path,
        keys: list[tuple[str, str]],
        split: _Split,
    ) -> Iterator[tuple[str, str, str]]:
        """``(page address, phrase, text)`` of the rows of the file at *path* that contain a phrase."""
        import pyarrow.parquet as pq

        parquet = pq.ParquetFile(path)
        try:
            names = list(parquet.schema_arrow.names)
            url_column = target.url_column or next((c for c in URL_COLUMNS if c in names), None)
            text_column = target.text_column or next((c for c in TEXT_COLUMNS if c in names), None)
            if url_column not in names or text_column not in names:
                raise ValueError(f"no address or text column among {', '.join(names)}")
            for batch in parquet.iter_batches(batch_size=BATCH_ROWS, columns=[url_column, text_column]):
                for url, text in zip(
                    batch.column(url_column).to_pylist(), batch.column(text_column).to_pylist(), strict=True
                ):
                    split.rows += 1
                    if not isinstance(url, str) or not isinstance(text, str) or not is_http_url(url):
                        continue
                    found = words_of(text)
                    for phrase, key in keys:
                        if key in found:
                            split.matches += 1
                            yield url, phrase, text
                            break
        finally:
            parquet.close()

    def _excluded(self, host: str) -> bool:
        return not host or any(host_matches(host, pattern) for pattern in self.params.exclude_hosts)

    def _record(self, sites: dict[str, _Site], url: str, phrase: str, text: str, label: str) -> None:
        try:
            host = host_of(url)
        except ValueError:
            return
        if self._excluded(host):
            return
        site = sites.get(host)
        if site is None:
            site = sites[host] = _Site(url=url, query=phrase)
        page = url.split("#", 1)[0]
        if page not in site.pages:
            site.pages.add(page)
            if len(site.examples) < MAX_EXAMPLES:
                site.examples.append(page)
        site.queries.add(phrase)
        site.datasets.add(label)
        if site.excerpt is None:
            pattern = phrase_pattern(phrase)
            site.excerpt = find_phrase(pattern, text) if pattern is not None else None


class _Failed(Exception):
    """A file could not be downloaded."""


def _total(content_range: str | None) -> int | None:
    """The size of the whole file in ``Content-Range: bytes 0-99/1234``."""
    if not content_range or "/" not in content_range:
        return None
    total = content_range.rsplit("/", 1)[1].strip()
    return int(total) if total.isdigit() else None
