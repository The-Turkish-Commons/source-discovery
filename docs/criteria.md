# Probes, criteria and scoring

Verification is split in two steps:

* **Probes** observe a source — they make the (polite, robots.txt-checked) HTTP requests,
  parse what they get and store **evidence**: a JSON record plus the raw artefacts it was
  derived from. Probes never judge.
* **Criteria** judge evidence. They are pure functions of stored evidence, never fetch
  anything, and return a **result**: a status, a score in `[0, 1]`, a confidence, a
  message, details and the ids of the evidence they cite.

Because criteria only read stored evidence, changing a criterion's parameters, a weight
or a rule only needs `sdisc rescore` — no new requests.

| Status | Meaning |
|---|---|
| `pass` | requirement met |
| `warn` | met with reservations, or needs human review |
| `fail` | requirement not met |
| `unknown` | the evidence does not allow a decision (missing, ambiguous, below a confidence threshold) |
| `skipped` | not applicable (`applies_when` false, kind not covered) |
| `error` | the criterion crashed; the message says why |

The parameter tables of every probe and criterion are in
[plugin-reference.md](plugin-reference.md). This document explains *how they decide*.

* [Probes](#probes)
* [Criteria](#criteria): [availability](#availability) · [robots](#robots) ·
  [ai_optout](#ai_optout) · [license](#license) · [usage_rights](#usage_rights) ·
  [language](#language) · [quality](#quality) · [volume](#volume) · [privacy](#privacy) ·
  [access](#access) · [freshness](#freshness) · [domain](#domain) · [rule](#rule)
* [Verifications cut short](#verifications-cut-short)
* [Prioritisation](#prioritisation)

## Probes

| Probe | Evidence kind | What it records |
|---|---|---|
| `page` | `page` | Landing page fetch: final URL, redirect chain, status, selected headers, timing, media type, body artefact, external links |
| `robots` | `robots` | robots.txt status and mode (`parsed`, `allow_all` on 4xx, `disallow_all` on 5xx/unreachable as RFC 9309 requires), verdict for our product token, verdicts for every AI agent in the catalogue, `__usage_ai-training` policy tokens, aipref `Content-Usage` and Cloudflare `Content-Signal` lines, sitemaps, crawl-delay |
| `html_meta` | `html_meta` | `<title>`, language attributes, `<meta>` (robots, `noai`, `noimageai`, generator, Dublin Core), `rel=license`, JSON-LD types and licence/date fields, feeds, alternate links, `Content-Language` |
| `declared` | `declared` | Licence, language, size and update claims made by discovery sources (CKAN, Zenodo, Hugging Face, Wikidata …); for a record no discoverer described (added by hand, evaluated directly), the claims of its platform's API (`record_apis`: Zenodo, Hugging Face, Internet Archive) |
| `license` | `license` | All licence statements with method, confidence and excerpt; the selected primary licence; conflicts between families |
| `language` | `language` | Language shares of the landing page and sampled internal pages (lines that read as running text; lists of names in many languages are ignored), declared languages |
| `quality` | `quality` | Text metrics of sampled pages (word counts, symbol ratio, duplicate lines, stop-word ratio …) |
| `volume` | `volume` | Sites: sitemap URL counts (sampling nested sitemaps), MediaWiki / WordPress statistics when sitemaps are missing or incomplete, declared sizes, average text size, estimated pages / text bytes / tokens. Records: the size of the record's content (text files, dataset sizes, per language) |
| `content` | `content` | Records on data platforms: text samples and sizes of the record itself — Internet Archive text files (`_djvu.txt`), Hugging Face configuration sizes per language (dataset viewer or card) and first rows (or, when the viewer gives none, a data file of the repository in a wanted language), Zenodo text files (plain text, CSV, JSON Lines, XML, linked data …, read through the files API) and its archives and documents, opened (see below) |
| `access` | `access` | APIs, OAI-PMH, CKAN, bulk downloads, git repositories, feeds, sitemaps; login walls, paywalls, CAPTCHAs/bot challenges, JavaScript-only pages, HTTPS |
| `privacy` | `privacy` | Counts and density of personal-data matches (validated where possible), masked examples, privacy policy link, user-generated content signals |
| `terms` | `terms` | Terms / legal pages and the sentences that restrict or permit AI use, scraping, reproduction or commercial use, and attribution requirements; also what the host tells automated tools in the comments of its robots.txt and in its `/llms.txt` (`statements`) |
| `tdmrep` | `tdmrep` | W3C TDMRep reservation from `/.well-known/tdmrep.json`, `tdm-reservation` / `tdm-policy` headers and meta tags |
| `ai_txt` | `ai_txt` | Spawning `ai.txt` rules, reduced to "text / images reserved" plus the reserved patterns |
| `rsl` | `rsl` | RSL 1.0 licence documents (from robots.txt `License:`, `<link rel="license" type="application/rsl+xml">` or headers): permitted / prohibited usages, payment terms |
| `archive` | `archive` | Wayback Machine availability and first capture date (disabled by default) |

A probe only runs when an enabled criterion (or a rule) needs its evidence kind. Probes
that need the landing page reuse the `page` evidence and its artefact, so a source is
fetched once per run; internal pages for sampling (`verification.sample_pages`) are
picked from same-site links and fetched once for all probes. When the landing page
links to fewer pages than that — an application whose menus are scripts, a search box —
the rest are taken from the site's sitemap, spread over it (a sitemap in alphabetical
order is not sampled at its first entries only) and in a wanted language where the
sitemap says. For a record (`verification.scope`), the samples are the record's content
from the `content` probe, or else pages whose path belongs to the record
(`record_sample_pages`).

**JavaScript pages.** A page whose text is written by scripts (an application shell:
little text, scripts and an empty mount point or a "please enable JavaScript" notice)
is rendered in a headless browser when one is installed (`verification.render`), for
the landing page and for each sampled page that needs it; the probes then judge the
rendered page. The browser obeys robots.txt for every request for content and the
private-network guard for every connection. The `language` and `quality` verdicts say
when text was rendered (`text rendered with a browser`), when a rendered page's own
requests were refused (`its requests to api.example.org were refused: robots.txt …`:
its data may be what robots.txt keeps out) and when a page needed rendering but no
browser was available, so that an empty result is not taken for an empty site.

## Criteria

### availability

Passes on HTTP 2xx. Fails on 4xx, permanent errors and fetches refused by robots.txt
or the private-network guard. Temporary failures — timeouts, connection errors, 408,
429 and 5xx answers, an unavailable robots.txt — are `unknown` (`on_transient`) and the
source is verified again after `verification.retry_errors_after`. `offsite_redirect` decides what a redirect to another
registrable domain means; `max_response_ms` turns slow answers into a warning;
`require_html` fails non-HTML landing pages. When the page of a record on a data platform
answers 401 or 403 (Zenodo refuses crawlers on its pages), the `page` probe asks the
platform's API for the record (`record_apis`: Zenodo, Hugging Face, Internet Archive) and
the criterion passes if the record is available there. A landing page that stands in for the site
— a maintenance or "coming soon" notice, recognised by the `page` probe's
`maintenance_pattern` in its title or in a short page — is `unknown` by default
(`on_maintenance`) and the source is verified again later; a parked domain offered for
sale fails (`on_parked`).

### robots

Evaluates robots.txt for `http.robots_agent` (RFC 9309: most specific group, longest
match, `Allow` wins ties, `*` and `$` wildcards). `scope: source` checks the source's own
URL, `scope: root` the site root. When robots.txt cannot be fetched (5xx, network errors)
the standard requires assuming *complete disallow*: nothing is crawled. `unreachable`
decides whether that is unknown (default: the source is verified again after
`verification.retry_errors_after`), a warning or a failure.

### ai_optout

Looks for machine-readable signals that the publisher refuses AI use. Each signal is a
switch under `signals`:

| Signal | Source | Refusal when |
|---|---|---|
| `robots_agents` | robots.txt | at least `min_blocked` AI agents of the configured `categories` (default `training`) are disallowed from the source URL — counted only when they are blocked by name, or robots.txt does not block everyone |
| `wildcard_disallow` | robots.txt | `User-agent: *` disallows the whole site |
| `policy_token` | robots.txt | `__usage_ai-training` (and other policy tokens in the catalogue) is disallowed; the `*` group never applies to policy tokens |
| `content_usage` | robots.txt | IETF aipref `Content-Usage` line gives `usage_label` (default `train-ai`) the value `n` |
| `content_signal` | robots.txt | Cloudflare `Content-Signal` gives `content_signal_key` (default `ai-train`) the value `no` |
| `http_header` | landing page | `Content-Usage` response header refuses `usage_label` |
| `tdmrep` | TDMRep | `tdm-reservation: 1` from the well-known file, headers or meta |
| `noai_meta` | landing page | `noai` in a robots meta tag or `X-Robots-Tag` |
| `ai_txt` | `/ai.txt` | text files are reserved |
| `rsl` | RSL | `ai-train` is prohibited (permitted with payment is *conditional*) |
| `terms` | terms pages | the terms restrict AI use / data mining (off by default: heuristic) |

Signals combine like the aipref vocabulary: **any refusal wins**, otherwise any explicit
permission is a pass, otherwise `no_signal` decides (default `pass` with score
`no_signal_score`, so "nothing found" ranks below "explicitly allowed"). A refusal
becomes `on_optout` (`fail` or `warn`), a payment condition `on_conditional`. When
robots.txt or the landing page could not be read (robots.txt unavailable, the page not
fetched, HTTP 5xx, a maintenance notice), finding no refusal is `unknown`, not a pass:
that is where sites say no. A [verification cut short](#verifications-cut-short) keeps
the earlier verdict instead. The `unavailable` detail lists what could not be checked:
also a well-known file that timed out or answered HTTP 5xx (a 4xx means there is none),
and an RSL licence declared but not read.

The default profile reports opt-outs as warnings; `ai-training` makes them gates.

### license

The probe gathers licence statements, best first: `rel=license` links, JSON-LD
`license`, catalogue metadata (`declared`), `<meta>`/Dublin Core, linked licence pages,
footers, then the main text (method confidences are configurable). Creative Commons
licences are recognised from deed and legal-code URLs (any version, port or
translation), from codes such as `CC BY-SA 4.0`, and from long names in English, Turkish,
German, French, Spanish, Italian, Portuguese and Dutch; other licences from SPDX ids,
names, aliases, URLs and text patterns in the [licence knowledge base](configuration.md#data).
"All rights reserved" and similar statements map to `LicenseRef-All-Rights-Reserved`
(family `proprietary`).

The criterion checks the primary licence, in this order:

1. no licence found → `on_unknown`;
2. a `denied` id or a licence of the `denied_families` → `fail`;
3. an `allowed` id or a licence of the `allowed_families` whose attributes do not match
   `require_attributes` → `fail`; neither allowed nor denied → `on_other`;
4. a licence that covers a compilation and not the works in it → `on_contents_not_covered`
   (`warn` by default). A database licence says so in its own terms: ODbL and ODC-By
   (`covers_contents: false` in the knowledge base) do "not cover any rights (other than
   Database Rights or in contract) in individual Contents contained in the Database", so
   the texts of a corpus under ODC-By (C4, mC4, FineWeb, MADLAD-400) stay their authors'.
   A web corpus under CC0 can say the same on its card ("we do not own any of the text",
   "subject to Common Crawl's terms of use"): the probe keeps such statements, each with
   an excerpt of the page it was found on, in its evidence (`contents_not_covered`; the
   patterns are its `contents_not_covered_phrases`). The knowledge base is read when the
   criterion runs, so a `rescore` applies it to evidence gathered before. Set `pass`
   where the contents are facts rather than works (open data tables);
5. confidence below `min_confidence` → `warn` (for example a licence stated by the
   uploader of a record on an open platform: the probe's `uploaded_by_users` caps the
   confidence of licences found for records on such hosts — `archive.org` 0.45,
   `huggingface.co` 0.75 by default — because the uploader is not necessarily the
   rights holder);
6. a licence flagged for review in the knowledge base (e.g. official works) → `on_review`;
7. a statement of another licence family that is about as strong as the primary one
   (confidence within 0.1) or more restrictive (a "non-commercial" footer beside a
   CC BY-SA link) → `on_conflict`; weaker mentions of more open licences, such as a
   copyright policy page that also names CC0 or public-domain texts, are not conflicts;
8. otherwise → `pass`.

`score: openness` uses the family's openness (public domain 1.0, permissive 1.0,
copyleft 0.9 …), `binary` gives 1 or 0.

`exceptions` replace the outcome when their condition holds, like those of
`usage_rights` below; `applies_to` limits them to some outcomes. The Turkish Commons
profile sends official works behind a site-wide "Tüm hakları saklıdır" notice to legal
review instead of excluding them, and leaves openly licensed ones alone:

```yaml
- id: license
  params:
    exceptions:
      - name: fsek_31_official_works
        when: "host_in(source.host, ['mevzuat.gov.tr', 'resmigazete.gov.tr'])"
        status: warn
        applies_to: [fail, unknown]
        message: "official works (FSEK art. 31): legal review required"
```

### usage_rights

Answers "may I use this source for purpose X?" for each purpose in `purposes`
(`ai_training`, `redistribution`, `commercial`, `derivatives`, `research`, or your own).
A purpose is permitted when the licence has the attributes in `purpose_attributes`
(e.g. `commercial: {commercial_use: true}`), the terms of use raise none of the
`terms_flags` for it, and — for `ai_training` — the `optout_criterion` did not fail.
A licence found with less confidence than `min_license_confidence` (e.g. stated by an
uploader) only gives a warning.
The combined status is `fail` if any purpose fails, else `unknown` if any is undecided,
else `warn` if any needs review, else `pass`. `exceptions` are conditions that, when
they hold, override the outcome with their status and message (the first matching one
wins; `applies_to` limits one to some outcomes), for example a review flag for official
works:

```yaml
- id: usage_rights
  params:
    purposes: [ai_training, redistribution]
    exceptions:
      - name: official_gazette
        when: "host_in(source.host, ['resmigazete.gov.tr'])"
        status: warn
        message: "official texts: check FSEK art. 31 before use"
```

### language

Passes when the wanted `languages` make up at least `min_share` of the sampled text
(warning above `warn_share`). Without a list of its own it wants the profile's
`vars.languages`, the languages pages are read in (see below), and without them English. Detection uses a built-in stop-word / character model or,
with the `lang` extra, [py3langid](https://github.com/adbar/py3langid); `candidates`
restricts detection to plausible languages.

**Catalogue records.** The landing page of a dataset on Hugging Face, an item on the
Internet Archive or a record in a repository describes the content instead of containing
it, and its text is mostly in the platform's own language, so it is never used for
the kinds listed in `catalog_kinds` (`dataset`, `collection`, `document`, `repository`,
`api`, `file`). They are judged, in this order, by:

1. **sizes per language** (`content` evidence), when the record's parts are named after
   languages — Hugging Face configurations `tr`, `tur_Latn`, `20231101.tr`, `en-tr` (a
   pair counts half for each language); folders or files of a Hugging Face repository
   (`data/tr/`, `wikipedia.tr.jsonl`) when its configurations name no language; files of
   a Zenodo record (`corpus_tr.zip`, `dbnary_tr.ttl.bz2`); folders or files inside an
   opened archive (`Dialogs.zip:Dialogs/TR/`) — and those parts make up at least
   `min_sized_share` of the record. With `separable_parts` (default) a record that
   publishes a wanted language as a part of its own passes with score 1, whether its
   other parts are sized or not: that part can be collected on its own, and the volume
   criterion's `languages` counts only it. Otherwise the share of the wanted languages
   applies to `min_share` / `warn_share`;
2. **the record's content** (`content` samples: an archived book's text, a dataset's first
   rows), detected like a page's text;
3. **the languages declared** in the catalogue metadata (language tags, language fields).
   With `declared_match: any` (the default) the criterion passes when a wanted language
   is declared, with a score equal to the share of wanted languages among the declared
   ones, so multilingual records rank below monolingual ones; with `majority` the
   `min_share` / `warn_share` thresholds apply to that share.

A content sample is the start of a file, so it may miss the part of a multilingual
record in a wanted language. When the sample is in another language and the catalogue
declares several languages including a wanted one, the catalogue decides (as in step 3)
but the result is at most `warn`.

Websites are always judged by their text. **Multilingual sites** are sampled in the
wanted languages where they publish them: when the landing page is in another language
and lists a version in a wanted one (`<link rel="alternate" hreflang="tr">`), that
version is sampled and its links followed; links into a section in a wanted language
(`/tr/…`) are preferred and links into another language's section (`/en/…`) avoided.
Requests carry an `Accept-Language` header built from `vars.languages`
(`http.accept_language`). The message names the site's languages and, when its sitemaps
show it, the share of its pages in the wanted languages ("the site is published in de,
en, tr; tr: 20% of its pages").

With less than `min_chars` of text and no catalogue declaration, the languages a page
declares (`<html lang>`, metadata) give at most a warning; without any declaration the
result is `on_insufficient_text`.

### quality

The probe computes metrics on each sampled page; the criterion counts how many of the
thresholds are met (score = share of checks passed) and compares the score with
`pass_score` / `warn_score`:

| Threshold | Default | Check |
|---|---|---|
| `min_words` | 200 | enough words on the page |
| `min_mean_word_length` / `max_mean_word_length` | 3 / 12 | words look like words |
| `max_symbol_ratio` | 0.1 | `#` and ellipses per word |
| `max_bullet_lines` | 0.9 | not only bullet lists |
| `max_ellipsis_lines` | 0.3 | not mostly truncated lines |
| `min_stopword_ratio` | 0.05 | natural language (per detected language) |
| `min_alpha_ratio` | 0.8 | words containing letters |
| `max_duplicate_lines` | 0.3 | little boilerplate repetition |
| `min_terminal_lines` | 0.12 | lines ending in punctuation |
| `max_short_lines` | 0.67 | not mostly menus |
| `max_link_text_ratio` | 0.6 | not mostly link text |

Thresholds set on the criterion are re-evaluated from stored metrics (no refetch). The
heuristics are independent re-implementations of ideas from Gopher, C4 and FineWeb.
Kinds other than websites, collections, documents, feeds and datasets are skipped by
default. A record is assessed only from a sample of its content (`records_need_content`):
the text of its page on a platform says nothing about the quality of the content.

### volume

Estimates how much content a source offers. A site: declared sizes, sitemap URL counts
(nested sitemaps are sampled and extrapolated) multiplied by the average text size of
sampled pages. When a site has no sitemap, or only a news sitemap or one listing fewer
than `min_sitemap_urls` pages, the probe asks the site's platform
(`platform_statistics`): the MediaWiki API's article count, or the WordPress REST API's
post and page counts. A site whose sitemaps may be incomplete is never called too small:
the criterion reports `on_unknown` ("at least …") instead of `fail`. A record: the size of its own content — text files of an archived item,
the data size of a dataset (from the platform), or declared sizes; never the hosting
platform's sitemaps. Once the `content` probe has sorted a record's files, text counts,
never the declared size of all files (that would count audio and images as text):

* plain-text files (text, CSV, JSON Lines, XML, HTML, linked data …) by their size;
* archives and documents, opened (`verification.extraction`, the largest
  `max_files` of a record): a **zip** archive by the sizes of its text members, listed
  from its central directory by range requests, and one PDF or Word member read and
  extrapolated to the others; a **gzip, bzip2, xz or zstd** file by the compression
  ratio of its first megabytes (a `.tar.gz` by the members found there); a **Parquet**
  file by the sizes of its prose columns in its footer (exact when the writer recorded
  `SizeStatistics`); a **PDF** by its first `max_pages` pages, extrapolated to the
  others; Word, OpenDocument, EPUB, RTF, Excel and PowerPoint files whole. Files not
  opened are extrapolated from the opened files of the same format;
* a PDF without a text layer (scanned pages) is read with OCR when Tesseract is
  installed (`verification.extraction.ocr`): a few pages spread over it, extrapolated to
  the others. The message says how much of the text was read by OCR and with what mean
  confidence; without OCR, the record's scanned documents are reported with the reason
  ("text needs OCR: tesseract and pdftoppm not found"), and a scan in which OCR found no
  text is reported as such.

`details` say which part was counted and which extrapolated (`plain_text_bytes`,
`contained_text_bytes`, `estimated`, `scanned_bytes`, `unopened_bytes`, `ocr_bytes`, and
`ocr` with the pages read, their mean confidence and the models, or the reason OCR was
not possible). A record whose
text is too small but whose unopened files (old binary Office formats, 7z, rar …) could
hold the rest is reported as `on_unknown` ("at least …", with the formats); a record
none of whose files holds text (audio, images, code, archives of those) fails with "no
text" and `details.no_text` (the Turkish Commons profile excludes such records). With `languages`, only the part of a record in those languages
counts when its size is known per language, and only the part of a multilingual site in
those languages: its sitemaps give the share of pages per language, from the names of
its child sitemaps (`sitemap-tr.xml`, `/tr/sitemap.xml`) when most of them name one,
else from the sampled page URLs (`hreflang` alternates of each `<url>`, or a language
path `/tr/…`). `metric` selects `text_bytes`, `pages` or
`tokens`; the score grows logarithmically from `min` (below: `fail`) to `target`
(score 1).

### privacy

Detectors are regular expressions with optional validators (`luhn` for payment cards,
`iban` for IBAN checksums, `tckn` for Turkish identity numbers). The criterion fails when
matches per 10,000 characters exceed `max_density` or when a `zero_tolerance` detector
(payment cards and IBANs by default) has a validated match, and warns above
`warn_density`, for user-generated content (comments, forums) when `ugc_warn` is set, or
for a missing privacy policy when `require_privacy_policy` is set. Only masked examples are
stored in evidence. Add detectors in a profile with `extra_detectors`:

```yaml
- id: privacy
  params:
    extra_detectors:
      - {name: tc_kimlik, pattern: '(?<!\d)[1-9]\d{10}(?!\d)', validator: tckn}
```

### access

Scores the best access method (`method_scores`: bulk download 1.0, API/OAI-PMH/CKAN/git
0.9, sitemap 0.7, feed/file 0.6, HTML 0.5) minus `penalties` for barriers (login,
paywall, CAPTCHA, JavaScript-only, gated, no HTTPS). A page whose text is written by
scripts counts as JavaScript-only even when it was rendered (`rendered` in the evidence):
harvesting it takes a browser. Methods inferred only from the
platform (e.g. "WordPress sites usually have a REST API") count with `probable_factor`.
Barriers in `fail_on` fail the criterion.

### freshness

Takes the newest date from `Last-Modified`, page metadata (JSON-LD, Dublin Core,
`article:modified_time`), sitemap `lastmod` and declared update dates. The score halves
every `half_life`; older than `max_age` is `on_stale`.

### domain

Allow/deny lists of host patterns (`*.gov.tr`, `=www.example.org`, `re:<regex>`) and
TLDs, plus a score per host pattern — useful to prefer or exclude publishers.

### rule

A criterion written as conditions in the [rule language](rules.md): `fail_when`,
`warn_when` and `pass_when` are evaluated in that order and the first that holds decides.
If a restrictive condition cannot be decided (missing evidence) the result is
`on_unknown`, never a later `pass`. When no condition holds, the result is `default`
(automatic: `pass` if only fail/warn conditions are given, `fail` if only `pass_when` is
given). Evidence the rule reads is collected automatically.

## Verifications cut short

A verification is cut short when the landing page cannot be fetched for a temporary
reason (a timeout, a connection failure, HTTP 5xx or 429, robots.txt unavailable, a
maintenance notice), or when its text is written by scripts and the browser cannot show
it (a timeout, a browser error, a browser that cannot start). The criteria that need the
page's text are then `unknown`, and an unknown licence only lowers the score: a source
excluded for an "all rights reserved" notice would come back. So a criterion such a
verification leaves `unknown` keeps the verdict of an earlier one, if it is a verdict
(`pass`, `warn` or `fail`) not older than `verification.keep_verdicts_for` (90 days).
Its message ends with when it was made and why it was not made again (`verdict of
2026-12-01, not checked again: HTTP 503`), its details hold the reason (`kept`), and it
cites the evidence it was made on. `rescore` does the same, so the next run does not undo
it. The results about the failure itself, `availability` and `robots`, are the new
ones. A pass is only as good as what was read: one whose `unavailable` detail names
robots.txt or the landing page is not kept. The source is verified again after `verification.retry_errors_after`, unless the
browser could not start: that is not the source's doing.

## Prioritisation

The built-in `weighted` prioritiser computes for every source:

```
score = 100 × Σ wᵢ·sᵢ / Σ wᵢ        (over counted criteria)
```

* `wᵢ` comes from `weights` (criterion id → weight; `default_weight` for the rest; 0
  removes a criterion from the score).
* `sᵢ` is the criterion's own score, or `status_scores` (`pass` 1, `warn` 0.5,
  `fail` 0) when it has none. With `confidence_policy: shrink` (default) a score is pulled
  towards `neutral_score` in proportion to its uncertainty:
  `s = neutral + (raw − neutral) × confidence`. `weight` multiplies the weight by the
  confidence instead; `ignore` uses raw scores.
* `unknown` and `error` results count as `neutral_score` (`unknown_policy: neutral`),
  as 0 (`zero`) or not at all (`ignore`). Skipped results never count.
* **Gates** exclude a source when a listed criterion has a status in `gate_statuses`
  (default `fail`). An undecided gate (`unknown`/`error`) is kept (`gate_unknown: keep`),
  excluded (`exclude`) or multiplies the score by `gate_unknown_penalty` (`penalize`).
* **Adjustments** are rules that multiply, add to or exclude:

  ```yaml
  adjustments:
    - when: "labels.domain_category == 'government'"
      multiply: 1.1
      reason: public sector publisher
    - when: "criteria.volume.score < 0.1 and labels.site_type == 'blog'"
      add: -10
    - when: "source.host == 'spam.example'"
      exclude: true
  ```

* `hint_weight` mixes in the discoverer's priority hint (off by default).
* **Tiers** map scores to labels (`A` ≥ 80, `B` ≥ 60, `C` ≥ 40, `D` otherwise); excluded
  sources have no tier.

Every contribution (weight, raw and effective score, confidence) and every gate and
adjustment is stored with the result, so `sdisc sources show URL` and the reports can
explain each ranking. Another ranking model is a plugin away
([plugins.md](plugins.md#prioritisers)).

Findings are evidence for human review, not legal advice.
