# Configuration

Everything Source Discovery does is decided by a **profile**: a YAML (or JSON) file that
selects plugins, sets their parameters and defines weights, gates, rules and reports.
Nothing about a use case is hard-coded in the engine.

* [Finding and loading profiles](#finding-and-loading-profiles)
* [Inheritance and merging](#inheritance-and-merging)
* [Overrides from the command line](#overrides-from-the-command-line)
* [Environment variables and paths](#environment-variables-and-paths)
* [Sections](#sections) — [`profile`](#profile) · [`vars`](#vars) · [`workspace`](#workspace) ·
  [`http`](#http) · [`data`](#data) · [`plugins`](#plugins) · [`discovery`](#discovery) ·
  [`verification`](#verification) · [`classification`](#classification) ·
  [`prioritization`](#prioritization) · [`reporting`](#reporting) · [`evidence`](#evidence)
* [Plugin instances](#plugin-instances)
* [Validation](#validation)

## Finding and loading profiles

`--profile` (or the `SD_PROFILE` environment variable) accepts:

* a **path** to a file (`./profile.yaml`, `/etc/source-discovery/tr.yaml`);
* a **directory** containing a `profile.yaml`
  (`examples/profiles/turkish-commons`);
* the **name** of a profile found on the search path: each directory in
  `SD_PROFILE_PATH` (`:`-separated), `./profiles` and the built-in profiles
  (`default`, `open-data`, `ai-training`). `name.yaml`, `name.yml`, `name.json` and
  `name/profile.yaml` are tried.

Without `--profile`, the built-in `default` profile is used. `sdisc profiles list` shows
what is available; `sdisc config show` prints the fully merged result.

## Inheritance and merging

```yaml
extends: ai-training          # a name, a path relative to this file, or a list
```

Parents are loaded first (left to right when a list is given), then the child is merged
on top:

| Value type | Merge rule |
|---|---|
| mapping | merged key by key, recursively |
| list of plugin instances (items with `id` or `plugin`) | merged **by id**: an item with a known id is deep-merged into the parent's item; new ids are appended in order |
| any other list | replaced |
| `key+: [...]` | appends to the parent's list instead of replacing it |
| scalar | replaced |

An instance with `remove: true` is deleted after merging; `enabled: false` keeps it but
switches it off. Cycles in `extends` are reported as errors.

```yaml
extends: default
verification:
  criteria:
    - id: language            # merged into default's "language" instance
      enabled: true
      params: {languages: [tr]}
    - id: freshness
      remove: true            # gone
    - id: official            # new instance appended
      plugin: rule
      params: {warn_when: "host_in(source.host, ['resmigazete.gov.tr'])"}
discovery:
  exclude_hosts+: ["*.example.com"]   # appended to the parent's list
```

## Overrides from the command line

`--set dotted.path=value` (repeatable) changes the merged profile before validation.
Values are parsed as YAML, so numbers, booleans, lists and mappings work. List items
are addressed by their id (or index); a missing id creates a new instance.

```bash
sdisc --set http.per_host_delay=3 \
      --set verification.criteria.language.params.languages=[tr,az] \
      --set prioritization.prioritizer.params.gates=[availability,license] \
      --set discovery.discoverers.extra.plugin=seeds \
      --set 'discovery.discoverers.extra.params={urls: [https://example.org/]}' \
      run
```

## Environment variables and paths

* `${NAME}` in any string is replaced by the environment variable `NAME`; a missing
  variable is an error. `${NAME:-default}` provides a default, `$${...}` is a literal
  `${...}`, `${PROFILE_DIR}` is the directory of the profile file.
* Relative paths in a profile (seed files, licence files, plugin paths) are resolved
  against the profile's directory, then against the current directory.

| Variable | Used for |
|---|---|
| `SD_PROFILE` | default for `--profile` |
| `SD_WORKSPACE` | default for `--workspace` |
| `SD_PROFILE_PATH` | extra directories to search for profile names |
| `SD_CONTACT` | contact URL or e-mail the built-in profiles add to the User-Agent |
| `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`, `NO_PROXY` | honoured when `http.trust_env` is true, the lower-case names first (by the browser too); hosts that `NO_PROXY` sends past the proxy are reached directly by the browser too, and checked for private addresses as without a proxy |

## Sections

### `profile`

Metadata: `name`, `description`, `version`, `maintainer`, `tags`. The name appears in
reports and run records.

### `vars`

Free-form values available to rules as `vars.*` (for example `vars.languages`). Use them
to keep a profile's thresholds in one place.

`vars.languages` lists the languages wanted. Where a site offers a choice, its pages are
read in them (`hreflang`, `/tr/…` sections, `Accept-Language`, OCR of scanned pages), and
the `language` criterion wants them unless it lists its own `languages`.

### `workspace`

Default workspace directory, relative to the current directory (the `--workspace` flag
and `SD_WORKSPACE` take precedence; the last fallback is `./sd-workspace`). The workspace
holds `catalog.sqlite`, `evidence/` and `reports/`.

### `http`

| Key | Default | Meaning |
|---|---|---|
| `user_agent` | `SourceDiscoveryBot/<version> (+https://github.com/The-Turkish-Commons/source-discovery)` | User-Agent sent with every request |
| `api_user_agent` | the user agent without `Bot` (`SourceDiscovery/<version> (…)`) | User-Agent of API requests (discovery back-ends, platform APIs): documented programmatic interfaces, not crawling; some APIs (Zenodo, DOAJ) refuse agents containing "Bot" |
| `contact` | none | appended to the User-Agent (`; contact`); please set it |
| `robots_agent` | `SourceDiscoveryBot` | product token matched against robots.txt groups |
| `accept_language` | `auto` | `Accept-Language` header: `auto` builds it from `vars.languages` (`tr` → `tr, *;q=0.5`), so that sites negotiating the language serve the wanted one; `null` or `""` sends none. An `Accept-Language` in `headers` wins |
| `respect_robots` | `true` | obey robots.txt for verification fetches; disable only for your own sites |
| `respect_robots_for_apis` | `false` | also apply robots.txt to documented discovery APIs |
| `respect_crawl_delay`, `max_crawl_delay` | `true`, `30` | honour `Crawl-delay` up to this many seconds |
| `per_host_delay` | `1.0` | minimum seconds between two requests to the same host |
| `host_delays` | `{}` | longer delays for named hosts, e.g. `{zenodo.org: 3.0}` when another program on the machine also uses that host; never shorter than `per_host_delay` |
| `per_host_concurrency`, `max_concurrency` | `1`, `8` | parallel requests per host and in total |
| `timeout`, `connect_timeout` | `20`, `10` | seconds |
| `max_bytes` | `5000000` | response body limit (`5MB`, `512KiB` … accepted); longer bodies are truncated |
| `max_redirects` | `5` | redirects are followed manually; every hop is checked |
| `retries`, `backoff`, `max_retry_after` | `2`, `1.5`, `120` | retries for 429/5xx/network errors with exponential backoff; `Retry-After` is honoured up to the maximum |
| `block_private_networks` | `true` | refuse loopback, private, link-local and reserved addresses (also after DNS resolution and on redirects); a connection goes to an address that was checked, so a second DNS answer cannot point inside (DNS rebinding) |
| `allow_private_hosts` | `[]` | host patterns exempt from the block, e.g. a local SearXNG at `127.0.0.1` |
| `verify_tls` | `true` | TLS certificate verification |
| `trust_env` | `true` | use proxy settings from the environment |
| `cache`, `cache_mb` | `true`, `48` | share responses within a run (the probes of a source ask for the same URLs), in this much memory: the least recently used are dropped first, and a response larger than a quarter of it is not kept |
| `headers`, `headers_by_host` | `{}` | extra request headers, globally or per host pattern |

### `data`

Extends or replaces the knowledge bases used by probes and criteria.

```yaml
data:
  licenses: [licenses.yaml]          # files or inline documents, same format as the built-in file
  ai_agents: [{agents: [{token: ExampleBot, categories: [training]}]}]
  stopwords: {tr: [şey, gibi]}       # merged with the built-in lists; or a list of files
  public_suffixes: [bel.tr, k12.tr]  # extra multi-label public suffixes
  replace: {licenses: false}         # true: ignore the built-in data of that kind
```

* **Licences** (`src/source_discovery/data/licenses.yaml`) — families with an openness
  score, and licences with SPDX-style ids, names, aliases, URL prefixes, text patterns
  and attributes (`attribution`, `share_alike`, `commercial_use`, `derivatives`,
  `redistribution`, `open_definition`, `osi_approved`, `covers_contents`, `review`).
  `covers_contents: false` marks a database licence (ODbL, ODC-By), which covers the
  database and not the works collected in it. An entry with an existing id is merged.
* **AI agents** (`data/ai_agents.yaml`) — robots.txt product tokens with categories
  (`training`, `search`, `assistant`, `agent`, `data_provider`, `undocumented`) and
  policy tokens such as `__usage_ai-training`. Refresh with
  `python scripts/update_ai_agents.py`.
* **Stop words** — used by the built-in language detector and quality metrics.

### `plugins`

```yaml
plugins:
  modules: [my_company.sd_plugins]   # imported; a register_plugins(registry) hook is called
  paths: [./plugins]                 # added to sys.path first (relative to the profile)
  allow_module_refs: true            # allow "package.module:Class" as a plugin reference
```

Installed packages that declare entry points are found automatically; see
[plugins.md](plugins.md).

### `discovery`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | |
| `max_candidates` | `1000` | new sources per run, shared by all discoverers |
| `reserve_share` | `0.5` | share of `max_candidates` kept for the discoverers that have not run yet, split equally among them, so that the first discoverers cannot use up the budget |
| `concurrency` | `2` | discoverers running in parallel |
| `unit` | `keep` | `site` normalises every candidate to its site root, `page` keeps URLs |
| `include_hosts`, `exclude_hosts` | `[]` | host suffix patterns: `gov.tr`, `.gov.tr` and `*.gov.tr` match `gov.tr` and its sub-domains; `=www.example.org` matches one host |
| `include_kinds` | `[]` | only keep candidates of these kinds |
| `exclude_url_patterns` | `[]` | regular expressions |
| `exclude_uri_files` | `[]` | files listing sources to leave out, one URI per line (`#` starts a comment), e.g. the records of earlier releases; a missing file is an error |
| `store_responses` | `true` | archive raw API responses as artefacts (cited in provenance) |
| `discoverers` | seeds | [plugin instances](#plugin-instances) with extra keys `max_candidates`, `unit`, `kind`, `priority_hint` |

Candidates are normalised (scheme and host case, IDNA, default ports, dot segments,
fragments, `utm_*` and other tracking parameters) and de-duplicated; a source found by several discoverers keeps the
provenance and the metadata claims of each. A source that a discoverer finds again in later runs keeps the
provenance of its first and its latest discovery by it.

### `verification`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | |
| `max_sources` | `200` | sources verified per run |
| `order` | `priority` | `priority` (discovery hint), `oldest`, `newest`, `random` |
| `reverify_after` | `30d` | sources verified more recently are skipped unless `--reverify` |
| `retry_errors_after` | `1d` | sources that were temporarily unreachable (timeouts, 5xx, robots.txt unavailable, a page the browser could not show) are verified again after this delay |
| `keep_verdicts_for` | `90d` | criteria that a verification cut short leaves `unknown` keep an earlier verdict not older than this ([criteria.md](criteria.md#verifications-cut-short)); `0`: they do not |
| `concurrency` | `4` | sources verified in parallel (per-host politeness still applies) |
| `source_timeout` | `300` | seconds per source |
| `sample_pages` | `3` | internal pages sampled besides the landing page (language, quality, privacy) |
| `scope` | `auto` | `site`: a source stands for its whole host; `record`: for one page or catalogue record (a dataset, an archived item); `auto`: a URL with a path is a record; a site root, or a single home or language segment (`/tr`, `/en-us`, `/index.php`, `/anasayfa`), is a site |
| `record_sample_pages` | `2` | pages of a record sampled when its content cannot be sampled directly |
| `document_samples` | `1` | documents (PDF, Word, OpenDocument, EPUB, RTF) linked from the sampled pages that are opened and sampled too (`0`: pages only) |
| `extraction` | | opening archives and documents, see below |
| `render` | | rendering JavaScript pages in a headless browser, see below |
| `store_bodies` | `true` | store fetched bodies as artefacts |
| `max_artifact_bytes` | `5MB` | larger bodies are not archived |
| `probes` | all built-ins | probe instances; configure parameters or disable probes here |
| `criteria` | | criterion instances with extra keys `description` and `applies_when` |

Only the probes required by enabled criteria run; a probe that is not listed is created
with default parameters when needed.

**`verification.extraction`** — how the archives and documents of records, and the
documents linked from pages, are opened:

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | `false`: archives and documents are reported by size only |
| `isolate` | `true` | parse documents in a separate process with memory and CPU limits (POSIX) |
| `timeout` | `60` | seconds one document may take to parse |
| `memory_mb` | `1024` | address space of the parsing process |
| `concurrency` | `2` | documents parsed at the same time (all sources of a run) |
| `max_files` | `3` | archives and documents opened per record (the largest first); the others are extrapolated by format from the opened ones |
| `max_download_bytes` | `50MB` | largest document, or document inside a zip archive, downloaded to read it |
| `max_requests_per_file` | `16` | range requests per archive or document |
| `max_member_bytes` | `4MB` | decompressed bytes sampled from one member of an archive |
| `max_stream_bytes` | `8MB` | compressed bytes read from the start of a gzip, bzip2, xz or zstd file |
| `max_output_bytes` | `16MB` | decompressed bytes from one stream or Parquet page: the guard against decompression bombs |
| `max_pages` | `30` | PDF pages read; the text of the others is extrapolated |
| `ocr` | | reading scanned pages, see below |

Zip archives and Parquet files are read by HTTP range requests: their directory or footer
gives the exact size of the text inside, and only the members or pages sampled are
transferred, so a multi-gigabyte corpus is judged after a few megabytes. Servers without
range support are read whole when the file is under `max_download_bytes`. PDF needs the
`pdf` extra (`pypdf`); zstd-compressed files and Parquet pages need the `zstd` extra (or
Python 3.14); both are part of `all`.

**`verification.extraction.ocr`** — a PDF whose pages carry (almost) no text is a scan:
images of pages. When the programs `tesseract` and `pdftoppm` (Poppler) are installed with
a Tesseract model of the wanted languages (see
[deployment](deployment.md#scanned-documents-ocr)), a few of its pages are drawn and read:

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | read scanned pages when the programs are installed; without them such PDFs are reported as needing OCR, with the reason |
| `languages` | `[]` | Tesseract models to read with (`tur`, `eng`, `script/Arabic` …); empty: the models of the profile's `languages` that are installed (`tr` → `tur`, `ota` → `script/Arabic`) |
| `max_pages` | `3` | pages read per document, spread over it (the middles of equal parts); the text of the others is extrapolated |
| `dpi` | `200` | resolution the pages are drawn at |
| `max_side` | `5000` | largest side of a drawn page in pixels; a larger page is cropped to its top left square |
| `timeout` | `60` | seconds to read the pages of one document, on top of `extraction.timeout` |
| `min_confidence` | `30` | words Tesseract is less sure of (0–100) are left out of the text: smudges, ornaments, photographs |
| `tesseract`, `pdftoppm` | the names | the programs: names on `PATH` or paths |
| `tessdata` | | directory of the Tesseract models, if not Tesseract's own |

The programs run inside the extraction process, so they share its memory and CPU limits
and are killed with it; the document reaches them through a pipe and is never written to
disk. Each reads with one thread (`OMP_THREAD_LIMIT=1`): documents are read in parallel
instead (`extraction.concurrency`). The text read counts like any other text: its
language and quality are judged, and its size is extrapolated to the document's other
pages. The volume verdict of a record says how much of its text was read by OCR and with
what mean confidence. Reading with a model of another language works poorly (a Turkish
model drops French accents), so add the models of the languages your sources hold.

**`verification.render`** — pages whose text is written by scripts (an empty
`<div id="root">`, an Angular `<app-root>`, a "please enable JavaScript" notice) hold no
text until a browser runs them. With the `render` extra and a browser installed
(`pip install 'source-discovery[render]'`, then `playwright install --with-deps chromium`;
see [deployment](deployment.md#javascript-pages)) such pages are opened in headless
Chromium and judged by what the browser shows:

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | render when the browser is installed; without it such pages are reported as unrendered |
| `mode` | `auto` | `auto`: pages that look like an application shell (less than `min_text_chars` of text, scripts, and an empty mount point or a JavaScript notice); `always`: every HTML page; `never` |
| `hosts` | `[]` | host patterns whose pages are always rendered |
| `min_text_chars` | `300` | a page with more visible text is never taken for a shell |
| `timeout` | `30` | seconds to load a page |
| `idle_timeout` | `6` | seconds to wait for the page's network to fall quiet once loaded |
| `max_pages` | `6` | pages rendered per source: the landing page, its version in a wanted language and the sampled pages |
| `max_requests` | `80` | requests one rendered page may make |
| `concurrency` | `2` | pages rendered at the same time (all sources of a run) |
| `close_after` | `60` | seconds without a page to render after which the browser is closed, freeing its memory; it starts again when a page needs it (`0`: open until verification ends) |
| `block_resources` | `[image, media, font, stylesheet]` | resource types not loaded: they hold no text |
| `executable_path` | | a Chromium binary other than Playwright's |

The browser follows the crawler's rules. It sends the crawler's user agent and
`Accept-Language`; the page's own requests for content (documents, XHR and `fetch`,
everything from the page's own site) are refused when robots.txt disallows them, so an
API the site keeps out of reach of robots stays out of reach; scripts and styles from
other hosts (CDNs) are loaded without consulting their robots.txt, as they are code, not
content. All the browser's connections, redirects included, pass through a guard on
`127.0.0.1` that refuses private and local addresses like the fetcher does (see
`http.block_private_networks`) and connects to the address it checked; service workers,
downloads and QUIC are off and TLS errors are never ignored. The rendered page is
archived next to the page as served, and the `page` evidence lists the requests each
rendered page made and the ones refused (`render`). A page that needed rendering but
could not be rendered is named in the `language` and `quality` verdicts, so an empty
result is not mistaken for an empty site. When that page is the landing page, the
verification is [cut short](criteria.md#verifications-cut-short): the verdicts that
need its text are kept from an earlier verification.

**Sites and records.** A site is sampled across its host and its volume is estimated
from its sitemaps. A record — a dataset on Hugging Face, an item on the Internet
Archive, a page below a site — is judged by its own content: the `content` probe reads
the record's text or rows and the sizes the platform declares for it, and only pages
that belong to the record are sampled when that is not possible. Unrelated pages of the
platform and the platform's sitemaps are never used for a record. A criterion with `applies_when` is evaluated only
when the condition is true (`skipped` when false or undecidable), for example:

```yaml
- id: quality
  applies_when: "source.kind in ['website', 'document']"
```

### `classification`

`classifiers`: classifier instances, run in order; later classifiers see earlier labels.

### `prioritization`

`prioritizer`: one plugin instance (built-in: `weighted`). See
[criteria.md](criteria.md#prioritisation) for the scoring model.

```yaml
prioritization:
  prioritizer:
    plugin: weighted
    params:
      weights: {license: 3, language: 3, quality: 2}
      default_weight: 1
      gates: [availability, robots, license]   # fail → excluded
      gate_unknown: penalize                    # keep | exclude | penalize
      adjustments:
        - when: "labels.domain_category == 'government'"
          multiply: 1.1
          reason: public sector
      tiers: {A: 80, B: 60, C: 40, D: 0}
```

### `reporting`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | write reports at the end of `run` and `rescore`; `report` and `evaluate --report` write them anyway |
| `output_dir` | `reports/{run_id}` | relative to the workspace; `{run_id}`, `{profile}`, `{date}` placeholders |
| `title` | profile description | report title |
| `include_excluded` | `true` | list gated sources too |
| `include_unverified` | `false` | list sources without results |
| `top` | none | limit to the N best sources |
| `latest_link` | `true` | keep a copy of the newest report in `reports/latest` (hard links to the files of a directory named after its run, where the file system has them) |
| `keep` | `30` | report directories kept: when a report is written, the oldest of those named after their run (`reports/{run_id}`) beyond this number are deleted; other directories are never touched; `0` keeps all |
| `compress_older` | `true` | when a report is written, the JSON and JSON Lines reports (which list every source) of the older directories named after their run are compressed: `report.json.gz`, `sources.jsonl.gz` |
| `reporters` | json, jsonl, csv, markdown, html | reporter instances |

### `evidence`

```yaml
evidence:
  store:
    plugin: local
    params: {path: evidence, compress: true, verify_on_read: true}
  keep_artifacts_for: 90d
```

| Key | Default | Meaning |
|---|---|---|
| `store` | `local` | the evidence store plugin and its parameters |
| `keep_artifacts_for` | `90d` | after a run that discovers or verifies, the raw artefacts (pages, files, API responses) whose content was not stored again for this long are deleted, unless the latest evidence of a source or a discovery in the catalog cites them; evidence records, with the artefacts' digests, are kept; `0` keeps every artefact ([retention](evidence.md#retention)) |

## Plugin instances

Discoverers, probes, criteria, classifiers, the prioritiser, reporters and the evidence
store are configured the same way:

```yaml
- id: cc_turkish            # instance id (unique within its list); defaults to the plugin name
  plugin: commoncrawl       # registered name or "package.module:Class"; defaults to the id
  enabled: true
  params: {patterns: ["*.gov.tr"], language: tr}
```

Several instances of one plugin can coexist under different ids (for example two
`commoncrawl` discoverers with different patterns, or several `rule` criteria).
Parameters are validated against the plugin's schema: unknown keys and wrong types are
errors. Every built-in plugin and its parameters are listed in
[plugin-reference.md](plugin-reference.md).

## Validation

```bash
sdisc --profile profile.yaml config validate   # schema + instantiates every plugin
sdisc --profile profile.yaml config show       # merged profile as YAML (or --format json)
sdisc config schema > profile.schema.json      # JSON Schema, e.g. for editor completion
```

Configuration errors exit with status 2 and name the file and the offending key.
