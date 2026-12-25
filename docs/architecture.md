# Architecture

Source Discovery is a pipeline of six **independent layers** that communicate only
through data models and storage interfaces. Every concrete behaviour — which sites
to look at, what to check, how much each check matters, how results are presented —
is provided by **plugins** and selected by a **profile**. The core contains no
use-case-specific logic.

```mermaid
flowchart LR
    P[Profile<br/>YAML] -->|configures| D & V & C & R & O
    subgraph Core
      D[1. Discovery] -->|Candidates| CAT[(Catalog<br/>SQLite)]
      CAT --> V[2. Verification]
      V -->|Evidence + artefacts| E[(3. Evidence store<br/>SQLite + CAS blobs)]
      V -->|Criterion results| CAT
      CAT --> C[4. Classification]
      E --> C
      C -->|Labels| CAT
      CAT --> R[5. Prioritisation]
      R -->|Scores, ranks, tiers| CAT
      CAT --> O[6. Reporting]
      E --> O
    end
    O --> F[JSON / JSONL / CSV<br/>Markdown / HTML]
    R -. feedback .-> D
```

## 1. Layers

| # | Layer | Package | Input | Output | Plugin kind |
|---|---|---|---|---|---|
| 1 | Discovery | `source_discovery.discovery` | profile, feedback view | `Candidate`s → catalog `sources` | `discoverer` |
| 2 | Verification | `source_discovery.verification` | `Source` | `Evidence` (via evidence store), `CriterionResult`s | `probe`, `criterion` |
| 3 | Evidence storage | `source_discovery.evidence` | evidence drafts, raw bytes | content-addressed artefacts, evidence records, manifests, exports | `EvidenceStore` backend |
| 4 | Classification | `source_discovery.classification` | source, evidence view, criterion results | `Label`s | `classifier` |
| 5 | Prioritisation | `source_discovery.prioritization` | criterion results, labels, weights, gates | `PriorityResult`s (score, rank, tier, explanation) | `prioritizer` |
| 6 | Reporting | `source_discovery.reporting` | catalog + evidence views | files | `reporter` |

Each layer:

* imports only `source_discovery.core` (models, plugin API, utilities) and its own
  modules — never another layer's internals;
* can be executed on its own from the CLI (`discover`, `verify`, `classify`,
  `prioritize`, `report`) because all hand-over happens through the workspace
  (SQLite catalog + evidence store);
* is deterministic where it does not touch the network: criteria evaluation
  (`rescore`), classification, prioritisation and reporting can be re-run offline on
  stored evidence with different parameters, rules or weights.

The `pipeline` module is the only place that wires layers together.

## 2. Data model (`core.models`)

```mermaid
classDiagram
    class Source { id; uri; kind; host; title; metadata; status; last_verified }
    class Candidate { uri; kind; title; metadata; provenance; priority_hint }
    class Evidence { id; source_id; kind; probe; probe_version; run_id; subject; retrieved_at; data; artifacts; confidence; method; derived_from; digest }
    class ArtifactRef { sha256; size; media_type; url }
    class CriterionResult { criterion; plugin; status; score; confidence; message; details; evidence }
    class Label { name; value; confidence; reason; classifier }
    class PriorityResult { source_id; score; rank; tier; excluded; reasons; contributions; adjustments }
    Candidate --> Source : merged by canonical URI
    Source "1" --> "*" Evidence
    Evidence "*" --> "*" ArtifactRef
    Source "1" --> "*" CriterionResult
    CriterionResult --> Evidence : cites
    Source "1" --> "*" Label
    Source "1" --> "1" PriorityResult
```

* **Status** of a criterion is one of `pass`, `fail`, `warn`, `unknown`, `error`,
  `skipped`. A score in `[0, 1]` and a confidence in `[0, 1]` accompany it.
* **Evidence kinds** are identifiers (`robots`, `license`, `language` …) so the rule
  language can address them as `evidence.license.primary.id`.
* A probe provides **one evidence kind** and returns **one evidence record per source
  per run**; internal sub-findings (e.g. several licence detections on several pages)
  live inside it, each pointing to the artefact it was read from and an excerpt.
  `derived_from` lists the evidence a record was computed from.

## 3. Plugin system (`core.plugin`)

Every plugin is a class with `kind`, `name`, `version`, `description` and a
pydantic `Params` model. The registry loads:

1. Python **entry points** in the groups `source_discovery.discoverers`,
   `…probes`, `…criteria`, `…classifiers`, `…prioritizers`, `…reporters`
   and `…evidence_stores` (the built-ins are registered exactly this way);
2. modules listed under `plugins.modules` in a profile (their
   `register_plugins(registry)` function is called); and
3. direct `module:Class` references in a profile's `plugin:` field.

`source-discovery plugins list` and `plugins describe <name>` render the parameter
JSON Schema of any plugin, so third-party plugins are self-documenting.

| Kind | Contract |
|---|---|
| Discoverer | `discover(ctx) -> AsyncIterator[Candidate]` (async generator) |
| Probe | `provides: str`, `async collect(ctx) -> EvidenceDraft \| None`; `ctx.fetch()` is polite, cached and archives the body; `ctx.samples()` shares sampled pages between probes; `ctx.require(kind)` returns another kind's evidence, running its probe on first use |
| Criterion | `requires` / `required_evidence() -> set[str]`, `depends_on() -> set[str]` (other criteria), `evaluate(ctx) -> CriterionResult` (pure, no I/O) |
| Classifier | `classify(ctx) -> list[Label]` (pure) |
| Prioritizer | `score(item) -> PriorityResult`, `rank(results)` (pure) |
| Reporter | `write(report, output_dir) -> list[Path]` |
| Evidence store | `put_artifact`, `get_artifact`, `add`, `get`, `latest`, `history`, `iter_evidence`, `seal_run`, `verify`, `run_root` and `prune_artifacts` (optional) |

The verification engine computes the set of evidence kinds required by the
**enabled** criteria and requests only those; disabling a criterion therefore also
removes its network cost. Probes are instantiated on demand: with the parameters
given under `verification.probes`, or with their defaults when a required kind has
no entry there (third-party probes included).

## 4. Verification flow

```mermaid
sequenceDiagram
    participant VE as VerificationEngine
    participant PC as ProbeContext
    participant F as Fetcher
    participant ES as EvidenceStore
    participant CR as Criteria
    VE->>VE: drop criteria whose applies_when rules the source out
    VE->>VE: required kinds = ∪ criterion.required_evidence()
    VE->>PC: require(kind) for each kind, concurrently
    PC->>PC: create probe on demand; it may require() other kinds
    PC->>F: fetch(url) — robots.txt check, rate limit, size cap
    F-->>PC: FetchResult
    PC->>ES: put_artifact(body) → ArtifactRef(sha256)
    PC->>ES: add(evidence) — digest over canonical JSON
    PC-->>VE: evidence by kind
    VE->>CR: evaluate(context) in dependency order
    CR-->>VE: CriterionResult(status, score, confidence, evidence ids)
```

Rule criteria (`plugin: rule`) reference other criteria (`criteria.license.status`)
and are evaluated after them; dependencies are derived from the expression, and
cycles are rejected when the profile is loaded.

**Documents.** Archives and documents are opened by `extract`: zip and Parquet by range
requests, compressed streams by their start, and documents (PDF, Office, EPUB) in a
separate worker process limited in memory and CPU time, started in its own process
group. The scanned pages of a PDF without a text layer are drawn by Poppler's `pdftoppm`
and read by Tesseract, two programs the worker starts with the document on a pipe: they
inherit its limits, and a timeout or a cancelled verification kills the whole group.
`ProbeContext.extractor()` resolves once what OCR can do (programs, installed models of
the wanted languages) and gives probes one way to extract documents.

**Re-scoring.** `rescore` runs the second half only: it loads each source's latest
stored evidence and evaluates the criteria again, without probes or network access.
Changed parameters, rules and weights take effect immediately, and the new results
cite the original evidence ids.

## 5. Evidence storage and integrity

* **Artefacts**: response bodies stored gzip-compressed under
  `blobs/sha256/ab/cd/<sha256>.gz`; the hash is computed over the uncompressed bytes.
  Those whose content was not stored again for `evidence.keep_artifacts_for` and that no
  current evidence or discovery cites are deleted after a run; their rows stay, marked.
* **Evidence records**: canonical JSON (sorted keys, UTF-8) hashed with SHA-256.
* **Run manifest**: SHA-256 over the sorted digests of all evidence a run
  produced. It is printed in reports; publishing it (e.g. in a git commit) makes
  later tampering detectable.
* **Verification** (`source-discovery evidence verify`): recomputes evidence
  digests, re-hashes every referenced artefact (including those cited by excerpts)
  and recomputes run manifests.
* **Export**: JSON Lines, BagIt bags (RFC 8493) and WARC 1.1 files.

## 6. Classification and prioritisation

Classifiers attach labels (`license_family=permissive`, `site_type=repository`,
`decision=review` …). The `rules` classifier evaluates expressions from the profile.

The `weighted` prioritiser computes

```
score = 100 × Σ wᵢ · f(sᵢ, cᵢ) / Σ wᵢ        (criteria with weight wᵢ > 0)
```

where `f` applies the configured confidence policy (`shrink` towards a neutral score,
`weight` by confidence, or `ignore`) and the unknown policy (`neutral` score, `zero`,
or `ignore`, i.e. excluded from the denominator). Criteria listed as **gates**
exclude a source when they fail (or, optionally, exclude or penalise it when they
are unknown). Adjustments (`when` expression → multiply/add/exclude) and tiers
(`A ≥ 80` …) are configurable. Every score carries its per-criterion contribution
table for explainability. Weights live in the prioritisation section — not in the
criteria — so verification stays independent of how results are valued.

## 7. Rule language (`rules.expr`)

A safe subset of Python expressions evaluated by walking the AST with a whitelist
(no attribute access to Python internals, no imports, no lambdas, bounded
comprehensions and expression length). Missing data evaluates to `MISSING`;
comparisons with `MISSING` produce `UNKNOWN`, and `and`/`or`/`not` follow Kleene
logic. Structured YAML conditions (`all`/`any`/`not`/`field`+`op`) compile to the
same evaluator. See [rules.md](rules.md).

The names a rule can use depend on the layer it runs in, and are checked when the
profile is loaded:

| Used in | Names |
|---|---|
| `rule` criteria, `applies_when`, `usage_rights` exceptions | `source`, `evidence`, `criteria`, `vars`, `now`, `today` |
| `rules` classifier | the same, plus `labels` |
| prioritiser adjustments | `source`, `criteria`, `labels`, `vars`, `now`, `today` |

A rule therefore cannot read results that do not exist yet in its layer (labels
during verification), and prioritisation depends on judgements, not on raw
observations.

## 8. Configuration profiles

Profiles are YAML (or JSON) files validated by pydantic models; a JSON Schema is
available with `source-discovery config schema`. Profiles can `extends` other
profiles; mappings merge deeply and lists of plugin specs merge **by `id`**, so a
child profile can override a single criterion, disable it with `enabled: false` or
delete it with `remove: true`. `${ENV}`/`${ENV:-default}` and `${PROFILE_DIR}` are
interpolated, and any value can be overridden with `--set dotted.path=value`.
See [configuration.md](configuration.md).

## 9. Networking

The `Fetcher` (httpx, async) enforces: global and per-host concurrency, a minimum
per-host delay (raised to robots.txt `Crawl-delay` up to a cap), retries with
back-off for 429/503/timeouts (honouring `Retry-After`), streamed downloads with a
byte cap, a redirect limit, robots.txt compliance for its own user agent, refusal
of private/loopback/link-local destinations, and an in-run response cache.

Pages whose text is written by scripts are rendered by an optional headless browser
(`render`: Playwright and Chromium, one browser per run, a fresh context per page).
The browser does not get a network of its own: each of its requests passes a
`RequestPolicy` (resource types, a request budget, robots.txt through the fetcher)
and each of its connections a local `GuardProxy` that applies the fetcher's
private-network rules and connects to the address it checked. `ProbeContext.document()`
and the samples return the rendered page, so probes need not know whether a page was
rendered.

## 10. Autonomy

`source-discovery run --iterations N` repeats discover → verify → classify →
prioritise. The `outlinks` discoverer reads a narrow *feedback* view (top-ranked
sources and their archived HTML) to propose new candidates (snowball discovery).
Sources are verified again once their evidence is older than
`verification.reverify_after` (30 days by default). A systemd timer (see
[deployment.md](deployment.md)) runs the pipeline unattended.

## 11. Workspace layout

```
<workspace>/
  catalog.sqlite          sources, discoveries, runs, criterion results, labels, priorities
  evidence/evidence.sqlite evidence records, artefact index, run manifests
  evidence/blobs/sha256/…  content-addressed artefacts (gzip)
  reports/<run-id>/        reporter output (older runs: JSON reports gzip-compressed)
  reports/latest/          copy of the newest report (hard links)
```
