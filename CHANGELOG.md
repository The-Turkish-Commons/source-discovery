# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

* `discovery.exclude_uri_files` leaves out the sources listed in files (one URI per line), such
  as those an earlier release already took or an earlier run judged; `http.host_delays` waits
  longer between requests to named hosts, e.g. to share a rate limit with another program.

* The Turkish Commons profile adds `ttc-v026.yaml`, a 10,000-source run that judges as
  `ttc-policy.yaml` and discovers more widely: all open-access Turkish publications on Zenodo
  under CC0, CC BY or CC BY-SA, searched by publication year (13,416 records on 2026-12-29,
  over the 10,000 hits Zenodo answers per search), records that name no language but have
  Turkish words in their titles (some 5,000), and Turkish journals in DOAJ. It waits 3 s between
  requests to zenodo.org, so that it and TTC's own capture stay under Zenodo's 30 a minute.

* The Turkish Commons profile adds `ttc-policy.yaml`, a bulk run under TTC's own content
  policy: it counts only per-document sources TTC can take as they are. The licence must be
  CC0 1.0, CC BY or CC BY-SA 2.0 to 4.0 (other open licences go to review); datasets go to
  review (TTC takes a dataset's texts only where they are the uploader's own), and so do
  websites (a web domain enters TTC only after the owner's review; a journal found in DOAJ
  counts), sources TTC already takes and journals hosted on DergiPark. It discovers open
  Turkish publications on Zenodo under those licences only (`zenodo_ttc_publications`, some
  13,000 records on 2026-12-28, most viewed first) and Turkish journals in DOAJ, and switches
  every other discoverer off. Of the 1,500 sources `ttc-1000.yaml` collected, some 75 fitted
  TTC's policy.

* A `dataset_scan` discoverer finds websites in the rows of datasets by reading their
  Parquet files from the Hugging Face Hub: it looks for a list of phrases in the text of
  each row and emits the sites of the matching pages, those with the most first, like
  `dataset_search`, without depending on the Dataset Viewer's search service. A split's
  files are read in an order spread over all of them, up to `max_bytes` per split (a file
  larger than `max_file_bytes` is passed over); each is downloaded by ranges to a
  temporary file, read a batch of rows at a time and deleted. The number of phrases costs
  no request. It needs `pyarrow` (new extra `parquet`, also in `all`). The Turkish Commons
  profile adds `corpus_scan_tr` (the 58 licence phrases in samples of FineWeb-2,
  mogan-turkish-web and HPLT 2.0; 500 MB per corpus, 3 GB in `ttc-1000.yaml`, where it
  replaces `corpus_search_tr` in the first wave) and disables `corpus_search_tr`: late in
  2026 the Dataset Viewer answered "the dataset index is loading" for hours for every one
  of these corpora, and 232 searches found 6 pages. A trial read 1.5 GB of the three
  corpora in 13 minutes: 69 sites with 119 matching pages.

* `scripts/collect_qualified.py` runs a profile until a given number of sources meet every
  one of its conditions (not excluded, every gate `pass`; `warn` and `unknown` do not
  count), then lists them in CSV and JSON Lines with the sources that need review apart.
  It discovers in waves (`vars.collect_waves`) and verifies in rounds, stopping as soon as
  enough sources qualify. It can be stopped and started again at any time. A source that
  keeps failing is set aside, a round that reached almost none of its sources (the
  network or a platform is down) is undone and retried after a wait, and a failed
  discoverer is retried on its own. It also waits while another run holds the workspace
  and stops before the disk is full. The Turkish Commons example adds
  `ttc-1000.yaml` (the same conditions with the limits of a bulk run) and a Turkish guide
  to collecting 1000 sources on a server (`1000-kaynak.md`).
* Licences that cover a compilation and not the works in it are recognised. The licence
  knowledge base marks ODbL and ODC-By `covers_contents: false`: by their section 2.4 they
  do "not cover any rights … in individual Contents contained in the Database". The
  licence probe keeps statements such as "we do not own any of the text" or "subject to
  Common Crawl's terms of use", each with an excerpt (`contents_not_covered`; patterns in
  its `contents_not_covered_phrases`), and the licence criterion gives
  `on_contents_not_covered` for both (`warn` by default). Web corpora built from crawled
  pages (C4, FineWeb, MADLAD-400 under ODC-By; OSCAR and HPLT under CC0) are no longer
  taken for openly licensed texts. The knowledge base is read when the criterion runs, so
  `rescore` applies it to evidence gathered before. The Turkish Commons profile also knows
  such corpora and their copies by name (`web_crawl_corpus`): they are kept for review
  and do not count among the sources that meet its conditions.
* `scripts/collect_qualified.py` judges the sources verified before again from their
  stored evidence (`rescore`: no page is fetched again) when the profile, the data files
  it names or source-discovery itself changed since its last start, so that the count
  follows the conditions in force. Its lists say why each candidate for review is one
  (`review_reasons`: the message of every gate it does not pass).
* A `dataset_search` discoverer searches the rows of datasets through the Hugging Face
  Dataset Viewer (`/search`, full text; `/filter`, SQL conditions) and emits the websites
  of the matching rows, those with the most matching pages first: in a web corpus every
  row keeps the address of its page. A full-text search also returns rows with only some
  of its words, so a row is kept only when its text contains the phrase itself (letter
  case, accents and punctuation aside). The candidates carry the phrases, the number of
  matching pages, examples and an excerpt, never a licence: a row is an old copy made by
  someone else, and the site is verified on the site. A dataset that is missing, gated or
  not searchable is skipped with a warning. When the Dataset Viewer says to slow down
  (429), the same page is asked again after a wait (`rate_limit_pause`, or the wait its
  answer names, doubled while it keeps saying so), within `max_rate_limit_wait`: the rate
  limit is the client's, so going on with another dataset would only be refused too. A
  token the viewer refuses where none is needed (mistyped, expired, revoked) is dropped for
  the run with a warning, instead of every dataset being skipped as not searchable. A
  search that can search no dataset at all is an error, so that it is tried again rather
  than taken for done with nothing found.
  Searches that fail are tried once more at the end of the run, after a pause
  (`retry_pause`), those set aside first, with new requests (never from the run's cache). What is still not
  done is named in a warning when the dataset never answered while others did, or when at
  most half of its searches are left (queries too heavy for it); it is an error, which has
  the discovery done again later, only when the dataset stopped answering or nothing
  answered at all. A progress line is logged each tenth of the way (`-v`). The Turkish
  Commons profile adds
  `corpus_search_tr`, 58 phrases with which Turkish and English pages state a licence its
  conditions can accept (CC BY, CC BY-SA, CC0, public domain), searched in
  mogan-turkish-web, FineWeb-2 (`tur_Latn`, train and test) and HPLT 2.0 (`tur_Latn`), in
  the first wave of `ttc-1000.yaml`.
* A discoverer can name the request a candidate came from (`DiscoveryContext.candidate`
  with `api_url` and `artifact`) when it gathers what it emits over many requests, a
  request can wait longer than `http.timeout` (`DiscoveryContext.get(..., timeout=…)`,
  `Fetcher.fetch(..., timeout=…)`), and a discoverer can ask again whatever the run was
  answered before (`DiscoveryContext.get(..., use_cache=False)`). `advertised_wait()`
  reads the wait an answer asks for (`Retry-After`, or the reset of a `RateLimit` header).
  `DiscoveryContext.skipped()` records a failed part the discovery can do without: a
  warning rather than an error, which still counts toward two failures in a row.

### Changed

* A document can state other terms than its record. The `content` probe (1.1.0) now looks
  for licence statements in the text of the documents it opens (PDF, Word … , not archives
  or data files) and keeps them (`licence_statements`), and the `license` criterion (1.3.0)
  compares them with the licence found for the record: where a document states more
  restrictive terms that are not themselves acceptable ("Tüm hakları saklıdır", CC BY-NC on
  a record under CC BY), the result is `on_document_terms` (a warning) and the statement is
  kept in the details; a stricter licence that is acceptable is recorded only. Among 55 open
  Turkish Zenodo publications sampled on 2026-12-28, 10 stated such terms in their PDF.
  Sources verified before keep no such statements: verify them again to apply it.

* The Turkish Commons profile adds `zenodo_turkish_pub`: open-access Zenodo publications in
  Turkish (15,140 on 2026-12-28: articles, papers, theses, books), each record one source
  whose licence comes from the record's own metadata, as for Zenodo datasets. `ttc-1000.yaml`
  lists the most recent 1000 in its first wave. In a trial, 7 of the first 10 verified met
  every condition (two carry NC licences, one has an English sample).

* The Turkish Commons profile adds `hf_turkish_tur` and `hf_multilingual_tur`: the two
  Hugging Face searches again for datasets tagged with the three-letter code `language:tur`
  alone (236 of the 251 so tagged on 2026-12-28 carry no `language:tr`, so the searches by
  `language:tr` never listed them). `ttc-1000.yaml` uses them in its first wave.

* The `license` criterion (1.2.0) no longer passes a licence found only in the main text
  of a page: a licence named in running text is as often that of a quoted work, a photo or
  the data a dataset was made from as the source's own. It gives `on_review` (a warning)
  instead; a licence in `rel=license`, JSON-LD, a meta tag, the footer, a linked licence
  page or the platform's metadata is not affected. New parameter `review_methods`
  (default `["main_text"]`; `[]` restores the old rule). It reads the stored evidence, so
  `collect_qualified.py` rescores a running collection on restart: in the Turkish Commons
  collection of 2026-12-28 this moves 27 of 1,445 qualified sources to review.

* `scripts/collect_qualified.py` logs what each discoverer of a wave found (candidates, new
  ones, an error, the candidate budget reached), and runs discovery with `-v`, so that the
  discoverers' own reports, such as how far a corpus search is, reach its log.
* `scripts/collect_qualified.py --rediscover` takes the discoverers to run again
  (`--rediscover corpus_search_tr`); alone, it still runs them all. A name that is in no
  wave is a configuration error, not a rediscovery that quietly does nothing.
* `scripts/collect_qualified.py` no longer waits for a discoverer that failed at its last
  start too (a site unreachable from the machine, such as a portal that blocks its
  address): it is tried once, the run goes on, and the log says how to switch it off. It
  is tried again at the next start, and waited for as before once it has worked.
* A source under ODbL or ODC-By, or one that says its licence covers only the
  compilation, gets `warn` from the licence criterion instead of `pass`. Where the
  contents are facts rather than works (open data tables), set the criterion's
  `on_contents_not_covered: pass`.
* The Common Crawl discoverer reads up to `max_pages` (now 10) pages of a pattern's index,
  spread over all of them, the middle one first, instead of its first captures. The index
  is in the alphabetical order of host names, so its first captures were those of the
  hosts whose names come first. `records_per_pattern` counts the captures over all the
  pages read. Each host found names the index page it was first seen on as its
  provenance.

### Fixed

* The Common Crawl discoverer read nothing from the server of the bulk run: the index server
  answered 504 to three pages in a row and the whole pattern was given up. It now reads the
  index files themselves from `data.commoncrawl.org` (`source: files`, the default): the
  blocks of a pattern's captures are found in the collection's `cluster.idx`, searched by range
  requests, and each block is read by a range request and decompressed. The six patterns of
  the Turkish Commons profile took some four minutes in a trial, 90 of 90 blocks read, 2,083
  sites. `source: index` asks the index server as before. With `files` a pattern is
  `*.domain`, `domain` or `domain/*`.

* The bulk Turkish Commons profile (`ttc-1000.yaml`) no longer asks the Istanbul
  Metropolitan Municipality's portal: `data.ibb.gov.tr` did not answer from the server of
  the bulk run (no connection within 60 s), and each start waited for it and counted it as
  a failed discoverer. `ibb_open_data` stays in `profile.yaml`; enable it in a bulk run
  with `--set discovery.discoverers.ibb_open_data.enabled=true`.

* `scripts/collect_qualified.py --status` counted against 1000 sources even when the run
  had been started with another `--target`. The collector now keeps the `--target` of its
  last start in the workspace, and `--status` and `--export-only` count against it unless
  given one of their own.
* `dataset_scan` said nothing while it read the files of a large split (half an hour or
  more for 3 GB on a small server): it now logs a line for each file read, with the
  megabytes read of the budget, the rows, the matching rows and the sites so far.

* The Common Crawl discoverer found nothing: it read the index pages of `*.gov.tr` and
  counted 0 captures. Asked for a page with `filter` parameters, the index answers "No
  Captures found" (404) even for pages full of captures that pass them (CC-MAIN-2026-51,
  page 3: 2,217 HTML pages answered 200 of 3,000), and the discoverer took each 404 for an
  empty page. A page is now asked for as the index documents it (`url`, `output=json`,
  `page`) and the `filters` are applied to the captures read; a filter the discoverer
  cannot apply is refused when the profile is loaded. A page that fails (504, 502, the
  index server's own 400, no answer, or a 404, which a page asked for without filters
  never holds) is asked again once, after the others and a pause (`retry_wait`, 30 s).
  Three pages failed in a row stop the reading of a pattern; the failures of one pattern
  no longer keep the next ones from being read (only two patterns in a row whose pages
  kept failing do). The log says how many captures were read and how many were kept.

* The run's response cache kept a refusal of the moment (429 too many requests, 408 …): a
  later request for the same URL in the run got the refusal again without being sent, so
  that trying again was no try at all. Such answers are no longer kept.
* A redirect with a malformed `Location` (`https:TR/default.aspx`, no `//`) failed the whole
  fetch: httpx prepares the request that would follow a redirect even when it is not to
  follow it, and the `InvalidURL` it raised is no `httpx.HTTPError`. A link longer than httpx
  sends (64 KiB) failed the same way. The page sampler shared by the language, privacy,
  quality and volume probes stopped at the first such page, so those probes of the source
  failed. The fetcher now keeps httpx away from `Location`, follows such a redirect as a
  browser does, and reports a URL httpx will not send as an `invalid_url` error. A bulk run
  of the Turkish Commons profile found it on `www.saglik.gov.tr`.
* The Common Crawl discoverer was never answered. It asked the index for thousands of
  captures at once and waited 20 s (`http.timeout`), while the index server takes some
  25 s for any answer and its gateway gives up after 30 s (HTTP 504). It now reads the
  index a page at a time (`showNumPages`, then `page=N`, a block of some 3,000 captures),
  waits up to `timeout` (a new parameter, 60 s) for each answer, and takes a page answered
  404 (no capture on it passes the filters) for an empty page rather than for the end. A
  page that fails is skipped with a warning. It is an error, which has the discovery done
  again later, only when more than half of a pattern's pages were not read, or two
  failures in a row have the server taken for down. A bulk run of the Turkish Commons
  profile found it: every query of `commoncrawl_tr` timed out, on every try.
* The Hugging Face discoverer stopped at the first dataset card with a count that is not a
  plain number (`num_examples: 1000+`): the datasets after it in the listing were never
  discovered. A count with a plus sign or thousands separators (`1000+`, `1,000`) is now
  read, a value that does not say a count (`10K`, `~1000`) is left out rather than guessed,
  parts of a card that are not where they belong are skipped, and a record that still
  cannot be read is skipped with a warning instead of ending the listing. A bulk run of the
  Turkish Commons profile found it: `hf_turkish` stopped after 1,793 datasets.

## [0.2.0] — 2026-12-25

Archives, documents, JavaScript pages and scanned PDFs are read; multilingual sites and
records are judged by their part in the wanted languages; a source down for a while keeps
its verdicts; evidence and reports no longer fill the disk; and many fixes found by
running the engine on real Turkish sites.

Upgrading from 0.1.0: workspaces and profiles work as they are. The first time 0.2.0
opens a workspace it adds two columns to the evidence database; nothing else needs
migrating. Verdicts change where 0.2.0 judges differently (see Changed and Fixed), and
three defaults now delete or compress data: stored pages and files not seen again for 90
days are deleted after a run (`evidence.keep_artifacts_for`, 0 keeps all), 30 report
directories are kept (`reporting.keep`) and older runs' JSON reports are compressed
(`reporting.compress_older`).

### Added

* Old reports are deleted: `reporting.keep` (30) report directories are kept, the newest
  of those named after their run. A daily run wrote 11 MB of reports for a catalog of 900
  sources, more as it grows, and none were ever removed.
* Archives and documents are opened (`source_discovery.extract`,
  `verification.extraction`). Zip archives and Parquet files are read by HTTP range
  requests: their central directory or footer gives the exact size of the text inside,
  and only sampled members or pages are transferred. gzip, bzip2, xz and zstd files are
  read from their start (`.tar.gz` members included) and extrapolated by their
  compression ratio. PDF (`pdf` extra: pypdf), Word, OpenDocument, EPUB, RTF, Excel and
  PowerPoint files are parsed in a separate process limited in memory and CPU time;
  long PDFs are extrapolated from their first pages, and PDFs without a text layer are
  reported as scanned. Every decompression is capped (`max_output_bytes`). Snappy and
  LZ4 are decoded in pure Python; zstd needs the `zstd` extra or Python 3.14.
* Zenodo records: the largest archives and documents are opened (`max_files`), the
  others extrapolated by format; their text joins the content samples, so language,
  quality and privacy judge what is inside. The `volume` criterion reports the counted
  and the extrapolated part, scanned documents (OCR needed) and the formats it could
  not open.
* Documents linked from sampled pages (`verification.document_samples`, default 1):
  a site's PDF issues or a scholarly record's `citation_pdf_url` are opened and sampled
  with its pages.
* Linked data files (Turtle, N-Triples, RDF/XML, JSON-LD) count as text; their literals
  are sampled.
* Multilingual sites: the landing page's version in a wanted language (`hreflang`) is
  sampled and its links followed; links into wanted-language sections (`/tr/…`) are
  preferred, other languages' sections avoided. Requests send `Accept-Language` from
  `vars.languages` (`http.accept_language: auto`). Sitemaps give the share of a site's
  pages per language (child sitemaps named after languages, `hreflang` alternates or
  language paths of the listed pages); the `volume` criterion's `languages` counts only
  that part, and the `language` criterion names the site's languages and the share.
* Multilingual records: Hugging Face datasets split into folders or files per language
  (`data/tr/…`) are sized per language from the repository tree and sampled in the
  wanted language (`content.hf_tree`); Zenodo records with a file per language, and
  archives with a folder per language, likewise. A part in a wanted language passes the
  `language` criterion as a separable part even when the other parts are not sized.
* The `terms` probe also reads the rules a host states for automated tools in its
  robots.txt comments and its `/llms.txt` ("not for bulk harvesting, crawling or
  archiving", "toplu veri çekme … için kullanılmaz"); `usage_rights` names where a
  restriction is stated.
* JavaScript pages (`verification.render`, `render` extra): a page whose text is written
  by scripts is recognised (an application shell) and, when Playwright and Chromium are
  installed, rendered in headless Chromium before it is judged; sampled pages that need
  it are rendered too. The browser sends the crawler's user agent, obeys robots.txt for
  every request for content and reaches the network only through a guard that refuses
  private and local addresses (redirects included); images, fonts, media and styles
  are not loaded, and each page has a request budget. The rendered page is archived with
  the page as served. `language` and `quality` say when text was rendered, when a
  rendered page's requests were refused, and when no browser was available. Install:
  `install.sh --render`, or the Docker build argument `EXTRAS=all,render`.
* Sites whose pages link to little are sampled from their sitemap: the missing sample
  pages are spread over the sitemap, in a wanted language where it says.
* Scanned PDFs are read with OCR (`verification.extraction.ocr`): when the programs
  `tesseract` and `pdftoppm` (Poppler) are installed with a model of the wanted
  languages (`tr` → `tur`), a few pages of a PDF without a text layer are drawn and read
  inside the extraction worker, under its limits, and the text of the other pages is
  extrapolated. A PDF counts as a scan when most of its pages have no text, so a scan
  with a cover sheet is read too. Their text is judged like any other, the `volume`
  verdict says how much was read by OCR and with what confidence, and language and quality evidence mark OCR
  samples. Without the programs, the verdicts say why the text was not read.
  `install.sh --ocr` and the Docker image (`OCR_MODELS`) install them.

* Sites and records (`verification.scope`): a dataset, an archived item or a page below
  a site is judged by its own content. The new `content` probe reads Internet Archive
  text files and Hugging Face configuration sizes per language (from the dataset viewer
  or the dataset card) and first rows. Samples of a record never include unrelated pages
  of the platform, and its volume never comes from the platform's sitemaps.
* `language` criterion: records are judged by their sizes per language, then by their
  content, then by their declared languages; a separately published part in a wanted
  language (`separable_parts`) passes. `volume` criterion: `languages` counts only the
  part of a record in those languages.
* Licences stated by uploaders on open platforms (`uploaded_by_users` in the licence
  probe: Internet Archive, Hugging Face) are capped in confidence and flagged for
  verification; `usage_rights` warns on low-confidence licences
  (`min_license_confidence`).
* Hugging Face discoverer: `min_languages`, `max_languages`, `exclude_modalities`,
  `exclude_tasks`; modality tags and dataset sizes (total and per configuration) are kept
  as claims.
* `verification.retry_errors_after`: sources that were temporarily unreachable are
  verified again after a day instead of after `reverify_after`.
* `http.api_user_agent`: API requests identify the software (`SourceDiscovery/x.y.z`)
  instead of the crawler (`SourceDiscoveryBot/x.y.z`); Zenodo and DOAJ refuse user
  agents containing "Bot". Robots.txt matching still uses `robots_agent`.
* Zenodo discoverer: an optional access token (`ZENODO_TOKEN`); `min_size_bytes` skips
  records of a few kilobytes (on Zenodo mostly placeholders and SEO spam — the Turkish
  Commons profile skips records under 100 KB); `rdm_format` (default) reads InvenioRDM's
  JSON, which lists every language and licence of a record — the legacy format gives
  only the first language, so 120 of 200 Turkish records looked monolingual and many
  looked English.
* `content` probe: Zenodo records are judged by their files. Text files (plain text,
  CSV, JSON Lines, XML, HTML …) give samples and the text volume; archives, documents
  and tables (Excel, Parquet, SPSS …) are reported by size but not opened; README,
  licence and citation files are not taken for content. A record none of whose files
  can hold text fails `volume` with "no text" (`details.no_text`); the Turkish Commons
  profile excludes it (a speech dataset of 5,070 WAV files ranked B).
* `page` probe: `record_apis` — when the page of a record on Zenodo, Hugging Face or the
  Internet Archive answers 401/403, the platform's API is asked for the record and
  `availability` passes if it is there.
* Licences: Zenodo's `mit-license` identifier, AGPL-3.0 and EUPL-1.2.
* One run per workspace: a run holds an advisory lock (`run.lock`); a second run on the
  same workspace — by hand while the timer's run is going — stops with a clear error
  instead of verifying the same sources twice.
* Turkish Commons profile: DOAJ discovery asks only for journals under licences that
  `usage_rights` accepts (`bibjson.license.type.exact`); 431 of the 488 journals that
  publish in Turkish use NC or ND licences.
* Discovery errors include the API's own error message.
* Licence statements are recognised without diacritics ("Creative Commons Atif",
  "Tum haklari saklidir"); undeclared windows-1254 / ISO-8859-9 Turkish pages are decoded
  correctly.
* The Turkish Commons profile lists mostly-Turkish Hugging Face datasets separately
  from multilingual ones, skips speech and image datasets, only takes Internet Archive
  items with a stated licence, and counts only the Turkish part of a record's volume.
* `volume` probe: when a site's sitemaps are missing or incomplete, the platform's own
  statistics are used (`platform_statistics`): the MediaWiki API's article count, with
  the average size of random articles (`platform_sample`), and the WordPress REST API's
  post and page counts, found through the landing page's `EditURI` and `api.w.org`
  links. The landing page no longer counts towards the average page size when other
  pages were sampled.
* Page samples of one site lose the lines that several pages repeat (menus, sidebars,
  cookie notices, footers) before language, quality, privacy and volume look at them.
* `license` criterion: `exceptions` (shared with `usage_rights`), with `applies_to` to
  replace only some outcomes. The Turkish Commons profile uses it to send official works
  (FSEK art. 31: laws, regulations, court decisions) behind an "all rights reserved"
  footer to legal review instead of excluding them.
* Turkish licence names "Atıf-BenzerPaylaşım" (CC BY-SA, as on Wikimedia sites) and
  "Türev Yasak" (ND) are recognised.

### Changed

* The `language` criterion wants the profile's `vars.languages` unless it lists its own
  `languages`. Before, the languages pages are read in (`vars.languages`) and those the
  criterion wanted were set apart: a profile that set only one read pages in Turkish and
  judged them by English, or the reverse. The built-in profiles no longer list `[en]`
  (without `vars.languages` they still want English), and `init` writes the languages
  once, in `vars`.

### Fixed

* A verification cut short could let in a source that was excluded. When the landing page
  did not load (a timeout, HTTP 5xx) or the browser could not show it, the criteria that
  need its text were unknown. So an "all rights reserved" licence became unknown, and an
  unknown licence only lowers the score: sozluk.gov.tr went from excluded to tier D when
  a render failed. Such criteria now keep their earlier verdict, for up to
  `verification.keep_verdicts_for` (90 days), in `rescore` too. The message says when the
  verdict was made and why it was not made again. A landing page the browser could not
  show (a timeout, a browser error) is a temporary failure: the source is verified again
  after `retry_errors_after`.
* An opt-out in robots.txt was missed while robots.txt was unavailable. `ai_optout`
  then found no refusal in the other signals, checked on nothing (the page is not
  fetched without robots.txt), and passed, so an opted-out source got in. When
  robots.txt or the landing page cannot be read, finding no refusal is now `unknown`, and
  a verification cut short keeps the earlier verdict. A pass that 0.1.0 gave this way is
  not kept: a pass made without robots.txt or the landing page saw no more. ai.txt,
  tdmrep.json and RSL files that could not be read (a timeout, HTTP 5xx) are listed as
  unavailable, no longer as checked.
* The private-network guard could be got round by DNS rebinding. It checked a name's
  addresses, and the HTTP client looked the name up again to connect, so a name could
  answer a public address first and then 169.254.169.254, the cloud metadata service.
  The client's direct connections now go to an address the guard checked; TLS still
  verifies the certificate for the name. The browser's connections already did.
* Any program on the machine could use the browser's guard proxy while the browser ran:
  it listened on 127.0.0.1 without credentials, and added those of the environment's
  proxy (`HTTPS_PROXY=http://user:password@…`) to whatever it forwarded. It now answers
  only the browser it was started for, with credentials made for each start.
* Hosts that `NO_PROXY` sends past the proxy were not checked for private addresses.
  Behind a proxy the guard leaves names to the proxy, which resolves them. But httpx
  connects to these hosts directly, at the address their name has locally, so a link to
  an internal host (`NO_PROXY=.corp.example`) was followed. They are now resolved and
  checked, as without a proxy.
* The browser could use a different proxy from the other requests. With both
  `HTTPS_PROXY` and `https_proxy` set, it used the first and httpx the second. It now
  reads them as httpx does: the lower-case name first, then `ALL_PROXY`. It also went
  through the proxy to hosts that `NO_PROXY` sends past it; it now connects to them
  directly, as httpx does.
* The Turkish Commons profile said an official work's licence was "behind a site-wide
  rights notice" also when no licence had been found, or the page not read.
* `clean --reports` deleted the whole `reports/` directory of the workspace, folders kept
  there by hand included, and ignored a `reporting.output_dir` elsewhere. It now deletes
  the directories reports made (named after a run, and `latest`) where they are written.
* A power loss or a forced reboot could leave a recorded artifact empty: its row was
  committed (SQLite syncs every commit) but its file not yet written to disk, and
  `evidence verify` then reported it damaged. A new artifact is now synced to disk, with
  its directory, before it is recorded.
* With `reporting.enabled: false`, `report` and `evaluate --report` wrote no report and
  said nothing about it. Reports asked for are now written; the setting, now documented,
  turns off those of `run` and `rescore`.
* Messages counted "1 days ago", "1 errors" and "1 sources"; a count of one now takes
  the singular, in verdicts and in the run summary.
* The README did not mention JavaScript pages, scanned PDFs (OCR), documents, archives or
  multilingual sites, nor that the built-in profiles want English text; the Turkish
  README also lacked the note that page bodies are deleted after 90 days.
* A page served at a sitemap's address was reported as an unparseable sitemap, as if the
  site's sitemap were broken. Resmî Gazete and Mevzuat answer `/sitemap.xml` with a page.
  It is now reported as "not a sitemap: an HTML page". A sitemap served as `text/html`
  is still read, because the page is recognised by its content.
* The stages after verification no longer need memory in proportion to the catalog. The
  catalog grows by up to 6,000 verified sources a month at the default 200 verifications
  a day, and each of these stages held every verified source at once, the report several
  times over. On a catalog of 6,027 verified sources, a run of classification,
  prioritisation and the report peaked at 2 GB, more than the service may use. It now
  peaks at 86 MB, and grows only by the ids of the sources:
  * Rescoring, classification and prioritisation read the sources a page at a time.
    Prioritisation saves each result as it is scored, then ranks the sources from their
    scores. A prioritizer that overrides `rank()` is still given every result at once.
  * A report holds the ids of its sources, and the reporters read the rows as they write
    them (`ReportRows`). The counts and label columns come from the catalog
    (`report.summary()`, `report.label_names()`).
  * Rows carried the data of each source's evidence. Only a JSON reporter with
    `include_evidence_data` writes that data. Rows now leave it out unless a reporter
    needs it (`Reporter.needs_evidence_data()`), and the evidence store leaves it unread
    (`EvidenceStore.latest_without_data()`).
  * The JSON report was built as one string. It is now written row by row.
  * `reporting.top` built every row and then dropped the ones past the limit. It now
    stops at the limit.
  * Each discovery added a provenance row for every source it found again, and reports
    list them all: after a year of daily runs, 365 per source and discoverer. A source
    now keeps its first and its latest discovery by each discoverer.
  * The `outlinks` discoverer, at each discovery, and `sources list` read every priority,
    each with a contribution per criterion: 108 MB for 6,027 sources. They now read the
    priorities they use (`Catalog.best_priorities()`).

  The labels, priorities, ranks and report files are the same as before, checked on
  catalogs of 287 and 6,027 sources. A report of 6,027 sources takes 20 s instead of
  13 s, because each reporter reads the rows again.
* Reports filled the disk as the catalog grew. Each run's JSON and JSON Lines reports list
  every source, about 50 KB each. With the 30 runs kept and the `latest` copy, 6,000
  sources took 10 GB, and a year of daily runs about 100 GB. Now the older runs' JSON and
  JSON Lines reports are compressed (`reporting.compress_older`, default true), to about
  7 KB per source. The `latest` copy links to the newest files instead of copying them.
  6,000 sources now take about 2 GB.
* A full disk ended a command with a Python traceback, as did a workspace database that
  cannot be written and an output directory that does not exist. It is now one line,
  such as `error: workspace database: database or disk is full`, with exit code 1; `-vv`
  shows the traceback. A run that could not record its end is marked as interrupted by
  the next run, whose warning no longer says that the process was killed.
* Times are now written with six decimals. Python leaves out a fraction of zero, and the
  databases compare times as text, where `12:00:00Z` came after `12:00:00.500000Z`. A
  source verified in the first millisecond of a second was therefore not due again later
  in that second. A record stored then also counted as newer than one stored later in
  the same second. This hit one time in a thousand, and made a test flaky.
* A run stopped by systemd (`systemctl stop`, or the 12-hour time limit) stayed
  "running" for ever. SIGTERM ended the process at once: the evidence the run had stored
  was never sealed, and the browser and the connections were not closed. In the Docker
  image, where the command is the container's first process, SIGTERM was ignored and
  `docker stop` killed the run 10 seconds later. SIGTERM now cancels the run as Ctrl-C
  does: it stops at its next wait, or at the end of the stage it is in, closes the
  browser and the connections, is recorded as interrupted, and the process then ends by
  the signal, as systemd expects (exit code 143 in a container). Failed and interrupted
  runs seal the evidence they stored; before, only completed runs did, so the records of
  the others were in no run manifest. A run killed outright (out of memory) is found by
  the next run, which seals its evidence and marks it interrupted. Closing the browser
  is limited to 10 seconds: a browser whose driver is gone never answered.
* The evidence store filled the disk. Every verification archives the pages, files and
  robots.txt it read, about 290 KB per source, and nothing was ever deleted: 21 GB a year
  at 200 sources a day, and 1.5 GB more of discovery responses. Now an artefact whose
  content was not stored again for `evidence.keep_artifacts_for` (90 days; 0 keeps all) is
  deleted after a run that discovers or verifies, unless the latest evidence of a source or
  a discovery in the catalog cites it. A daily run of 200 sources keeps about 5 GB of
  artefacts. Evidence records are never deleted: they keep the artefacts' digests, and the
  run manifests still verify. `evidence verify` counts pruned artefacts apart from
  problems, `evidence artifact` says when one was pruned, and storing the same content again
  restores it. `evidence prune` applies a lower limit right away.
* `evidence verify` and the evidence exports read records a page at a time. They used to
  read every record at once, and a year of 200 sources a day is about 2 GB of JSON. The
  weekly integrity check is the main user: on 60,000 records, its peak fell from 146 MB
  to 39 MB. The BagIt export no longer joins all records in memory, and the WARC export
  no longer keeps them in a list.
* A damaged evidence blob (a cut or damaged gzip stream) stopped `evidence verify` with a
  traceback at the first one. It is now reported as unreadable and the check goes on;
  reading such a blob raises an integrity error.
* In rule expressions, `*` multiplies numbers only. Strings and lists were refused, but a
  tuple was not: `(1,) * 1000000000` in a profile's rule took 8 GB.
* A source found under two spellings of its address (`http://` and `https://`, or a site
  with and without `www.`) became two sources, and was verified and reported twice. In the
  Turkish Commons catalog, 3 of the 84 websites had 4 extra entries this way. A new
  spelling now updates the source already stored. Duplicates already in a catalog stay;
  `sources remove` deletes one.
* A sitemap larger than 20 MB, compressed or not, or whose download was cut, was
  "unparseable": its XML does not end. It is now read as it is parsed, keeps its entries
  before the cut and is marked as cut short; no tree is built (a tree of a 20 MB sitemap
  took about 120 MB, now under 10 MB), and it is read in a thread, out of the event loop.
  A damaged gzip stream is an unparseable sitemap, not an error of the volume probe.
* Files in archives and compressed streams are read only as far as their sample needs.
  Up to 16 MB of decompressed text was converted whole for its first 40,000 characters,
  in the engine's event loop: 150 MB and 2 s for a text or XML file, 6 s for an HTML
  file, 20 s for a CSV file of 60,000 short rows (its cells were added up again for every
  row). The text is the same; a top-level JSON array gives a row per item, as JSON Lines
  do, where only its first 50 items were read.
* Markup without closing brackets is read in linear time. The tag pattern for XML, TEI
  and RDF files tried again at every `<` that no `>` followed, scanning to the end each
  time: a 600 KB file of `a < b` took half a minute and a few MB took hours, while the
  whole run waited (the event loop was blocked, so no time limit applied). archive.org
  text pages (`<pre>`) and Office documents had the same pattern.
* Large word-processing documents, spreadsheets and presentations are read a piece at a
  time. A part of one was read whole and copied several times over: a spreadsheet with
  30 MB of shared strings made the document worker use 340 MB; it now takes 45 MB, for
  the same text and count. An OpenDocument spreadsheet's rows, columns and cells were
  counted as sheets, and an empty deleted run in a Word document (`<w:delText/>`)
  removed the text up to the next deleted run.
* The service's memory limits fit what a run needs and the machine it runs on. The unit
  slowed a run down above 700 MB and ended it at 850 MB, while a 200-source run of the
  Turkish Commons profile peaked at about 700 MB with the default settings: it now
  allows 1.5 GB (2 GB at most). On a machine with less than 3 GB the install script
  lowers these limits to 60 % and 75 % of its memory, and on one with less than 2 GB it
  writes settings that do fewer things at once into the profile it creates (that run
  peaked at about 590 MB with them). A document worker ended by the kernel for want of
  memory no longer stops the run (`OOMPolicy=continue`; systemd's default stops the
  service).
* Memory: the responses shared within a run are kept in a bounded cache (`http.cache_mb`,
  48 MB, least recently used out first; a response over a quarter of it is not kept).
  Every response of a run was kept until its end, so memory grew with each source: a
  Turkish Commons run of 200 sources ended at 755 MB.
* robots.txt is fetched once per site and run; the `terms` probe fetched it again.
* Response time (`availability`) counts the HTTP exchanges only. It included the waits
  for robots.txt, the host's turn and retries: a fast site read "HTTP 200 in 6251 ms".
* A discoverer whose query, pattern or endpoint fails goes on with the others: an
  overloaded Common Crawl index (HTTP 504 for `*.gov.tr`) lost the five other patterns.
  After two failures in a row the rest is not queried; every failure is listed in the
  run's discovery errors (Common Crawl, OAI-PMH, SearXNG). An OAI-PMH endpoint that
  answers with an HTML page is an error, not a repository.
* Hugging Face datasets whose viewer gives no sample (viewer disabled, no configuration
  named on the page, a configuration without rows) are sampled from a data file of their
  repository (`content.hf_files`): one in a wanted language first; documentation,
  metadata files and other languages' files are left out, and the files of gated
  datasets are not requested; after a refused download (401/403) no other file of the
  dataset is tried. The viewer's reason for refusing is recorded. In a
  Turkish Commons run, 60 of 152 datasets had no content sample, so their quality was
  not judged.
* Records added by hand or evaluated directly, which no discoverer described, are
  described by their platform's API (Zenodo, Hugging Face, Internet Archive;
  `declared.record_apis`): the licence of a Zenodo record was "unknown".
* A probe that raises is logged as a warning naming the probe, the source and the error;
  it was logged at debug level only.
* `sources add` and `evaluate` refuse addresses that are not web addresses with a usage
  error: `mailto:someone@example.org` was added as `https://example.org/`, and
  `ftp://…` ended in a traceback.
* `run --source` with an unknown source and `run --discoverer` with an unknown or
  disabled discoverer are usage errors raised before the run starts. The first was
  recorded as a failed run (after discovery had run), the second silently ran nothing.
* A run that records no evidence (`rescore`, `report`) has no evidence root; it showed
  the root of an empty set (`e3b0c442…`).
* The headless browser is closed after a minute without a page to render
  (`verification.render.close_after`) and started again when one needs it. It stayed
  open until verification ended: in a live run, the one page rendered kept six browser
  processes (about 250 MB) alive for the remaining twelve minutes.
* Less memory while documents are read. A document went to the extraction worker as one
  payload, which was buffered once more when the pipe was full (77 MB more in the engine
  for a 40 MB document); it now goes in pieces. A file read whole that is larger than
  8 MB is downloaded and parsed while holding one of `verification.extraction.concurrency`
  slots, so the engine holds that many large documents at most. And the extraction
  worker is the first process the kernel ends when memory runs out, not the engine.
* A source over its time limit (`verification.source_timeout`) no longer leaves its
  probes running: they are cancelled with it. They went on fetching and extracting after
  the source was marked as timed out, beyond `verification.concurrency`.
* A cancelled document extraction (a source over its time limit) no longer leaves its
  worker process running: the worker and the programs it started are killed together.
* Temporary failures (timeouts, connection errors, 429 and 5xx answers, an unavailable
  robots.txt) no longer fail and exclude a source: `availability` and `robots` report
  them as `unknown` and the source is verified again later. An unreachable robots.txt
  is still treated as complete disallow: nothing is crawled.
* Payment card detection no longer matches digit runs inside dates, phone numbers,
  coordinates or identifiers: issuer prefixes and consistent grouping are required.
* Zenodo discoverer: anonymous requests use the maximum page size Zenodo allows (25);
  larger pages were refused with HTTP 400.
* Hugging Face discoverer: repository sizes are requested (`expand[]=mainSize`), so
  datasets whose viewer and card give no size still have a volume.
* The discovery budget (`discovery.max_candidates`) is no longer used up by the first
  discoverers: `discovery.reserve_share` (half by default) is kept for the discoverers
  that have not run yet. In a Turkish Commons run the two Hugging Face discoverers took
  all 1,000 places and DOAJ, the Internet Archive and Wikidata found nothing.
* News sitemaps and sitemaps listing fewer than `min_sitemap_urls` pages no longer make a
  site "too small": the volume is reported as unknown ("at least …").
* Language detection ignores lists of names in many languages and scripts (a wiki's
  main page, a dictionary's list of languages), which made Turkish Wiktionary read as
  Crimean Tatar; on pages that mix languages (a dictionary entry with a translation
  table), a language found on less than a fifth of the lines no longer wins over one
  found on two fifths.
* `quality`: the link-text ratio is measured on the main content, not on navigation and
  language lists, which failed every encyclopaedia article.
* Page samples no longer include language switches, search and special pages, wiki
  namespaces and their subpages (`Özel:`, `Special:`, `Kategori:` …) or edit links, nor the same page
  twice after redirects; cookies last for one request and its redirects only, so a
  language cookie no longer turns the following pages into another language.
* A Creative Commons name followed by an element the engine does not know
  ("Atıf-Bilinmeyen") is no longer read as the elements before it.
* Licence statements of another family only conflict with the primary licence when
  they are about as strong or more restrictive: a copyright policy page that also names
  CC0 or CC BY no longer turns a CC BY-SA site into a warning.
* `access` probe: newsletter and channel invitations ("bültene abone olun") and "read
  more" links are no longer taken for a paywall.
* Placeholder pages: a maintenance notice ("Sitemiz bakımdadır", "under maintenance",
  "coming soon") makes `availability` unknown and the source is verified again after
  `retry_errors_after` (`on_maintenance`); a parked domain fails it (`on_parked`).
  Such pages were judged like the site itself.
* Page titles no longer include the `<title>` elements of SVG icons.
* Zenodo records were all excluded: Zenodo answers 403 to user agents containing "Bot",
  on its pages and its robots.txt, so `availability` failed. They are now verified
  through the REST API (see `record_apis`).
* Record volume no longer counts binary files as text: a Zenodo record with a 3.4 GB
  archive was "estimated 3,458,340,317 text bytes". Text files too small next to large
  unopened archives give "at least …" instead of "too small".
* `language`: a multilingual record whose content sample (the start of a file) is in
  another language is judged by its declared languages, at most `warn`, instead of
  failing on the sample.
* `robots`: a robots.txt that answers 401/403 is reported as refused, not missing.
* Records: a single home or language path segment (`/tr`, `/en-us`, `/index.php`,
  `/anasayfa`) is the site itself, not a record below it.

* `language` criterion: catalogue records (datasets, archive items, collections,
  documents, repositories) are judged by the languages declared in their catalogue
  metadata instead of the language of the hosting platform's page text, which made, for
  example, Turkish datasets on Hugging Face and Turkish items on the Internet Archive
  fail. The `declared_only_kinds` parameter is replaced by `catalog_kinds`; the new
  `declared_match` parameter chooses between `any` and `majority`.

## [0.1.0] — 2026-12-24

First public version.

### Added

* Independent layers — discovery, verification (probes and criteria), evidence storage,
  classification, prioritisation and reporting — connected only through the workspace.
* Plugin system with seven plugin kinds, entry points, profile-local modules and
  `module:Class` references; 51 built-in plugins.
* Profiles in YAML with inheritance, list merging by id, `remove`/`key+` operators,
  environment variables and command-line overrides; built-in `default`, `open-data`
  and `ai-training` profiles and a JSON Schema.
* Discoverers: seed lists, Common Crawl index, Wikidata, CKAN, Zenodo, Hugging Face,
  DOAJ, Internet Archive, OAI-PMH, SearXNG, generic JSON APIs, outlinks of good sources.
* Probes for pages, robots.txt (RFC 9309), metadata, declared claims, licences, language,
  text quality, volume, access methods, personal data, terms of use, TDMRep, ai.txt, RSL
  and the Wayback Machine.
* Criteria for availability, robots.txt, AI opt-out (AI crawler blocks,
  `__usage_ai-training`, IETF aipref `Content-Usage`, Cloudflare `Content-Signal`,
  TDMRep, RSL, `noai`, ai.txt, terms), licence, usage rights per purpose, language,
  quality, volume, privacy, access, freshness, domain lists and custom rules.
* Safe rule language with three-valued logic, structured conditions, `applies_when`,
  rule-based labels and score adjustments.
* Weighted prioritiser with confidence handling, gates, adjustments, tiers and full
  score explanations.
* Content-addressed, digest-protected evidence store with sealed run roots,
  `evidence verify`, and JSONL, BagIt and WARC exports.
* `rescore`: re-judge stored evidence after changing criteria, rules or weights, offline.
* Reports in JSON, JSON Lines, CSV, Markdown and HTML.
* Polite, hardened HTTP fetching: robots.txt, per-host rate limits, `Crawl-delay`,
  `Retry-After`, size caps, private-network and redirect guards.
* CLI (`source-discovery`, `sdisc`), Docker image, systemd units and install script for
  Oracle Cloud Always Free VMs (ARM64 and x86-64).
* Example profile for The Turkish Commons and an example plugin package.

[Unreleased]: https://github.com/The-Turkish-Commons/source-discovery/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/The-Turkish-Commons/source-discovery/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/The-Turkish-Commons/source-discovery/releases/tag/v0.1.0
