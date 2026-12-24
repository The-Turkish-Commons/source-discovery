# sd-readability — an example plugin package

A small, complete, installable plugin package for
[Source Discovery](../../../README.md). Copy it as the starting point of your own
plugins. It adds three plugins:

| Kind | Name | Does |
|---|---|---|
| probe | `readability` | computes a readability score of the sampled text: Flesch Reading Ease for English, the Ateşman formula for Turkish (0–100, higher is easier). It reuses the evidence of the built-in `language` probe and the shared page samples, so it makes no extra requests. |
| criterion | `readability` | `pass` at or above `pass_score` (50), `fail` below `fail_score` (30), `warn` in between; `unknown` when there is too little text or no formula for the language |
| reporter | `url_list` | writes `urls.txt` with the URLs of the ranked sources, best first, optionally only some tiers |

## Use it

Install it next to Source Discovery; the entry points in
[`pyproject.toml`](pyproject.toml) make the plugins available to every profile:

```bash
pip install -e examples/plugins/sd-readability
source-discovery plugins list --kind criterion     # shows "readability"
```

or, without installing, load the module from a profile:

```yaml
plugins:
  paths: [examples/plugins/sd-readability/src]   # relative to the working directory
  modules: [sd_readability]                      # calls sd_readability.register_plugins()
```

Then enable the plugins in a profile:

```yaml
verification:
  criteria:
    - id: readability
      params:
        pass_score: 60
        fail_score: 40

prioritization:
  prioritizer:
    params:
      weights:
        readability: 1

reporting:
  reporters:
    - id: url_list
      params:
        tiers: [A, B]
```

The probe is created on demand because the criterion lists `readability` in its
`requires`; to change its parameters, add it to `verification.probes`:

```yaml
verification:
  probes:
    - id: readability
      params:
        min_words: 200
        formulas: {en: flesch, tr: atesman}
        default_formula: flesch     # for other languages (unsuitable for most)
```

## What it shows

* **Parameter models** — each plugin declares its parameters as a pydantic model; the
  profile is validated against it before anything runs, and the descriptions appear in
  `plugins describe`.
* **Probe dependencies** — `ctx.require("language")` collects (or reuses) another
  probe's evidence, and the new evidence records it in `derived_from`.
* **Shared samples** — `ctx.samples()` returns the pages already fetched for the source,
  each with the id of its stored artefact.
* **Pure criteria** — the criterion only reads evidence, cites it, and returns
  `unknown` with a reason when it cannot decide.
* **Re-scoring** — because the measurement is stored as evidence, changing
  `pass_score` and running `source-discovery rescore` re-judges every source without
  fetching anything.
* **Two ways of registering plugins** — entry points for installed packages,
  `register_plugins()` for modules listed in a profile.

## Develop

```bash
pip install -e ".[test]"   # in this directory, with source-discovery installed
pytest
```

The tests use the same helpers as the core test suite: no network access is needed.

## Licence

Apache-2.0, like Source Discovery.
