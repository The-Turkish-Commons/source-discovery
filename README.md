# Source Discovery

[![CI](https://github.com/The-Turkish-Commons/source-discovery/actions/workflows/ci.yml/badge.svg)](https://github.com/The-Turkish-Commons/source-discovery/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.10–3.14](https://img.shields.io/badge/python-3.10%E2%80%933.14-blue.svg)

**Source Discovery** is a free, open-source, autonomous and general-purpose engine that
**discovers** sources on the internet, **collects verifiable evidence** about them,
**evaluates** them against criteria you define and **prioritises** them.

It has no built-in use case. Language, licence, robots.txt, AI opt-out, usage rights,
access methods, content quality, data volume, privacy and every other check are plugins
that a **profile** switches on, tunes, weights or replaces. You can add your own rules
without writing code, or your own plugins with a few lines of Python.

*[Türkçe README](README.tr.md)*

* **Evidence first.** Every judgement cites stored, SHA-256-addressed observations
  (HTTP responses, robots.txt files, licence statements with excerpts). Runs are sealed
  with a manifest root; `evidence verify` detects any later change. Evidence exports to
  JSONL, BagIt and WARC.
* **Configurable everything.** Profiles are YAML files that inherit from each other.
  Criteria, probes, discoverers, classifiers, weights, gates, tiers and reports are all
  configurable, can be enabled or disabled per profile and overridden from the command
  line.
* **Custom rules.** A safe expression language with three-valued logic (`true`, `false`,
  `unknown`) for rule criteria, applicability conditions, classification labels and score
  adjustments.
* **Independent layers.** Discovery, verification, evidence storage, classification,
  prioritisation and reporting only exchange data through the workspace; each can be run
  and replaced on its own. Changing rules or weights and re-scoring stored evidence needs
  no network access (`rescore`).
* **Polite and safe by default.** robots.txt (RFC 9309) is honoured, requests are rate
  limited per host and honour `Crawl-delay` and `Retry-After`, private networks are
  blocked, response sizes are capped and XML is parsed with entity expansion disabled.
* **Reads what a reader would.** Pages that scripts fill in are rendered in an optional
  headless browser, under the same robots.txt and network rules. PDF, Word, OpenDocument
  and EPUB files and archives (zip, gzip, tar, Parquet) are opened and sampled; scanned
  PDFs are read with Tesseract OCR. On a multilingual site the version in a wanted
  language (`hreflang`, `/tr/…`) is the one sampled. A check that a page down for now cut
  short does not undo an earlier verdict.
* **Zero cost.** Only free, key-less public APIs (Common Crawl, Wikidata, Zenodo, Hugging
  Face, DOAJ, Internet Archive, CKAN, OAI-PMH, your own SearXNG). Runs on a single small
  ARM64 or x86-64 VM such as an Oracle Cloud *Always Free* instance; SQLite and plain files,
  no database server.

## How it works

```mermaid
flowchart LR
    P[Profile YAML] -.-> D & V & C & R & O
    D[1 Discovery<br/>discoverers] -->|candidates| CAT[(catalog.sqlite)]
    CAT --> V[2 Verification<br/>probes → criteria]
    V -->|evidence + artefacts| E[(3 Evidence store)]
    V -->|criterion results| CAT
    CAT --> C[4 Classification<br/>labels]
    CAT --> R[5 Prioritisation<br/>weights, gates, tiers]
    CAT --> O[6 Reporting]
    O --> F[JSON · JSONL · CSV · Markdown · HTML]
    R -. outlinks feedback .-> D
```

1. **Discoverers** find candidate sources (seed lists, Common Crawl index, Wikidata, CKAN,
   Zenodo, Hugging Face, DOAJ, Internet Archive, OAI-PMH, SearXNG, any JSON API, links of
   good sources).
2. **Probes** observe a source and store *evidence* (the page, robots.txt, metadata,
   licence statements, language shares, text quality metrics, volume estimates, access
   methods, personal-data density, terms of use, TDMRep, RSL, ai.txt, Wayback history).
   **Criteria** judge the evidence: `pass`, `warn`, `fail`, `unknown`, `skipped` or
   `error`, with a score, a confidence and the ids of the evidence they cite. Only the
   probes the enabled criteria need are run.
3. The **evidence store** keeps evidence records and raw artefacts, content-addressed and
   digest-protected.
4. **Classifiers** attach labels (licence family, domain category, platform, your own
   rule-based labels).
5. The **prioritiser** turns results into a 0–100 score, a rank and a tier, with gates
   (hard requirements), adjustments and an explanation of every score.
6. **Reporters** write the results.

See [docs/architecture.md](docs/architecture.md) for the design and
[docs/research.md](docs/research.md) for the survey of existing tools and standards it is
based on.

## Quick start

Requires Python 3.10 or newer. The project is not on PyPI yet; install it from the
repository:

```bash
pipx install "git+https://github.com/The-Turkish-Commons/source-discovery"
# or: uv tool install "git+https://github.com/The-Turkish-Commons/source-discovery"
# optional extras: better language identification and text extraction
pipx install "source-discovery[all] @ git+https://github.com/The-Turkish-Commons/source-discovery"
```

These install the latest code. To install a [release](https://github.com/The-Turkish-Commons/source-discovery/releases) instead, add its tag
to the address: `…/source-discovery@v0.2.0`.

The command is `source-discovery` (short alias: `sdisc`). Pages written by JavaScript
need a browser (the `render` extra and Chromium) and scanned PDFs need Tesseract: both are
optional, see [JavaScript pages](docs/deployment.md#javascript-pages) and
[scanned documents](docs/deployment.md#scanned-documents-ocr).

Evaluate a few sites right away with a built-in profile:

```console
$ export SD_CONTACT="https://example.org/contact"   # added to the User-Agent; recommended
$ sdisc --profile ai-training evaluate https://example.org/

https://example.org/  score 81.9  A
  · license: pass
  · language: pass
  · ai_optout: pass
criterion     status  score  finding
------------  ------  -----  -------------------------------------------------------------
access        pass    0.72   methods: html, sitemap (probably also api, feed)
ai_optout     pass    0.80   no opt-out signal found (10 signals checked)
availability  pass    1.00   HTTP 200 in 210 ms
freshness     pass    0.92   updated 46 days ago (sitemap lastmod)
language      pass    1.00   100% of sampled text in en
license       pass    1.00   CC-BY-4.0 (permissive) via rel_license
privacy       pass    1.00   low personal data density (0.00/10k chars)
quality       pass    0.92   quality score 0.92; failed: max_duplicate_lines
robots        pass    1.00   allowed for SourceDiscoveryBot (Allow: /)
usage_rights  pass    1.00   ai_training: permitted by CC-BY-4.0 (conditions: attribution)
volume        pass    0.08   estimated 925,250 text_bytes
```

The built-in profiles want English text. For another language set `vars.languages`
(`--set vars.languages=[tr]`): pages are then read in it where a site offers a choice,
and the `language` criterion wants it.

Start a project of your own:

```bash
sdisc init my-project --extends ai-training --name my-corpus
cd my-project
$EDITOR profile.yaml seeds.txt          # languages, seeds, discoverers, weights …
sdisc --profile profile.yaml config validate
sdisc --profile profile.yaml run        # discover → verify → classify → prioritize → report
open sd-workspace/reports/latest/report.html
```

Change a rule or a weight and re-score without fetching anything again:

```bash
sdisc --profile profile.yaml --set prioritization.prioritizer.params.weights.volume=4 rescore
```

## Profiles

A profile selects and configures plugins. Built-in profiles:

| Profile | Purpose |
|---|---|
| `default` | Neutral evaluation: collects all evidence, scores, gates only on availability. AI opt-outs and licences are reported but not enforced. |
| `open-data` | Openly licensed datasets: Open Definition conformant licence, redistribution and commercial re-use, machine-friendly access. Zenodo, CKAN and Hugging Face discoverers. |
| `ai-training` | Openly licensed text for AI training that respects every machine-readable opt-out signal; gates on robots.txt, AI opt-out, licence and usage rights. |

[`examples/profiles/turkish-commons`](examples/profiles/turkish-commons) is a complete
example profile for **The Turkish Commons**: Turkish-language sources, Turkish public
bodies from Wikidata, `.tr` domains from the Common Crawl index, DOAJ journals,
Hugging Face and Zenodo datasets, the Istanbul open-data portal, Turkish licence
statements, Turkish personal-data detectors (T.C. kimlik numarası, phone numbers, IBAN) and
a legal-review flag for official works (FSEK article 31).

A profile of your own usually starts like this:

```yaml
extends: ai-training            # inherit, then override only what differs
profile: {name: my-corpus}
vars: {languages: [tr]}

discovery:
  discoverers:
    - id: seeds
      params: {files: [seeds.txt]}
    - id: cc
      plugin: commoncrawl
      params: {patterns: ["*.edu.tr"], language: tr}

verification:
  criteria:
    - id: language
      params: {languages: [tr], min_share: 0.6}
    - id: no_forums                     # a rule criterion: no code needed
      plugin: rule
      params:
        fail_when: >-
          matches(source.path, '/(forum|topic|konu)/')
          or contains(default(evidence.html_meta.jsonld_types, []), 'DiscussionForumPosting')
        messages: {fail: "user-generated forum content"}

prioritization:
  prioritizer:
    params:
      weights: {language: 4, volume: 2}
      gates: [availability, robots, ai_optout, license, language]
```

Lists of plugin instances merge by `id`; `enabled: false` switches one off and
`remove: true` deletes it. Any value can be overridden on the command line with
`--set dotted.path=value`. See [docs/configuration.md](docs/configuration.md).

## What is checked

| Criterion | Looks at | Typical outcome |
|---|---|---|
| `availability` | HTTP status, redirects, response time | fail on errors or blocked fetches |
| `robots` | robots.txt for the configured product token (RFC 9309) | fail when crawling is disallowed |
| `ai_optout` | AI crawler blocks in robots.txt, `__usage_ai-training` policy token, IETF aipref `Content-Usage` (header and robots.txt), Cloudflare `Content-Signal`, TDMRep (`tdmrep.json`, headers, meta), RSL licences, `noai`/`noimageai`, Spawning ai.txt, optionally terms of use | fail or warn on an explicit refusal |
| `license` | `rel=license`, JSON-LD, Dublin Core, licence pages, footers, Creative Commons deeds in many languages, declared catalogue metadata | pass for allowed families, fail for denied ones, warn on conflicts |
| `usage_rights` | licence attributes × terms of use × AI opt-out, per purpose (AI training, redistribution, commercial, derivatives, research), with configurable exceptions | pass / warn / fail per purpose |
| `language` | language shares in sampled pages (built-in detector or py3langid), declared languages | pass above `min_share` |
| `quality` | Gopher/C4/FineWeb-style heuristics on sampled text | score = share of checks passed |
| `volume` | sitemaps, declared sizes, average text size | log-scaled score up to a target |
| `privacy` | e-mail, phone, card (Luhn), IBAN and custom detectors; privacy policy; user-generated content signals | fail on sensitive identifiers or high density |
| `access` | APIs, OAI-PMH, bulk downloads, git, feeds, sitemaps; login walls, paywalls, CAPTCHAs | score per access method |
| `freshness` | `Last-Modified`, sitemap `lastmod`, page dates, declared update dates | half-life decay |
| `domain` | host allow/deny lists and per-host scores | — |
| `rule` | any expression over source, evidence, results, labels and vars | your logic |

Probes, parameters and defaults of every plugin: [docs/plugin-reference.md](docs/plugin-reference.md).
How the criteria decide: [docs/criteria.md](docs/criteria.md).

## Evidence and reproducibility

Each verification stores evidence records such as:

```json
{"kind": "license", "subject": "https://example.org/", "method": "observation", "confidence": 0.95,
 "data": {"primary": {"id": "CC-BY-4.0", "family": "permissive", "method": "rel_license",
          "excerpt": {"artifact": "3f5a…", "excerpt": "…available under CC BY 4.0…"}}},
 "artifacts": [{"sha256": "3f5a…", "size": 48213, "media_type": "text/html"}],
 "digest": "9c1e…", "run_id": "20261224T101500Z-a1b2c3"}
```

Criterion results cite evidence ids, artefacts are stored once by SHA-256, and each run's
evidence digests are sealed into a manifest root.

```bash
sdisc evidence verify                           # recompute every digest and hash
sdisc evidence export --format bagit -o bag/    # or jsonl, warc / warc.gz
sdisc sources show https://example.org/         # results, labels, score explanation
```

See [docs/evidence.md](docs/evidence.md).

## Extending

* **Rules** — [docs/rules.md](docs/rules.md): `rule` criteria, `applies_when`
  conditions, the `rules` classifier and prioritiser adjustments.
* **Plugins** — [docs/plugins.md](docs/plugins.md): discoverers, probes, criteria,
  classifiers, prioritisers, reporters and evidence stores are Python classes registered
  through entry points or a `register_plugins()` hook; [examples/plugins](examples/plugins)
  contains a complete installable plugin package.
* **Knowledge** — licences, AI agents and stop words are YAML data that profiles extend
  (`data.licenses`, `data.ai_agents`, `data.stopwords`).
  `scripts/update_ai_agents.py` refreshes the AI agent list from ai.robots.txt.

## Running it continuously

[docs/deployment.md](docs/deployment.md) explains how to run Source Discovery for free on
an Oracle Cloud Always Free VM (Ampere A1 ARM64 or AMD x86-64) with a systemd timer or
Docker, how to size it and how to back up the workspace.

## Responsible use

* Findings are **evidence for human review, not legal advice**. Licence and terms
  detection is heuristic; official works, database rights and local law need legal review.
* Respect site owners: keep robots.txt enabled, set a contact (`SD_CONTACT`), keep the
  default rate limits.
* Stored page bodies can contain personal data. Set `verification.store_bodies: false` if
  you do not need artefacts, restrict access to the workspace and apply the retention
  rules of your jurisdiction (e.g. GDPR, KVKK). Page bodies are deleted 90 days after they
  were last stored (`evidence.keep_artifacts_for`), except the latest of each source
  ([personal data](docs/evidence.md#personal-data)). The privacy probe only stores masked
  examples.

## Documentation

| Document | Contents |
|---|---|
| [docs/configuration.md](docs/configuration.md) | Profile format, inheritance, overrides, every section |
| [docs/criteria.md](docs/criteria.md) | Probes and criteria in detail, AI opt-out signals, licence detection |
| [docs/rules.md](docs/rules.md) | Expression language and structured conditions |
| [docs/plugins.md](docs/plugins.md) | Writing and packaging plugins |
| [docs/plugin-reference.md](docs/plugin-reference.md) | Generated reference of all built-in plugins |
| [docs/evidence.md](docs/evidence.md) | Evidence model, integrity, exports |
| [docs/cli.md](docs/cli.md) | Command-line reference |
| [docs/deployment.md](docs/deployment.md) | Oracle Free Tier, systemd, Docker, operations |
| [docs/architecture.md](docs/architecture.md) | Architecture and design decisions |
| [docs/research.md](docs/research.md) | Prior-art research and standards |

## Contributing

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md). Please report security
issues privately as described in [SECURITY.md](SECURITY.md).

## License

Apache License 2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE). The AI agent catalogue
is derived from [ai.robots.txt](https://github.com/ai-robots-txt/ai.robots.txt) (MIT).
