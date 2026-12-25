# Evidence

Every judgement Source Discovery makes can be traced back to stored observations. This
document describes how evidence is modelled, stored, protected and exported.

## Model

A probe produces an **evidence record**:

| Field | Meaning |
|---|---|
| `id` | first 32 hex characters of `digest` |
| `digest` | SHA-256 of the record's canonical JSON (sorted keys, UTF-8, no insignificant whitespace), excluding `id` and `digest` |
| `kind` | what was observed (`page`, `robots`, `license`, …) |
| `source_id`, `subject` | the source, and the URL or identifier the observation is about |
| `data` | the observation (JSON) |
| `artifacts` | raw bytes the observation was derived from: `sha256`, `size`, `media_type`, `url` |
| `method` | `observation`, `derived`, `claim`, `heuristic` or `error` |
| `confidence` | 0–1 |
| `derived_from` | ids of evidence this record was computed from |
| `probe`, `probe_version` | the probe instance and plugin version that produced it |
| `run_id`, `retrieved_at` | when it was collected |

Probes that quote text (licence statements, terms of use) store **excerpts** that point
into an artefact by SHA-256, so a reviewer can open the exact archived bytes the quote
came from:

```json
{"id": "CC-BY-4.0", "method": "footer", "confidence": 0.7,
 "excerpt": {"artifact": "3f5a9c…", "excerpt": "… © 2026 Open Library. Content is licensed under CC BY 4.0 …"}}
```

A probe that fails records evidence with `method: error` and the error message, so "the
licence could not be determined because the page timed out" is distinguishable from
"no licence was found".

A **criterion result** (`status`, `score`, `confidence`, `message`, `details`) lists the
ids of the evidence it relied on. Results, labels and priorities live in the catalog;
evidence lives in the evidence store and is never modified.

## Storage

The built-in `local` store keeps everything below `<workspace>/evidence/`:

```
evidence/
  evidence.sqlite              # evidence records (JSON), indexed by source, kind and run
  blobs/sha256/3f/5a/3f5a…gz   # artefacts, gzip-compressed, addressed by the SHA-256 of the raw bytes
```

* Artefacts are content-addressed: the same robots.txt or licence page fetched twice is
  stored once.
* Evidence is append-only. Re-verifying a source adds new records; `evidence show URL
  --history` lists previous versions, and criteria always use the latest record of each
  kind. Artefacts that only older records cite are deleted after a while
  ([retention](#retention)).
* `verify_on_read` (default on) re-hashes artefacts when they are read.
* `verification.store_bodies: false` keeps evidence records but no page bodies;
  `verification.max_artifact_bytes` caps the size of archived bodies.

## Integrity

When a run ends, the digests of all evidence it produced are **sealed** into a manifest
root: the SHA-256 of the sorted, newline-separated digests. The root is stored with the
run (`runs show RUN_ID`) and printed in reports. A run that failed or was stopped seals
what it stored all the same. A run whose process was killed outright (out of memory, or
not stopped in time) cannot: the next run seals its evidence and marks it `interrupted`.

```bash
sdisc evidence verify              # all evidence, artefacts and sealed runs
sdisc evidence verify --run RUN_ID
```

`evidence verify` recomputes every record digest, checks that ids match digests,
re-hashes every referenced artefact (including excerpt references) and recomputes the
manifest roots. Any modified, missing or added record is reported and the command exits
with status 1. Publishing the root of a run lets third parties check that an exported
evidence set is complete and unaltered.

## Exports

```bash
sdisc evidence export --format jsonl -o evidence.jsonl       # one record per line
sdisc evidence export --format bagit -o evidence-bag/        # BagIt (RFC 8493) with artefacts
sdisc evidence export --format warc  -o evidence.warc.gz     # WARC 1.1
sdisc evidence export --format bagit -o run-bag/ --run RUN_ID
```

* **JSON Lines** — evidence records only.
* **BagIt** — `data/evidence.jsonl`, `data/artifacts/<sha256>` and `data/index.json`
  (sealed run roots), with `manifest-sha256.txt`, `tagmanifest-sha256.txt` and
  `bag-info.txt`. Bags can be validated with any BagIt tool, e.g. `bagit.py --validate`.
* **WARC** — a `warcinfo` record, artefacts as `resource` records (original URL as
  `WARC-Target-URI`, `WARC-Block-Digest`) and evidence records as `metadata` records
  with `WARC-Refers-To` pointing at the artefact they describe. Readable with standard
  WARC tools such as `warcio`.

`sdisc evidence artifact SHA256 -o file` extracts one artefact (verified against its
hash).

## Retention

Evidence records are never deleted; raw artefacts are. After a run that discovers or
verifies, an artefact whose content was not stored again for `evidence.keep_artifacts_for`
(90 days by default) is deleted, unless the latest evidence of a source in the catalog (of
any kind) or a discovery in the catalog cites it. An unchanged page is stored again at each
verification, so it stays; the pages, files and API responses that were replaced go once
they are 90 days old, and so do those of a source removed with `sources remove`. At 200
sources a day the artefacts grew by about 21 GB a year; with the default they stay at about
5 GB. The artefact's row is kept and marked as pruned:

* `evidence verify` counts pruned artefacts apart (`artifacts: 1041 (and 195 pruned)`);
  they are not problems. Records and run manifests verify as before: the manifests cover
  the records, which keep the artefacts' digests.
* `evidence artifact SHA256` says when an artefact was pruned; exports leave it out.
* The same content stored again (a page back as it was) restores the artefact.
* `sdisc evidence prune [--older-than 30d]` applies a lower limit right away;
  `keep_artifacts_for: 0` keeps every artefact.

## Personal data

Archived pages may contain personal data. The privacy probe never stores raw matches,
only counts and masked examples, but page bodies are stored as fetched. If you do not
need them, set `verification.store_bodies: false`. Otherwise restrict access to the
workspace and shorten `evidence.keep_artifacts_for` if 90 days is too long: page bodies go
that long after they were last stored, unless they are the latest evidence of a source.
Evidence records are kept, because the run manifests cover them; delete workspaces you no
longer need.
