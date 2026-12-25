# Writing plugins

Everything the engine does is done by plugins; the built-ins use the same interfaces
as third-party plugins. There are seven kinds:

| Kind | Base class | Entry point group | Implements |
|---|---|---|---|
| discoverer | `source_discovery.discovery.base.Discoverer` | `source_discovery.discoverers` | `async def discover(ctx)` yielding candidates |
| probe | `source_discovery.verification.base.Probe` | `source_discovery.probes` | `async def collect(ctx)` returning an evidence draft |
| criterion | `source_discovery.verification.base.Criterion` | `source_discovery.criteria` | `def evaluate(ctx)` returning a result |
| classifier | `source_discovery.classification.base.Classifier` | `source_discovery.classifiers` | `def classify(ctx)` returning labels |
| prioritiser | `source_discovery.prioritization.base.Prioritizer` | `source_discovery.prioritizers` | `def score(item)` returning a priority |
| reporter | `source_discovery.reporting.base.Reporter` | `source_discovery.reporters` | `def write(report, output_dir)` returning files |
| evidence store | `source_discovery.evidence.base.EvidenceStore` | `source_discovery.evidence_stores` | artefact and record storage |

A complete, tested example package lives in
[examples/plugins/sd-readability](../examples/plugins/sd-readability): a readability
probe and criterion (Flesch for English, Ateşman for Turkish) and a reporter that writes
a URL list.

## Anatomy of a plugin

```python
from typing import ClassVar

from pydantic import Field

from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Criterion, CriterionContext


class HostLengthParams(Params):          # validated parameters; unknown keys are errors
    max_length: int = Field(default=30, ge=1, description="Longer host names fail.")


class HostLength(Criterion):
    """Short host names are easier to cite."""   # shown by `plugins list` / `plugins describe`

    name: ClassVar[str] = "host_length"   # default plugin name
    version: ClassVar[str] = "1.0.0"      # recorded with every result / evidence record
    Params = HostLengthParams
    params: HostLengthParams

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        length = len(ctx.source.host)
        status = Status.PASS if length <= self.params.max_length else Status.FAIL
        return self.result(status, score=1 - length / 100, message=f"{length} characters")
```

* `Params` is a Pydantic model; the profile's `params:` mapping is validated against it
  and its JSON schema appears in `plugins describe`.
* `self.id` is the instance id from the profile, `self.params` the validated parameters,
  `self.env` the plugin environment (`knowledge`, `vars`, `profile_name`,
  `workspace`, `resolve_path()`), `self.log` a logger.
* `setup()` is called after validation — precompile expressions or regexes there and
  raise `ConfigError` for invalid combinations, so `config validate` reports them.
* `api_version` (default: the current plugin API, 1) lets the engine refuse plugins
  written for a newer API.

## Registering plugins

**Entry points** (recommended for packages) — in your `pyproject.toml`:

```toml
[project.entry-points."source_discovery.criteria"]
host_length = "my_package.criteria:HostLength"
```

The entry point name is the plugin name used in profiles. After `pip install`, every
profile can use `plugin: host_length`; `sdisc plugins list` shows it. A plugin that
fails to import is reported and skipped; it does not break the engine.

**Modules listed in a profile** — no packaging needed:

```yaml
plugins:
  paths: [./plugins]           # added to sys.path (relative to the profile)
  modules: [my_plugins]        # imported; register_plugins(registry) is called if present
```

```python
def register_plugins(registry):
    registry.register(HostLength)
```

**Direct references** — `plugin: "my_package.criteria:HostLength"` imports the class
(disable with `plugins.allow_module_refs: false`).

## Discoverers

```python
from collections.abc import AsyncIterator

from source_discovery.discovery.base import Discoverer, DiscoveryContext
from source_discovery.core.models import Candidate


class GitHubTopic(Discoverer):
    """Repositories tagged with a GitHub topic."""

    name = "github_topic"
    Params = GitHubTopicParams            # topic: str, max_results: int …

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        data = await ctx.get_json("https://api.github.com/search/repositories",
                                  params={"q": f"topic:{self.params.topic}", "per_page": 100})
        for rank, repo in enumerate(data.get("items", [])):
            yield ctx.candidate(repo["html_url"], kind="repository", title=repo["full_name"],
                                description=repo.get("description"),
                                metadata={"license": (repo.get("license") or {}).get("spdx_id")},
                                query=self.params.topic, rank=rank)
```

* Use `ctx.get`, `ctx.get_json` and `ctx.get_text`: they go through the polite fetcher
  (rate limits, retries, size limits, private-network guard) and archive the raw API
  response, whose hash ends up in the candidate's provenance.
* `ctx.candidate()` builds a candidate with provenance. Metadata keys such as
  `license`, `language(s)`, `size_bytes`, `updated` become **claims** that the
  `declared` probe turns into evidence.
* Stop when `ctx.limit` candidates were yielded; the engine also enforces limits.
* Only use free, key-less APIs in shared plugins, or read credentials from the
  environment, never from the profile.

## Probes

```python
class CopyrightYear(Probe):
    """Finds the most recent copyright year in the landing page footer."""

    name = "copyright_year"
    provides = "copyright_year"           # evidence kind; criteria request it by this name

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft | None:
        document = await ctx.document()   # parsed landing page (fetched once per source)
        if document is None:
            return self.draft(ctx, {"year": None}, confidence=0.2)
        years = [int(y) for y in re.findall(r"©\s*(?:\d{4}\s*[-–]\s*)?(\d{4})", document.footer_text())]
        return self.draft(ctx, {"year": max(years, default=None)},
                          artifacts=[ctx.landing_artifact], method="observation")
```

`ProbeContext` offers:

| Member | Use |
|---|---|
| `await ctx.landing()`, `await ctx.document()`, `ctx.landing_artifact` | the landing page response, its parsed HTML and its archived artefact (shared by all probes) |
| `await ctx.samples(n)` | sampled internal pages (`url`, `result`, `document`, `text`, `artifact`), fetched once per source |
| `await ctx.fetch(url, purpose="verify")` | any other request through the polite fetcher; returns the result and the archived artefact |
| `await ctx.require(kind)` | evidence of another kind, running its probe on demand (cycles are detected) |
| `ctx.archive(bytes)`, `ctx.excerpt(ref, text, start, end)` | store an artefact; build a verifiable quote |
| `ctx.source`, `ctx.knowledge`, `ctx.config`, `ctx.http`, `ctx.variables` | the source, knowledge bases and configuration |

Return `self.draft(ctx, data, artifacts=..., confidence=..., method=..., derived_from=...)`.
Exceptions are caught and stored as `error` evidence. Keep `data` JSON-serialisable and
reasonably small; put large raw content into artefacts.

## Criteria

* Declare the evidence you read with `requires = ("kind", …)`, or override
  `required_evidence()` when it depends on parameters. Only required probes run.
* Override `depends_on()` to read results of other criteria (`ctx.results`); the engine
  orders criteria accordingly and rejects cycles.
* `evaluate()` must be **pure**: no network, no clock-dependent randomness, no writes.
  That is what makes `rescore` and reproducible reports possible.
* Use `self.missing(ctx, "kind")` to return `unknown`/`error` when evidence is absent
  or failed, and cite evidence with `evidence=ctx.ids("kind")`.
* Return `unknown` rather than guessing; profiles decide how unknowns are weighted.

## Classifiers

```python
class TldLabel(Classifier):
    name = "tld_label"

    def classify(self, ctx: ClassifierContext) -> list[Label]:
        return [self.label("tld", ctx.source.host.rsplit(".", 1)[-1], confidence=1.0, reason="host name")]
```

`ClassifierContext` has `source`, `evidence`, `results`, `labels` (of earlier
classifiers), `data(kind)` and `rule_context()`.

## Prioritisers

Implement `score(item: PriorityInput) -> PriorityResult` (the input has `source`,
`results`, `labels`); override `rank(results)` for non-standard ordering. Record
`contributions`, `reasons` and `adjustments` so rankings stay explainable.

## Reporters

Implement `write(report: ReportData, output_dir: Path) -> list[Path]`. `report.rows`
are in rank order; each row has `source`, `priority`, `results`, `labels`, `evidence`
(latest record per kind) and `discoveries`. `report.header()` and `row.to_dict()`
give JSON-ready structures. Reporters must not change state. Neutralise untrusted text
for the target format (the built-in CSV reporter guards against spreadsheet formula
injection, the HTML reporter escapes everything).

`report.rows` is a sequence that does not hold its rows. A report of a large catalog would
not fit in memory, so the rows are read from the catalog as they are used: each pass over
them, each slice you go through and each row you take by index reads them again. Write
row by row instead of collecting the rows. For counts, use `report.summary()` (rows in
all, ranked, excluded, not prioritised, and by tier); for the label columns, use
`report.label_names()`. Neither reads the rows.

The data of the rows' evidence is most of a row. Return `False` from
`needs_evidence_data()` if your reporter does not read `row.evidence[kind].data`. When no
configured reporter needs that data, rows carry evidence without it. The default is
`True`, so a reporter that reads the data keeps working.

## Evidence stores

Subclass `EvidenceStore` and implement artefact (`put_artifact`, `get_artifact`,
`has_artifact`) and record operations (`add`, `get`, `latest`, `history`,
`iter_evidence`, `seal_run`, `verify` …); see `source_discovery/evidence/store.py` for the
reference implementation. Select it with `evidence.store.plugin`. `prune_artifacts` and
`run_root` are optional: by default a store keeps every artefact, and a run that did not
end is sealed again (`seal_run` gives the same root).

## Testing

Criteria are pure functions, so most tests need no network:

```python
from source_discovery.evidence.base import make_evidence
from source_discovery.core.models import EvidenceDraft, Source
from source_discovery.verification.base import CriterionContext

draft = EvidenceDraft(kind="copyright_year", subject="https://example.org/", data={"year": 2019})
evidence = make_evidence(draft, source_id="s1", probe="copyright_year", probe_version="1", run_id=None)
ctx = CriterionContext(source=Source(id="s1", uri="https://example.org/", host="example.org"),
                       evidence={"copyright_year": evidence})
assert MyCriterion({"max_age": 5}).evaluate(ctx).status == "fail"
```

For probes and discoverers, pass an `httpx.MockTransport` to `Pipeline(...,
transport=...)` as the project's own tests do (`tests/mockweb.py`).

## Guidelines

* Be polite: never bypass the fetcher, robots.txt or rate limits.
* Never store raw personal data in evidence; mask or count.
* Prefer evidence over conclusions in probes, and conclusions with citations in criteria.
* Keep use-case decisions out of plugins: expose parameters and let profiles decide.
