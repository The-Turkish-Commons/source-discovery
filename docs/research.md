# Prior-art research

This document records the survey of existing open-source software, standards and
free data services that was carried out **before** Source Discovery was designed.
It explains what already exists, what is missing, and which design decisions follow
from that. It was last revised in December 2026.

> Nothing in this document is legal advice. Signals such as licences, robots.txt
> rules or AI-usage preferences are *evidence* that Source Discovery collects and
> evaluates; the final legal assessment of any source remains a human decision.

## 1. Problem statement and constraints

Source Discovery has to:

1. **discover** candidate sources on the internet from user-defined criteria,
2. **collect verifiable evidence** about them (licences, crawling rules, AI-usage
   preferences, language, quality, volume, access methods, privacy risks …),
3. **evaluate, classify and prioritise** them with user-defined, swappable rules
   and weights, and
4. **report** the result in a reproducible, auditable way.

Hard constraints: no paid APIs or services; runs on an existing Oracle Cloud
*Always Free* VM (x86-64 `VM.Standard.E2.1.Micro` with 1/8 OCPU and 1 GB RAM, or an
Arm64 Ampere A1 instance); Python; Apache-2.0; no use case or criterion hard-coded
in the core.

## 2. Survey

### 2.1 Crawling and fetching

| Project | Licence | Relevance | Decision |
|---|---|---|---|
| [Scrapy](https://scrapy.org) + [Protego](https://pypi.org/project/protego/) | BSD-3-Clause | Mature crawler framework; Protego is an RFC 9309 robots.txt matcher. | Not used as a dependency. Scrapy's Twisted runtime is heavy for a 1 GB VM and our workload is *auditing* (a dozen requests per site), not bulk crawling. Protego only answers `can_fetch`; we must also read non-standard lines (`Content-Usage`, `Content-Signal`, `License`) and named AI agent groups, so we implemented an RFC 9309 parser that keeps the whole file structure. |
| Heritrix, StormCrawler, Apache Nutch, Browsertrix | Apache-2.0 / AGPL-3.0 | Archival / large-scale crawlers. | Out of scope (JVM / headless browsers, high memory). Our evidence export uses their archival format (WARC) so results interoperate. |
| `urllib.robotparser` (stdlib) | PSF | Minimal robots parser. | Not used: no longest-match precedence, no `$`/`*` wildcards, first-match semantics differ from RFC 9309. |
| [httpx](https://www.python-httpx.org) | BSD-3-Clause | Async HTTP client, pure Python, `MockTransport` for tests. | **Used** for all network access. |

### 2.2 Text extraction, language identification and quality

| Project | Licence | Relevance | Decision |
|---|---|---|---|
| [trafilatura](https://github.com/adbar/trafilatura) | Apache-2.0 (GPLv3+ before 1.8/1.9) | High-quality main-text extraction. | **Optional** extra (`[extract]`); a dependency-free extractor based on `html.parser` is built in. |
| [py3langid](https://pypi.org/project/py3langid/) | BSD-3-Clause | Fast langid.py port, 97 languages, pure Python + NumPy. | **Optional** extra (`[lang]`), used automatically when installed. |
| [Lingua](https://pypi.org/project/lingua-language-detector/) | Apache-2.0 | Very accurate, Rust wheels (also aarch64). Recent releases need Python ≥ 3.12. | Can be added as a plugin; not bundled. |
| fastText `lid.176` | MIT code / CC-BY-SA-3.0 model | Fast, 176 languages. | Not bundled (share-alike model, wheel availability on aarch64 varies). |
| Gopher rules (Rae et al. 2021), C4, [FineWeb](https://arxiv.org/html/2406.17557v2) heuristics, [datatrove](https://github.com/huggingface/datatrove), Dolma, NeMo Curator, Data-Juicer | various (mostly Apache-2.0) | Document-level quality heuristics for LLM pre-training corpora. | **Ideas re-implemented** as a small, language-parameterised metric set (word statistics, symbol ratio, stop-word ratio, duplicate lines …). These toolkits filter *documents in a corpus*; they do not discover or vet *sources*. |

### 2.3 Licence detection and licence data

| Project / standard | Relevance | Decision |
|---|---|---|
| [SPDX License List](https://spdx.org/licenses/) | Canonical licence identifiers (`CC-BY-4.0`, `CC-PDM-1.0`, `ODbL-1.0` …). | **Used** as the identifier space of the licence knowledge base (verified against the 2026-11-25 list). |
| ScanCode Toolkit (Apache-2.0) | Accurate licence detection for *source code files*. | Not used: heavy, file/code-oriented. Can be wired in as a probe plugin. |
| CC REL / `rel="license"`, schema.org `license`, Dublin Core `dcterms:license`, HTTP `Link: <…>; rel="license"` | Machine-readable licence statements on web pages. | **Implemented** as high-confidence detection strategies, plus localisable text patterns as low-confidence fallbacks. |
| [Open Definition 2.1](https://opendefinition.org/od/2.1/en/) | Criterion of "open". Used by the [Common Pile v0.1](https://arxiv.org/abs/2506.05209). | Exposed as a licence attribute (`open_definition`) that profiles may require. |
| Common Pile "license due diligence" | Warns about *licence laundering* (redistribution under a wrong licence) and the unreliability of automated detection. | Every licence finding is stored with its method, confidence, excerpt and the raw artefact, and conflicting findings are surfaced instead of silently resolved. Licences claimed by third-party catalogues are kept apart from on-site evidence. |

### 2.4 Crawling permissions and AI-usage preference signals

| Signal | Status | Where it lives | Implementation |
|---|---|---|---|
| robots.txt ([RFC 9309](https://www.rfc-editor.org/rfc/rfc9309)) | IETF standard | `/robots.txt` | Own parser: groups, product-token matching, longest-match precedence, `*`/`$`, status-code semantics (4xx = allow all, 5xx = disallow all). |
| AI crawler user agents | Community lists, e.g. [ai.robots.txt](https://github.com/ai-robots-txt/ai.robots.txt) (MIT) | robots.txt groups | Curated, *configurable* agent catalogue with categories (training, search, assistant …). Explicit groups are distinguished from wildcard inheritance. |
| `__usage_ai-training` policy token | Individual Internet-Draft [draft-kelley-aipref-training-preference-signal](https://datatracker.ietf.org/doc/draft-kelley-aipref-training-preference-signal/) (Oct/Nov 2026); support announced by several crawler operators | robots.txt group keyed to the token; the `*` group does **not** apply | Evaluated as a policy token without wildcard fallback; configurable token list. |
| IETF AI Preferences: `Content-Usage` | [draft-ietf-aipref-vocab](https://ietf-wg-aipref.github.io/drafts/draft-ietf-aipref-vocab.html) (labels `train-ai`, `ai-use`, `search`; values `y`/`n`; Structured-Fields dictionary; most restrictive wins) and [draft-ietf-aipref-attach](https://ietf-wg-aipref.github.io/drafts/draft-ietf-aipref-attach.html) (robots.txt rule with optional path, HTTP header) — work in progress | robots.txt rule inside groups, `Content-Usage` HTTP header | RFC 9651 dictionary parser; path-scoped longest-match selection; unknown labels/parameters ignored; vocabulary labels configurable so later revisions need no code change. |
| [Cloudflare Content Signals](https://blog.cloudflare.com/content-signals-policy/) | Vendor policy (Sept 2025), widely deployed through managed robots.txt | `Content-Signal: search=yes, ai-train=no, ai-input=…` in robots.txt groups | Parsed as a robots.txt extension; unset keys stay *unknown*. |
| [TDMRep](https://www.w3.org/community/reports/tdmrep/CG-FINAL-tdmrep-20240510/) | W3C Community Group final report (2024) — EU DSM Art. 4 machine-readable reservation | `/.well-known/tdmrep.json`, `tdm-reservation`/`tdm-policy` HTTP headers and HTML `<meta>` | All three locations checked; JSON rules matched by most specific location; invalid values treated as unset. |
| [RSL 1.0](https://rslstandard.org/rsl) | Industry specification (Dec 2025) | `License:` line in robots.txt, `rel="license"` with RSL media type, XML licence file | Detected and recorded (licence URL, `permits`/`prohibits` usage tokens when the XML is reachable). |
| `noai`, `noimageai` | Informal ([DeviantArt 2022](https://www.deviantart.com/team/journal/A-New-Standard-for-Opting-Out-of-AI-Datasets-934500371)) | `<meta name="robots">`, `X-Robots-Tag` | Detected; weight is configurable. |
| Spawning `ai.txt` | Informal, robots.txt-like syntax over file patterns | `/ai.txt` | Detected and summarised (text/image patterns, blanket disallow). |
| Terms of service | Free text | Legal pages linked from the site | Heuristic phrase matching with configurable, multilingual phrase lists; always flagged for human review. The [Consent in Crisis](https://arxiv.org/abs/2407.14933) audit found robots.txt and ToS frequently contradict each other, so both are collected. |

Adoption of the newer signals is still low (IPTC's [metawatch](https://metawatch.iptc.org/ai-policy/) tracker, scans of the Tranco top sites), which is why every signal is a separately switchable, separately weighted input rather than a fixed rule.

Existing audit tools (hosted actors, browser extensions, the Rust CLI *policycheck*) check robots.txt and a few of these signals for single URLs. None of them discovers sources, keeps verifiable evidence, or lets users plug in their own criteria and weights.

### 2.5 Free discovery back-ends

All of the following are free to use without payment (some ask for a contact
address or polite rate limits):

| Service | API | Typical use |
|---|---|---|
| [Common Crawl](https://commoncrawl.org) URL index | pywb CDX server (`index.commoncrawl.org`); needs a URL pattern such as `*.gov.tr`; filter on `languages` (ISO 639-3, CLD2); read a page at a time (`showNumPages`, then `page=N`): late in 2026 any answer took some 25 s and the gateway gave up after 30 s | Find hosts in a TLD that serve a language |
| Wikidata | SPARQL (`query.wikidata.org`) | Websites by language, country, licence (`P856`, `P407`, `P275`) |
| CKAN portals | Action API v3 (`/api/3/action/package_search`) | Open-data portals (e.g. municipal portals) |
| Zenodo | REST (`/api/records`) | Openly licensed datasets |
| Hugging Face Hub | REST (`/api/datasets?filter=language:xx`) | Datasets with licence/language tags |
| Hugging Face Dataset Viewer | REST (`datasets-server.huggingface.co`: `/search` full text, `/filter` SQL conditions, over the rows of a dataset; only the first ~5 GB of a large split, `partial`) | Websites whose pages, kept in a web corpus with their addresses (FineWeb, HPLT), contain a phrase such as a licence statement |
| DOAJ | REST search API | Open-access journals with explicit licence flags |
| Internet Archive | `advancedsearch.php` (`licenseurl`, `language` fields) | Items with Creative Commons licences |
| OAI-PMH | `?verb=Identify/ListRecords` | Institutional repositories and journal platforms |
| SearXNG | Self-hosted metasearch (AGPL-3.0, used over HTTP only) | Keyword search without paid search APIs |

Paid or key-gated search APIs were deliberately excluded. Every back-end is a
plugin, and a generic, configurable JSON-API discoverer covers services that have
no dedicated plugin.

### 2.6 Provenance and archival formats

| Standard | Use in Source Discovery |
|---|---|
| WARC 1.1 (ISO 28500) | Evidence export: `resource` records for captured artefacts and `metadata` records for structured evidence. |
| BagIt ([RFC 8493](https://www.rfc-editor.org/rfc/rfc8493)) | Evidence bundles with SHA-256 manifests, verifiable with any BagIt tool. |
| Content addressing (SHA-256) | Every captured response body is stored under its digest; every evidence record carries a digest of its canonical JSON; each run stores a manifest root over all evidence it produced. |

### 2.7 Related catalogues and corpora

The BigScience ROOTS catalogue, the Openverse catalogue (provider APIs plus
Common Crawl), the Data Provenance Initiative, Common Pile, Common Corpus, OSCAR,
CulturaX, HPLT and FineWeb-2 are either *curated corpora* or *one-off curation
projects*. They show what has to be checked (licence, consent signals, language,
quality, personal data) but none of them ships a reusable, configurable engine for
discovering and vetting new sources.

## 3. Gap analysis

No surveyed project combines:

* multi-back-end **discovery** with autonomous snowballing,
* **evidence-preserving verification** of licences, crawl permissions and *all*
  current AI-usage preference mechanisms,
* user-defined **rules, weights and profiles** without code changes,
* a **plugin architecture** in which built-in criteria have no special status, and
* **reproducible reports** with integrity checks,

in a package small enough for a 1 GB free-tier VM. Source Discovery fills that gap
and reuses the ideas (and optionally the libraries) listed above.

## 4. Design decisions derived from the research

1. **Evidence first.** Probes only *observe*; criteria only *judge*. Raw artefacts
   are stored content-addressed, so every judgement can be re-checked and
   re-computed offline (with different rules or weights) without re-fetching.
2. **Signals are data, not code.** AI agent lists, aipref labels, licence
   definitions, phrase lists and stop-words live in YAML knowledge bases that
   profiles extend or replace.
3. **Unknown is a first-class outcome.** Missing or unparsable evidence yields
   `unknown`, never an implicit pass or fail. The rule language uses three-valued
   (Kleene) logic for the same reason.
4. **Polite and safe by default.** The engine obeys robots.txt for its own
   requests, rate-limits per host, caps response sizes, refuses private network
   addresses (cloud metadata endpoints) and parses XML with `defusedxml`.
5. **Small footprint.** Core dependencies: httpx, pydantic, PyYAML, click,
   Jinja2, defusedxml — all permissively licensed and available as pure-Python or
   manylinux aarch64/x86-64 wheels. Storage is SQLite plus a file-system blob store.
6. **Everything is a plugin.** Discoverers, probes, criteria, classifiers,
   prioritisers and reporters are discovered through Python entry points; the
   built-ins register themselves the same way third-party plugins do.

## 5. Infrastructure notes

Oracle documents two Always Free AMD micro instances (1/8 OCPU, 1 GB RAM) per
tenancy. Several reports from 2026 state that the Ampere A1 allowance was reduced
from 4 OCPU / 24 GB to 2 OCPU / 12 GB; check the *Limits* page of your tenancy.
Source Discovery therefore targets the smallest shape: default concurrency is low,
responses are streamed with byte caps, and all state lives on local disk.

## 6. Dependency audit (December 2026)

| Package | Licence | aarch64 / x86-64 | Role |
|---|---|---|---|
| httpx 0.2x | BSD-3-Clause | pure Python | HTTP |
| pydantic 2.x (pydantic-core) | MIT | manylinux wheels for both | configuration validation and JSON Schema |
| PyYAML 6 | MIT | wheels for both | profiles |
| click 8 | BSD-3-Clause | pure Python | CLI |
| Jinja2 3 (MarkupSafe) | BSD-3-Clause | pure / wheels for both | auto-escaped HTML and Markdown reports |
| defusedxml | PSF-2.0 | pure Python | safe XML (sitemaps, OAI-PMH, RSL) |
| *optional* py3langid (+NumPy) | BSD-3-Clause | pure / wheels for both | language identification |
| *optional* trafilatura | Apache-2.0 | pure Python (+lxml wheels) | main-text extraction |
| *dev* pytest, ruff, mypy, warcio | MIT / Apache-2.0 | — | tests (warcio validates our WARC export) |

All are compatible with distributing Source Discovery under Apache-2.0.
