# Contributing to Source Discovery

Thank you for helping! Bug reports, profiles, plugins, documentation and translations
are all welcome.

## Ground rules

* **No hard-coded use cases.** The engine must stay general-purpose: anything specific
  to a project, language, country or purpose belongs in a profile, a knowledge file or a
  plugin parameter — never in the core.
* **Zero cost.** No dependency on paid APIs, API keys or hosted services. New
  dependencies must be open source, available as wheels for Linux x86-64 and ARM64, and
  light enough for a 1 GB VM. Prefer optional extras for heavy libraries.
* **Evidence first.** Probes record observations (with artefacts); criteria are pure
  functions of evidence and cite it. Return `unknown` instead of guessing.
* **Politeness and safety.** All network access goes through the fetcher (robots.txt,
  rate limits, size caps, private-network guard). Never store raw personal data.
* Findings are evidence for human review, not legal advice; keep wording neutral.

## Development setup

```bash
git clone https://github.com/The-Turkish-Commons/source-discovery.git
cd source-discovery
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev,all]"
```

## Checks

Run before opening a pull request (CI runs the same on Python 3.10–3.14, x86-64 and ARM64):

```bash
ruff check src tests scripts examples
ruff format src tests scripts examples
mypy
pytest
python scripts/gen_plugin_reference.py   # after changing a built-in plugin or its parameters
```

Tests never touch the internet: `tests/mockweb.py` simulates sites (licences, robots.txt
variants, opt-out signals, sitemaps, APIs) through `httpx.MockTransport`. Add a site or a
handler there when you need a new scenario. Documentation examples are tested too
(`tests/test_docs.py`): YAML snippets in the docs must be valid profiles or plugin lists.

## Pull requests

* One topic per pull request, with tests and documentation for behaviour changes.
* Update `CHANGELOG.md` under *Unreleased*.
* New built-in plugins need: a parameter model with descriptions, tests for normal,
  missing-evidence and edge cases, an entry in `pyproject.toml` entry points and in
  `source_discovery/plugins/__init__.py`, and a regenerated `docs/plugin-reference.md`.
* Knowledge data (licences, AI agents, stop words) must come from sources whose licence
  allows redistribution under Apache-2.0; credit them in `NOTICE`.

## Licence

By contributing you agree that your contributions are licensed under the Apache
License 2.0 (see section 5 of the [LICENSE](LICENSE)).

Please follow the [Code of Conduct](CODE_OF_CONDUCT.md) and report vulnerabilities as
described in [SECURITY.md](SECURITY.md).
