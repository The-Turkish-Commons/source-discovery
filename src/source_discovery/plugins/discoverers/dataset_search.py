"""Dataset search discoverer: websites found through the rows of datasets built from them.

Corpora of web pages (FineWeb, HPLT, CulturaX …) keep the address of every page they hold. The
Hugging Face Dataset Viewer searches the rows of a dataset (``/search``: full text) or filters
them (``/filter``: a SQL condition). This discoverer runs a list of such searches over the rows of
some datasets, for example the phrases with which pages state an open licence ("Creative Commons
Atıf 4.0 Uluslararası Lisansı"), and emits the websites the matching rows come from, the sites
with the most matching pages first.

A full-text search also returns rows that contain only some of the words searched for: a row is
kept only when its text contains the phrase itself (letter case, accents and punctuation aside),
unless ``confirm`` is off.

What a row says is not taken for what its site says now: the row is an old copy made by someone
else, and a sentence on one page ("photo: CC BY-SA") does not license a whole site. Candidates
carry no licence claim; a site found here is verified like any other, on the site itself.

The Dataset Viewer searches the whole of a small dataset but only the first rows of a large one
(roughly its first 5 GB), which its answers say (``partial``). A small split sampled from the
whole corpus, such as FineWeb-2's ``test``, widens the reach.

A dataset that is missing, gated or not searchable is skipped with a warning. When the Dataset
Viewer says to slow down (429: its rate limit, lower without a token), the page is asked again
after a wait (``rate_limit_pause``, or the wait it names), within ``max_rate_limit_wait``. A token
that is refused where none is needed (mistyped, expired) is dropped with a warning; when no
dataset at all can be searched, that is an error (to be tried again, not done). The searches
that fail are tried once more at the end, after ``retry_pause``, never answered from the run's
cache. What is still not done then is named
in a warning when the dataset never answered while others did (it has no search index, say) or
when at most half of its searches are left (queries too heavy for it, say); it is an error, which
has the discovery done again later, when the dataset stopped answering or nothing answered at all.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from source_discovery.core.errors import FetchError
from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.core.urls import host_matches, host_of, is_http_url, site_root
from source_discovery.discovery.base import Discoverer, DiscoveryContext, failure
from source_discovery.http.fetcher import FetchResult, advertised_wait
from source_discovery.plugins.discoverers._util import get_path, log_hint

#: Columns that hold the address of a page, in the order they are looked for.
URL_COLUMNS = ("url", "u", "URL", "link", "source_url", "page_url", "uri", "warc-target-uri", "warc_target_uri")
#: Columns that hold the text of a page, in the order they are looked for.
TEXT_COLUMNS = ("text", "content", "raw_content", "document", "body", "article", "page_content")
#: A dataset that cannot be searched (missing, gated without a token, not searchable) is skipped.
UNSEARCHABLE = frozenset({401, 403, 404, 501})
#: A request the service refuses: a malformed condition (/filter) is skipped and the others go on;
#: a full-text search, whatever its words, is refused only when the split cannot be searched.
REFUSED = frozenset({400, 422})
MAX_RESPONSE_BYTES = 50_000_000
#: the longest wait in one go when the Dataset Viewer asks to slow down
MAX_RATE_LIMIT_PAUSE = 900.0
MAX_EXAMPLES = 3
MAX_QUERIES_LISTED = 10
EXCERPT_CHARS = 120

# Folding for matching: letter case and the accents of Latin letters (Turkish ones first). One
# character for one, so that a match in the folded text is at the same place in the text.
_FOLDED = {
    "ç": "c", "Ç": "c", "ğ": "g", "Ğ": "g", "ı": "i", "İ": "i", "ö": "o", "Ö": "o", "ş": "s", "Ş": "s",
    "ü": "u", "Ü": "u", "â": "a", "Â": "a", "î": "i", "Î": "i", "û": "u", "Û": "u",
    "á": "a", "à": "a", "ä": "a", "ã": "a", "å": "a", "Á": "a", "À": "a", "Ä": "a", "Ã": "a", "Å": "a",
    "é": "e", "è": "e", "ê": "e", "ë": "e", "É": "e", "È": "e", "Ê": "e", "Ë": "e",
    "í": "i", "ì": "i", "ï": "i", "Í": "i", "Ì": "i", "Ï": "i",
    "ó": "o", "ò": "o", "ô": "o", "õ": "o", "Ó": "o", "Ò": "o", "Ô": "o", "Õ": "o",
    "ú": "u", "ù": "u", "Ú": "u", "Ù": "u", "ñ": "n", "Ñ": "n",
}  # fmt: skip
_FOLD = str.maketrans(_FOLDED)
_WORD = re.compile(r"\w+")


def fold(text: str) -> str:
    """*text* in lower case and without accents, one character for each of its characters."""
    return text.translate(_FOLD).lower()


def phrase_pattern(phrase: str) -> re.Pattern[str] | None:
    """A pattern that finds *phrase* in folded text, whatever punctuation or spacing separates its words."""
    words = _WORD.findall(fold(phrase))
    if not words:
        return None
    return re.compile(r"(?<!\w)" + r"[\W_]*".join(re.escape(word) for word in words) + r"(?!\w)")


def find_phrase(pattern: re.Pattern[str], text: str) -> str | None:
    """The passage of *text* around the first match of *pattern*, or None."""
    folded = fold(text)
    match = pattern.search(folded)
    if match is None:
        return None
    source = text if len(folded) == len(text) else folded
    left, right = max(0, match.start() - EXCERPT_CHARS), min(len(source), match.end() + EXCERPT_CHARS)
    passage = " ".join(source[left:right].split())
    return ("…" if left else "") + passage + ("…" if right < len(source) else "")


class DatasetTarget(BaseModel):
    """A split of a dataset to search."""

    model_config = ConfigDict(extra="forbid")

    dataset: str = Field(description="Repository id, e.g. 'HuggingFaceFW/fineweb-2'.")
    config: str = "default"
    split: str = "train"
    url_column: str | None = Field(
        default=None, description="Dotted path of the page address; found by itself when left out (url, u, link …)."
    )
    text_column: str | None = Field(
        default=None, description="Column with the text of the page, in which a match is confirmed; found by itself."
    )

    @property
    def label(self) -> str:
        return f"{self.dataset} {self.config}/{self.split}"


class DatasetSearchParams(Params):
    datasets: list[DatasetTarget] = Field(min_length=1, description="The dataset splits searched.")
    queries: list[str] = Field(
        default_factory=list,
        description="Full-text searches (Dataset Viewer /search), each run in every dataset.",
    )
    filters: list[str] = Field(
        default_factory=list,
        description="SQL conditions (Dataset Viewer /filter), e.g. \"url\" LIKE '%.edu.tr/%'.",
    )
    rows_per_query: int = Field(default=200, ge=1, le=10_000, description="Rows read at most per search and dataset.")
    page_size: int = Field(default=100, ge=1, le=100)
    confirm: bool = Field(
        default=True,
        description=(
            "Keep a row of a full-text search only when its text contains the phrase (letter case, accents "
            "and punctuation aside): the search also returns rows with only some of its words."
        ),
    )
    min_pages: int = Field(default=1, ge=1, description="Matching pages a site needs to be emitted.")
    max_results: int = Field(default=1000, ge=1)
    exclude_hosts: list[str] = Field(
        default_factory=list,
        description=(
            "Hosts not emitted (suffix patterns, as in discovery.exclude_hosts): platforms where the pages "
            "of many authors share one host, which would otherwise rank first."
        ),
    )
    emit: Literal["host", "url"] = Field(
        default="host", description="host: the websites of the matching pages; url: the pages themselves."
    )
    endpoint: str = "https://datasets-server.huggingface.co"
    timeout: float = Field(
        default=60.0,
        gt=0,
        description="Seconds to wait for one answer (in place of http.timeout): a search in a large dataset is slow.",
    )
    retry_pause: float = Field(
        default=60.0,
        ge=0,
        description="Seconds to wait before the searches that failed are tried once more, at the end of the run.",
    )
    rate_limit_pause: float = Field(
        default=120.0,
        ge=0,
        description=(
            "Seconds to wait when the Dataset Viewer answers 429 (too many requests) before the same page is asked "
            "again, or the wait its answer names; doubled while it keeps saying so, up to 15 minutes."
        ),
    )
    max_rate_limit_wait: float = Field(
        default=3600.0,
        ge=0,
        description="Seconds of such waits in a run at most; then a search answered 429 counts as failed.",
    )
    token_env: str | None = Field(
        default="HF_TOKEN",
        description=(
            "Environment variable holding an optional Hugging Face token (read access is enough): gated datasets, "
            "and a higher rate limit. A token the viewer refuses is dropped for the run, with a warning."
        ),
    )

    @model_validator(mode="after")
    def _something_to_search(self) -> DatasetSearchParams:
        if not any(q.strip() for q in self.queries) and not any(f.strip() for f in self.filters):
            raise ValueError("give at least one of queries or filters")
        return self


class _Unsearchable(Exception):
    """The dataset split cannot be searched."""


class _Refused(Exception):
    """The service refused this one search."""


@dataclass
class _Site:
    url: str
    query: str
    api_url: str | None
    artifact: str | None
    excerpt: str | None = None
    pages: set[str] = field(default_factory=set)
    queries: set[str] = field(default_factory=set)
    datasets: set[str] = field(default_factory=set)
    examples: list[str] = field(default_factory=list)
    partial: bool = False


_Search = tuple[DatasetTarget, str, str]  # (dataset split, "search" or "filter", query or condition)


@dataclass
class _Run:
    columns: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    partial: set[str] = field(default_factory=set)
    read: dict[str, int] = field(default_factory=dict)
    kept: dict[str, int] = field(default_factory=dict)
    #: dataset splits that answered at least once, and those that cannot be searched (and why)
    answered: set[str] = field(default_factory=set)
    unsearchable: dict[str, str] = field(default_factory=dict)
    #: per dataset split, why its searches of the last pass failed
    failed: dict[str, list[str]] = field(default_factory=dict)
    #: the next wait for the Dataset Viewer's rate limit (0: the first one), and the seconds waited
    next_pause: float = 0.0
    waited: float = 0.0
    #: the headers of the requests (the token's is dropped once it is refused)
    headers: dict[str, str] = field(default_factory=dict)


class DatasetSearchDiscoverer(Discoverer):
    """Searches the rows of datasets (Hugging Face Dataset Viewer) and emits the websites of the matching pages."""

    name: ClassVar[str] = "dataset_search"
    version: ClassVar[str] = "1.0.0"
    Params = DatasetSearchParams
    params: DatasetSearchParams

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        limit = min(self.params.max_results, ctx.limit)
        token = os.environ.get(self.params.token_env, "").strip() if self.params.token_env else ""
        queries = list(dict.fromkeys(q.strip() for q in self.params.queries if q.strip()))
        filters = list(dict.fromkeys(f.strip() for f in self.params.filters if f.strip()))
        searches = [(target, "search", query) for target in self.params.datasets for query in queries]
        searches += [(target, "filter", condition) for target in self.params.datasets for condition in filters]
        run = _Run(headers={"Accept": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
        sites: dict[str, _Site] = {}
        pages: set[str] = set()
        planned = Counter(target.label for target, _, _ in searches)
        every = max(1, len(searches) // 10)  # a progress line each tenth of the way
        todo: list[_Search] = searches
        for attempt in (1, 2):
            run.failed = {}
            untried: list[_Search] = []  # set aside without asking: tried first the next time
            failed: list[_Search] = []
            in_a_row: dict[str, int] = {}  # failed searches in a row, per dataset split
            for index, (target, mode, text) in enumerate(todo):
                if attempt == 1 and index and index % every == 0:
                    self._progress(ctx, index, len(todo), sites, pages)
                label = target.label
                if label in run.unsearchable:
                    continue
                if in_a_row.get(label, 0) >= 2:  # taken for down: the other datasets are still searched
                    untried.append((target, mode, text))
                    continue
                try:
                    async for url, excerpt in self._search(ctx, run, target, mode, text):
                        if self.params.emit == "url":
                            page = url.split("#", 1)[0]
                            if page in pages or self._excluded(url):
                                continue
                            pages.add(page)
                            yield ctx.candidate(
                                page,
                                kind=SourceKind.DOCUMENT,
                                metadata={"matched_queries": [text], "found_in": [label], "excerpt": excerpt},
                                query=text,
                                rank=len(pages),
                            )
                            if len(pages) >= limit:
                                return
                        else:
                            self._record(ctx, sites, url, target, text, excerpt, label in run.partial)
                except _Unsearchable as exc:
                    run.unsearchable[label] = str(exc)
                    ctx.log.warning("discoverer %s: %s cannot be searched, skipped: %s", ctx.discoverer_id, label, exc)
                    continue
                except _Refused as exc:
                    ctx.log.warning("discoverer %s: %s: search refused, skipped: %s", ctx.discoverer_id, label, exc)
                    continue
                except FetchError as exc:
                    ctx.log.warning("discoverer %s: %s: %s: %s", ctx.discoverer_id, label, text, exc)
                    run.failed.setdefault(label, []).append(str(exc))
                    in_a_row[label] = in_a_row.get(label, 0) + 1
                    failed.append((target, mode, text))
                    continue
                in_a_row[label] = 0
            # Those set aside first: two searches that keep failing (a query too heavy for the
            # dataset, say) must not have a dataset that answers taken for down again.
            todo = [item for item in (*untried, *failed) if item[0].label not in run.unsearchable]
            if not todo or attempt == 2:
                break
            labels = ", ".join(sorted({target.label for target, _, _ in todo}))
            ctx.log.warning(
                "discoverer %s: %d searches not done (%s); tried once more in %g s",
                ctx.discoverer_id,
                len(todo),
                labels,
                self.params.retry_pause,
            )
            await ctx.sleep(self.params.retry_pause)
        self._report_failures(ctx, run, todo, planned)
        if planned and set(planned) <= set(run.unsearchable):
            # Nothing was searched (the address of the viewer, the token …): an error, so that the
            # search is tried again, not taken for done with nothing found.
            reasons = dict.fromkeys(run.unsearchable[label] for label in planned)
            why = (
                next(iter(reasons))
                if len(reasons) == 1
                else "; ".join(f"{label}: {run.unsearchable[label]}" for label in planned)
            )
            ctx.errors.append(f"no dataset can be searched: {why}")
        for label in sorted(run.read):
            ctx.log.info(
                "discoverer %s: %s: %d rows read, %d kept%s",
                ctx.discoverer_id,
                label,
                run.read[label],
                run.kept.get(label, 0),
                " (the Dataset Viewer searches only the first rows of this split)" if label in run.partial else "",
            )
        if self.params.emit == "url":
            return
        ranked = sorted(sites.items(), key=lambda item: (-len(item[1].pages), -len(item[1].queries), item[0]))
        if ranked:
            ctx.log.info(
                "discoverer %s: %d sites with %d matching pages; the most: %s",
                ctx.discoverer_id,
                len(ranked),
                sum(len(site.pages) for _, site in ranked),
                ", ".join(f"{host} ({len(site.pages)})" for host, site in ranked[:10]),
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
                    "partial_search": site.partial or None,
                },
                query=site.query,
                rank=rank,
                priority_hint=log_hint(len(site.pages) * len(site.queries), 100),
                api_url=site.api_url,
                artifact=site.artifact,
            )
            emitted += 1
            if emitted >= limit:
                return

    def _progress(self, ctx: DiscoveryContext, done: int, total: int, sites: dict[str, _Site], pages: set[str]) -> None:
        found = len(pages) if self.params.emit == "url" else sum(len(site.pages) for site in sites.values())
        ctx.log.info(
            "discoverer %s: %d of %d searches done, %d matching pages%s so far",
            ctx.discoverer_id,
            done,
            total,
            found,
            f" on {len(sites)} sites" if self.params.emit == "host" else "",
        )

    @staticmethod
    def _report_failures(ctx: DiscoveryContext, run: _Run, todo: list[_Search], planned: Counter[str]) -> None:
        """Say which searches are still not done after two tries.

        A dataset split that never answered while others did is not searchable now (no search
        index, for one): it is skipped with a warning, as one that says it cannot be searched.
        One that answered and has at most half of its searches left was searched well enough:
        those left (queries too heavy for it, say) are named in a warning, as doing every search
        again for them would cost more than they bring. Otherwise (it stopped answering, or
        nothing answered at all) they are errors, which have the discovery done again later.
        """
        left: dict[str, list[str]] = {}
        for target, _, text in todo:
            left.setdefault(target.label, []).append(text)
        for label, texts in left.items():
            why = (run.failed.get(label) or ["no answer"])[-1]
            shown = ", ".join(texts[:5]) + (f" … ({len(texts)} in all)" if len(texts) > 5 else "")
            if run.answered and label not in run.answered:
                ctx.log.warning(
                    "discoverer %s: %s cannot be searched now, skipped: it never answered while others did (%s)",
                    ctx.discoverer_id,
                    label,
                    why,
                )
            elif label in run.answered and 2 * len(texts) <= planned[label]:
                ctx.log.warning(
                    "discoverer %s: %s: %d of %d searches not done after two tries, skipped (%s): %s",
                    ctx.discoverer_id,
                    label,
                    len(texts),
                    planned[label],
                    why,
                    shown,
                )
            else:
                ctx.errors.append(
                    f"{label}: {len(texts)} of {planned[label]} searches not done after two tries ({why}): {shown}"
                )

    def _excluded(self, url: str) -> bool:
        try:
            host = host_of(url)
        except ValueError:
            return True
        return not host or any(host_matches(host, pattern) for pattern in self.params.exclude_hosts)

    def _record(
        self,
        ctx: DiscoveryContext,
        sites: dict[str, _Site],
        url: str,
        target: DatasetTarget,
        query: str,
        excerpt: str | None,
        partial: bool,
    ) -> None:
        if self._excluded(url):
            return
        host = host_of(url)
        site = sites.get(host)
        if site is None:
            site = sites[host] = _Site(url=url, query=query, api_url=ctx.last_url, artifact=ctx.last_artifact)
        page = url.split("#", 1)[0]
        if page not in site.pages:
            site.pages.add(page)
            if len(site.examples) < MAX_EXAMPLES:
                site.examples.append(page)
        site.queries.add(query)
        site.datasets.add(target.label)
        site.excerpt = site.excerpt or excerpt
        site.partial = site.partial or partial

    async def _search(
        self,
        ctx: DiscoveryContext,
        run: _Run,
        target: DatasetTarget,
        mode: str,
        text: str,
    ) -> AsyncIterator[tuple[str, str | None]]:
        """``(page address, passage)`` of the rows a search returns that match it."""
        endpoint = f"{self.params.endpoint.rstrip('/')}/{mode}"
        pattern = phrase_pattern(text) if mode == "search" and self.params.confirm else None
        if mode == "search" and self.params.confirm and pattern is None:
            return  # nothing to look for: the query has no words
        offset = 0
        while offset < self.params.rows_per_query:
            length = min(self.params.page_size, self.params.rows_per_query - offset)
            params: list[tuple[str, Any]] = [
                ("dataset", target.dataset),
                ("config", target.config),
                ("split", target.split),
                ("query" if mode == "search" else "where", text),
                ("offset", offset),
                ("length", length),
            ]
            result = await self._ask(ctx, run, endpoint, params)
            where = f" (rows from {offset})" if offset else ""
            if result.ok:
                run.answered.add(target.label)
            else:
                reason = failure(result) + where
                if result.status in UNSEARCHABLE or (result.status in REFUSED and mode == "search"):
                    raise _Unsearchable(reason)
                if result.status in REFUSED:
                    raise _Refused(f"{text}: {reason}")
                raise FetchError(reason)
            try:
                data = result.json()
            except (ValueError, UnicodeDecodeError) as exc:
                raise FetchError(f"invalid JSON{where}: {exc}") from exc
            rows = data.get("rows") if isinstance(data, dict) else None
            if not isinstance(rows, list) or not rows:
                return
            if data.get("partial"):
                run.partial.add(target.label)
            url_column, text_column = run.columns.get(target.label) or self._columns(target, data, rows, pattern)
            run.columns[target.label] = (url_column, text_column)
            run.read[target.label] = run.read.get(target.label, 0) + len(rows)
            kept = 0
            for entry in rows:
                row = entry.get("row") if isinstance(entry, dict) else None
                if not isinstance(row, dict):
                    continue
                address = get_path(row, url_column)
                if not isinstance(address, str) or not is_http_url(address.strip()):
                    continue
                excerpt = None
                if pattern is not None and text_column is not None:
                    body = get_path(row, text_column)
                    excerpt = find_phrase(pattern, body) if isinstance(body, str) else None
                    if excerpt is None:
                        continue
                kept += 1
                yield address.strip(), excerpt
            run.kept[target.label] = run.kept.get(target.label, 0) + kept
            offset += len(rows)
            if len(rows) < length:
                return  # the last page
            if pattern is not None and not kept:
                return  # rows come best first: the next page would match even fewer of the words

    async def _ask(self, ctx: DiscoveryContext, run: _Run, endpoint: str, params: list[tuple[str, Any]]) -> FetchResult:
        """The Dataset Viewer's answer, asked again after a wait while it says to slow down (429).

        The rate limit is the client's, not a dataset's: going on with another dataset of the
        same service would only be refused too. A page is never answered from the run's cache,
        so that a search asked again is a new try. A token that is refused (401) where none is
        needed (mistyped, expired, revoked) is dropped for the rest of the run.
        """
        while True:
            result = await self._get(ctx, endpoint, params, run.headers)
            if result.status == 401 and "Authorization" in run.headers:
                anonymous = {name: value for name, value in run.headers.items() if name != "Authorization"}
                retry = await self._get(ctx, endpoint, params, anonymous)
                if retry.status != 401:  # the dataset is open: what was refused is the token
                    ctx.log.warning(
                        "discoverer %s: the token in %s was refused (%s); searching without it: renew the token",
                        ctx.discoverer_id,
                        self.params.token_env,
                        failure(result),
                    )
                    run.headers = anonymous
                result = retry  # else the dataset needs a token this one does not open: it cannot be searched
            if result.status != 429:
                if result.ok:
                    run.next_pause = 0.0
                return result
            if self.params.rate_limit_pause <= 0:
                return result  # no waiting asked for: the search counts as failed
            # The wait the answer names; when it names none, or said so again right after a
            # wait (it was wrong), a longer one each time.
            pause = advertised_wait(result)
            if pause is None or run.next_pause:
                pause = max(pause or 0.0, run.next_pause or self.params.rate_limit_pause)
            pause = min(max(pause, 1.0), MAX_RATE_LIMIT_PAUSE)
            if run.waited + pause > self.params.max_rate_limit_wait:
                return result  # out of patience: the search counts as failed
            ctx.log.warning(
                "discoverer %s: the Dataset Viewer asks to slow down (%s); asked again in %g s",
                ctx.discoverer_id,
                failure(result),
                pause,
            )
            run.waited += pause
            run.next_pause = min(2 * pause, MAX_RATE_LIMIT_PAUSE)
            await ctx.sleep(pause)

    async def _get(
        self, ctx: DiscoveryContext, endpoint: str, params: list[tuple[str, Any]], headers: dict[str, str]
    ) -> FetchResult:
        return await ctx.get(
            endpoint,
            params=params,
            headers=headers,
            max_bytes=MAX_RESPONSE_BYTES,
            timeout=self.params.timeout,
            use_cache=False,
        )

    @staticmethod
    def _columns(
        target: DatasetTarget, data: dict[str, Any], rows: list[Any], pattern: re.Pattern[str] | None
    ) -> tuple[str, str | None]:
        """The columns with the page address and its text: named in the target, or found in the answer."""
        features = data.get("features") or []
        names = {f["name"] for f in features if isinstance(f, dict) and isinstance(f.get("name"), str)}
        first: dict[str, Any] = next(
            (e["row"] for e in rows if isinstance(e, dict) and isinstance(e.get("row"), dict)), {}
        )
        names.update(first)
        url_column = target.url_column or next((name for name in URL_COLUMNS if name in names), None)
        if url_column is None:
            url_column = next((k for k, v in first.items() if isinstance(v, str) and is_http_url(v.strip())), None)
        if url_column is None:
            raise _Unsearchable(f"no column with page addresses (set url_column; columns: {', '.join(sorted(names))})")
        text_column = target.text_column or next((name for name in TEXT_COLUMNS if name in names), None)
        if text_column is None:
            strings = [(len(v), k) for k, v in first.items() if isinstance(v, str) and k != url_column]
            text_column = max(strings)[1] if strings else None
        if pattern is not None and text_column is None:
            raise _Unsearchable("no text column to confirm matches in (set text_column, or confirm: false)")
        return url_column, text_column
