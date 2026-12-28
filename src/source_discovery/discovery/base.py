"""Discovery layer interfaces."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar

from source_discovery.core.errors import FetchError
from source_discovery.core.knowledge import KnowledgeBase
from source_discovery.core.models import Candidate, Provenance, SourceKind
from source_discovery.core.plugin import Plugin, PluginKind
from source_discovery.evidence.base import EvidenceStore
from source_discovery.http.fetcher import Fetcher, FetchResult, QueryParams
from source_discovery.storage.catalog import Catalog

__all__ = ["Discoverer", "DiscoveryContext"]


def failure(result: FetchResult) -> str:
    """A short description of a failed API request, with the API's own error message if any."""
    if result.error:
        return result.error
    reason = f"HTTP {result.status}"
    if result.content and result.status >= 400:
        detail = ""
        try:
            body = result.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            found = body.get("message") or body.get("error") or body.get("detail")
            errors = body.get("errors")
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                messages = errors[0].get("messages") or errors[0].get("message")
                found = f"{found}: {messages}" if found else messages
            detail = str(found or "")
        elif not result.is_html:
            detail = result.text()[:200]
        detail = " ".join(detail.split())[:240]
        if detail:
            reason = f"{reason} ({detail})"
    return reason


@dataclass
class DiscoveryContext:
    """What a discoverer may use: the polite fetcher, the catalog (read-only use) and
    the evidence store, where raw API responses are archived for provenance."""

    fetcher: Fetcher
    catalog: Catalog
    store: EvidenceStore | None
    knowledge: KnowledgeBase
    run_id: str
    discoverer_id: str
    plugin_name: str
    limit: int
    store_responses: bool = True
    variables: dict[str, Any] = field(default_factory=dict)
    log: logging.Logger = field(default_factory=lambda: logging.getLogger("source_discovery.discovery"))
    last_artifact: str | None = None
    last_url: str | None = None
    requests: int = 0
    # Parts of the discovery that failed (one query, pattern or endpoint) while the others went on.
    errors: list[str] = field(default_factory=list)
    failed_in_a_row: int = 0

    def failed(self, part: str, error: object) -> None:
        """Record that one part of the discovery failed; the discoverer goes on with the others."""
        message = f"{part}: {error}"
        self.log.warning("discoverer %s: %s", self.discoverer_id, message)
        self.errors.append(message)
        self.failed_in_a_row += 1

    def skipped(self, part: str, error: object) -> None:
        """Record that one part of the discovery failed, one the discovery can do without: a
        warning, not an error, though it counts toward two failures in a row (see unavailable()).
        The discoverer says at the end whether what was skipped leaves the discovery undone."""
        self.log.warning("discoverer %s: %s: %s", self.discoverer_id, part, error)
        self.failed_in_a_row += 1

    def succeeded(self) -> None:
        self.failed_in_a_row = 0

    def unavailable(self, rest: list[str]) -> bool:
        """After two failed parts in a row the service is taken for down: the *rest* is not queried."""
        if self.failed_in_a_row < 2 or not rest:
            return False
        shown = ", ".join(rest[:10]) + (f" … ({len(rest)} in all)" if len(rest) > 10 else "")
        self.errors.append(f"not queried after two failures in a row: {shown}")
        return True

    async def sleep(self, seconds: float) -> None:
        """Wait before asking a service again, by the run's clock."""
        await self.fetcher.pause(seconds)

    def _archive(self, result: FetchResult) -> None:
        self.last_url = result.final_url
        self.last_artifact = None
        if self.store is not None and self.store_responses and result.content:
            ref = self.store.put_artifact(result.content, media_type=result.media_type, url=result.final_url)
            self.last_artifact = ref.sha256

    async def get(
        self,
        url: str,
        *,
        params: QueryParams | None = None,
        headers: Mapping[str, str] | None = None,
        purpose: str = "api",
        max_bytes: int | None = None,
        timeout: float | None = None,
        use_cache: bool = True,
    ) -> FetchResult:
        """*url*'s answer; ``use_cache=False`` asks again whatever the run was answered before."""
        self.requests += 1
        result = await self.fetcher.fetch(
            url,
            params=params,
            headers=headers,
            purpose=purpose,
            max_bytes=max_bytes,
            timeout=timeout,
            use_cache=use_cache,
        )
        if result.ok:
            self._archive(result)
        return result

    async def get_json(
        self,
        url: str,
        *,
        params: QueryParams | None = None,
        headers: Mapping[str, str] | None = None,
        purpose: str = "api",
    ) -> Any:
        """GET JSON or raise :class:`FetchError`."""
        self.requests += 1
        data, result = await self.fetcher.fetch_json(url, params=params, headers=headers, purpose=purpose)
        if data is None:
            raise FetchError(f"{result.final_url}: {failure(result)}")
        self._archive(result)
        return data

    async def get_text(
        self,
        url: str,
        *,
        params: QueryParams | None = None,
        headers: Mapping[str, str] | None = None,
        purpose: str = "api",
    ) -> str:
        result = await self.get(url, params=params, headers=headers, purpose=purpose)
        if not result.ok:
            raise FetchError(f"{result.final_url}: {failure(result)}")
        return result.text()

    def provenance(
        self,
        *,
        query: str | None = None,
        api_url: str | None = None,
        rank: int | None = None,
        artifact: str | None = None,
    ) -> Provenance:
        """Where a candidate came from: by default the last API response, which a discoverer that
        gathers what it emits over many requests names itself (*api_url*, *artifact*)."""
        return Provenance(
            discoverer=self.discoverer_id,
            plugin=self.plugin_name,
            query=query,
            api_url=api_url or self.last_url,
            artifact=artifact or self.last_artifact,
            rank=rank,
            run_id=self.run_id,
        )

    def candidate(
        self,
        uri: str,
        *,
        kind: str = SourceKind.WEBSITE,
        title: str | None = None,
        description: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        query: str | None = None,
        rank: int | None = None,
        priority_hint: float = 0.0,
        api_url: str | None = None,
        artifact: str | None = None,
    ) -> Candidate:
        return Candidate(
            uri=uri,
            kind=kind,
            title=(title or None) and str(title)[:500],
            description=(description or None) and str(description)[:2000],
            metadata={k: v for k, v in (metadata or {}).items() if v not in (None, "", [], {})},
            provenance=self.provenance(query=query, rank=rank, api_url=api_url, artifact=artifact),
            priority_hint=priority_hint,
        )


class Discoverer(Plugin):
    """Finds candidate sources. Subclasses implement :meth:`discover` as an async generator."""

    kind: ClassVar[PluginKind] = PluginKind.DISCOVERER

    def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:  # pragma: no cover
        raise NotImplementedError
