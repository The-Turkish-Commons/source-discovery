# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed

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

[Unreleased]: https://github.com/The-Turkish-Commons/source-discovery/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/The-Turkish-Commons/source-discovery/releases/tag/v0.1.0
