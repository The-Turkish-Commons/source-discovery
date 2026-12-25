# Command-line reference

The command is `source-discovery`; `sdisc` is a short alias. Every command accepts
`-h/--help`.

```
sdisc [GLOBAL OPTIONS] COMMAND [ARGS]
```

## Global options

| Option | Environment | Meaning |
|---|---|---|
| `-p, --profile NAME\|PATH` | `SD_PROFILE` | profile to use (default: built-in `default`) |
| `-w, --workspace DIR` | `SD_WORKSPACE` | workspace directory (default: profile `workspace`, then `./sd-workspace`) |
| `--set KEY=VALUE` | | override a profile value; repeatable; values are YAML ([configuration.md](configuration.md#overrides-from-the-command-line)) |
| `-v` / `-vv` | | info / debug logging |
| `-q, --quiet` | | errors only |
| `--version` | | print the version |

Exit codes: `0` success, `1` runtime failure (e.g. integrity problems, failed run, a full
disk), `2` configuration or usage errors (invalid profile, unknown plugin, bad rule),
`130` stopped with Ctrl-C. A command stopped with SIGTERM (`systemctl stop`, or the
service's time limit) prints `terminated` and ends by the signal (`143` in a shell). A
run stopped either way is recorded as `interrupted`, and the evidence it stored is
sealed.

## Pipeline

| Command | Does |
|---|---|
| `run` | discover → verify → classify → prioritize → report |
| `discover` | run the discoverers and add new candidates to the catalog |
| `verify` | collect evidence and evaluate criteria for sources due for verification |
| `rescore` | re-evaluate criteria on **stored** evidence (no network), then classify, prioritise and report |
| `classify` | label verified sources |
| `prioritize` | score, rank and tier verified sources |
| `report` | write reports for the current catalog state |
| `evaluate URL…` | add the URLs and run verify → classify → prioritize for them now, printing results |

`run` options:

| Option | Meaning |
|---|---|
| `--stages a,b,…` | subset of `discover, verify, rescore, classify, prioritize, report` |
| `--limit N` | maximum new candidates and sources to verify |
| `--source REF` | only these sources (repeatable; id, id prefix or URL) |
| `--discoverer ID` | only these discoverer instances (repeatable) |
| `--reverify` | verify again even if verified within `verification.reverify_after` |
| `--top N` | only report the N best sources |
| `--iterations N` | repeat the whole pipeline, e.g. to follow outlinks of new sources |
| `--json` | print the run record as JSON |

`discover` takes `--discoverer`, `--limit`, `--json`; `verify` takes `--source`,
`--limit`, `--reverify`, `--json`; `rescore` takes `--source`, `--report/--no-report`,
`--top`, `--json`; `classify` and `prioritize` take `--json`; `report` takes `--top`,
`--json`; `evaluate` takes `--kind`, `--report/--no-report` and `--json`.

Examples:

```bash
sdisc -p examples/profiles/turkish-commons run --limit 50
sdisc -p my.yaml run --stages discover --discoverer commoncrawl_tr
sdisc -p my.yaml verify --source https://example.org/ --reverify
sdisc -p my.yaml --set verification.criteria.license.params.on_unknown=fail rescore
sdisc -p ai-training evaluate https://example.org/ https://example.net/ --json
```

## Sources

| Command | Does |
|---|---|
| `sources list [--status S] [--order priority\|newest\|oldest\|uri] [--limit N] [--json]` | list catalog sources, best first |
| `sources show REF [--json]` | results, labels, priority explanation, evidence index and provenance of a source |
| `sources add URL… [--kind K] [--title T] [--unit keep\|site\|page]` | add sources manually |
| `sources remove REF…` | remove sources from the catalog (their evidence records are kept; their artefacts go after `evidence.keep_artifacts_for`) |

## Evidence

| Command | Does |
|---|---|
| `evidence show REF [--kind K] [--history]` | an evidence record by id, or the latest evidence of a source, as JSON |
| `evidence artifact SHA256 [-o FILE]` | print or save an archived artefact (hash-checked) |
| `evidence verify [--run ID] [--json]` | check record digests, artefact hashes and run roots; exit 1 on problems |
| `evidence prune [--older-than 30d] [--yes] [--json]` | delete the artefacts not stored again for that long (default `evidence.keep_artifacts_for`) that no current evidence or discovery cites; records are kept ([retention](evidence.md#retention)) |
| `evidence export --format jsonl\|bagit\|warc -o PATH [--run ID]` | export evidence ([evidence.md](evidence.md#exports)) |

## Runs

| Command | Does |
|---|---|
| `runs list [--limit N] [--json]` | recent runs with status (`completed`, `failed`, `interrupted`, or `running`), profile and counts |
| `runs show RUN_ID` | full run record (stats, profile digest, evidence root) as JSON |

## Configuration and plugins

| Command | Does |
|---|---|
| `config validate` | load the profile, instantiate every enabled plugin and rule and check that the workspace is writable, without writing to it; exit 2 on problems |
| `config show [--format yaml\|json]` | the effective profile after inheritance, overrides and `${ENV}` expansion |
| `config schema` | JSON Schema of profile files |
| `profiles list` | profiles on the search path |
| `plugins list [--kind K] [--json]` | available plugins: built-in, installed and profile-local |
| `plugins describe NAME [--kind K]` | description and parameter schema of a plugin |
| `rules test EXPR [--source REF]` | evaluate an expression or structured condition, optionally against a source's stored data |
| `init [DIR] [--extends PROFILE] [--name NAME]` | create `profile.yaml`, `seeds.txt` and `.gitignore` |

## Maintenance

| Command | Does |
|---|---|
| `clean --reports [--yes]` | delete the report directories that reports made where they are written (`reporting.output_dir`): those named after a run, and `latest`; anything else there, the catalog and the evidence are never touched |
| `version` | version, Python version and architecture |

## Using it from Python

```python
import asyncio
from source_discovery.config.loader import load_profile
from source_discovery.pipeline import Pipeline

loaded = load_profile("ai-training", overrides=["verification.max_sources=20"])
with Pipeline(loaded, workspace="sd-workspace") as pipeline:
    pipeline.add_sources(["https://example.org/"])
    result = asyncio.run(pipeline.run(["verify", "classify", "prioritize", "report"]))
    print(result.run.id, result.stats)
```
