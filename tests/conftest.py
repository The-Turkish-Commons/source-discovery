from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from source_discovery.config.loader import load_profile
from source_discovery.pipeline import Pipeline
from tests.mockweb import MockWeb, no_sleep, public_resolver, standard_web

EXAMPLE_PROFILE = Path(__file__).resolve().parent.parent / "examples" / "profiles" / "turkish-commons" / "profile.yaml"
SEED_URLS = "[https://open.example.org/, https://closed.example.com/, https://arsiv.example.tr/]"


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SD_PROFILE", "SD_WORKSPACE", "SD_PROFILE_PATH", "SD_CONTACT", "ZENODO_TOKEN"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def web() -> MockWeb:
    return standard_web()


@pytest.fixture
def make_pipeline(tmp_path: Path, web: MockWeb) -> Iterator[Callable[..., Pipeline]]:
    created: list[Pipeline] = []

    def factory(
        profile: str = "default",
        overrides: list[str] | None = None,
        *,
        seeds: bool = True,
        workspace: Path | None = None,
        **kwargs: Any,
    ) -> Pipeline:
        # No browser unless a test brings its own renderer, whether or not Playwright is installed.
        kwargs.setdefault("renderer_factory", lambda fetcher, config: None)
        # No OCR unless a test turns it on, whether or not Tesseract is installed.
        items = ["http.per_host_delay=0", "http.retries=0", "verification.extraction.ocr.enabled=false"]
        if seeds:
            items.append(f"discovery.discoverers.seeds.params.urls={SEED_URLS}")
        items += overrides or []
        loaded = load_profile(profile, overrides=items)
        pipeline = Pipeline(
            loaded,
            workspace=workspace or tmp_path / "ws",
            transport=web.transport(),
            resolver=public_resolver,
            sleep=no_sleep,
            **kwargs,
        )
        created.append(pipeline)
        return pipeline

    yield factory
    for pipeline in created:
        pipeline.close()
