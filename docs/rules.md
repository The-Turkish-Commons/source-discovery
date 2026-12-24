# Rules

Rules let a profile express its own logic without Python. They are used in four places:

| Where | Key | Decides |
|---|---|---|
| `rule` criterion | `fail_when`, `warn_when`, `pass_when`, `score` | a criterion result |
| any criterion | `applies_when` | whether the criterion is evaluated (else `skipped`) |
| `usage_rights` criterion | `exceptions[].when` | overrides for special cases |
| `rules` classifier | `rules[].when`, `value_expr` | labels |
| `weighted` prioritiser | `adjustments[].when` | score multipliers, offsets, exclusions |

A rule is either an **expression** (a string) or a **structured condition** (YAML).

## Expressions

Expressions use Python syntax but are evaluated by a small interpreter that only knows
literals, names from the context, attribute and index access, comparisons, boolean and
arithmetic operators, `x if cond else y`, simple comprehensions and the functions listed
below. There are no imports, assignments, lambdas or access to Python internals, and
expression length, regular expression length and iterations are limited, so rules from a
shared profile cannot run code.

```python
criteria.license.passed and default(evidence.language.shares.tr, 0) >= 0.6
source.tld == 'tr' or host_in(source.host, ['ktb.gov.tr', 'kultur.gov.tr'])
len(evidence.robots.ai_agents.blocked) > 5
any(c.status == 'fail' for c in [criteria.robots, criteria.ai_optout])
evidence.volume.estimated_text_bytes / 1e9 if exists(evidence.volume.estimated_text_bytes) else 0
```

### Context

| Name | Content | Available in |
|---|---|---|
| `source` | `id`, `uri`, `kind`, `host`, `registrable_domain`, `tld`, `scheme`, `path`, `is_site_root`, `title`, `description`, `metadata`, `claims` (per discoverer), `discoverers`, `status`, `priority_hint`, `first_seen`, `last_verified` | everywhere |
| `evidence` | the latest evidence data by kind, e.g. `evidence.license.primary.family`, `evidence.language.shares.tr`; each kind also has `meta` (`id`, `confidence`, `method`, `retrieved_at`, `subject`, `error`) | verification, classification |
| `criteria` | results by criterion id: `status`, `score`, `confidence`, `message`, `details`, `passed`, `failed` | verification (results of criteria evaluated earlier — dependencies are ordered automatically), classification, prioritisation |
| `labels` | labels by name, e.g. `labels.domain_category` | classification (labels of earlier classifiers), prioritisation |
| `vars` | the profile's `vars` section | everywhere |
| `now`, `today` | current UTC time (ISO 8601) and date | everywhere |

Using a name that a layer cannot provide is a configuration error (for example
`labels` in a criterion, which runs before classification). The structure of each
evidence kind is visible with `sdisc evidence show URL --kind license`, and in
`sources.jsonl` reports.

### Three-valued logic

Evidence can be missing: a probe failed, a site has no robots.txt, a field does not exist.
Instead of guessing, rules use three values: `true`, `false` and **`unknown`**.

* Reading a missing key gives *missing*; comparing *missing* with anything gives
  `unknown` (`evidence.license.primary.family == 'permissive'` is `unknown` when no licence
  evidence exists).
* `and`, `or` and `not` follow Kleene logic: `false and unknown` is `false`,
  `true or unknown` is `true`, `true and unknown` is `unknown`, `not unknown` is
  `unknown`.
* Where a decision is needed, the consumer says what `unknown` means: the `rule`
  criterion returns `on_unknown` (and never lets a later `pass_when` win over an
  undecided `fail_when`), `applies_when` skips the criterion, classifier rules and
  prioritiser adjustments do not apply.
* Use `exists(x)`, `default(x, fallback)` or `coalesce(a, b, …)` to handle missing data
  explicitly: `evidence.language.shares` only lists detected languages, so
  `default(evidence.language.shares.tr, 0) >= 0.6` treats an undetected language (and
  missing language evidence) as a share of 0, while `evidence.language.shares.tr >= 0.6`
  is `unknown` in that case.
* `a if cond else b` is missing when `cond` is `unknown`; a comprehension filter skips
  undecidable items.

### Functions

| Function | Result |
|---|---|
| `exists(x)` | `true` unless `x` is missing or null |
| `default(x, fallback)` | `x`, or `fallback` when missing / null |
| `coalesce(a, b, …)` | first value that is not missing / null |
| `get(obj, 'a.b.c', fallback)` | nested lookup with a fallback |
| `any(xs)`, `all(xs)` | three-valued any / all |
| `count(xs)`, `count(xs, item)` | number of true items, or of items equal to `item` |
| `len(x)`, `sum(xs)`, `min(…)`, `max(…)` | as in Python, ignoring non-numbers; missing when empty |
| `unique(xs)`, `keys(d)`, `values(d)` | collections |
| `matches(text, regex, ignore_case=True)` | regular expression search |
| `contains(container, item)` | membership; `unknown` if either side is missing |
| `startswith(s, prefix)`, `endswith(s, suffix)` | prefix may be a list |
| `host_in(host, patterns)` | host suffix match (`gov.tr` matches `x.gov.tr`, `=host` is exact) |
| `clamp(x, low=0, high=1)` | bound a number |
| `lower`, `upper`, `strip`, `str`, `int`, `float`, `abs`, `round`, `log`, `log10`, `sqrt` | conversions and maths (missing in, missing out) |

String methods (`lower`, `split`, `replace`, `startswith` …) and `get`/`keys`/`values`/
`items` on mappings may also be called as methods: `source.host.endswith('.tr')`.

Constants: `true`/`false`/`null` (and Python's `True`/`False`/`None`).

## Structured conditions

The same logic as YAML, convenient for generated profiles:

```yaml
when:
  all:
    - {field: source.tld, op: eq, value: tr}
    - any:
        - {field: criteria.license.status, op: in, value: [pass, warn]}
        - {field: evidence.declared.license_ids, op: truthy}
    - not: {field: source.host, op: host_in, value: [blogspot.com]}
    - expr: "default(evidence.language.shares.tr, 0) >= 0.5"
```

Operators: `eq`/`==`, `ne`/`!=`, `lt`/`<`, `le`/`<=`, `gt`/`>`, `ge`/`>=`, `in`, `not_in`,
`contains`, `matches`, `startswith`, `endswith`, `host_in`, `exists`, `missing`, `truthy`.
`all`, `any`, `not` and `expr` nest freely. A structured condition compiles to an
expression with the same three-valued semantics.

## Examples

### A rule criterion

```yaml
verification:
  criteria:
    - id: turkish_public_body
      plugin: rule
      description: Publisher is a Turkish public body.
      params:
        pass_when: "host_in(source.host, ['gov.tr', 'bel.tr', 'edu.tr', 'k12.tr', 'tsk.tr'])"
        # no fail_when / warn_when: sources that do not match fail
        messages:
          pass: Turkish public sector domain
          fail: not a Turkish public sector domain
```

### Bands and a score from an expression

Conditions are tried in the order `fail_when`, `warn_when`, `pass_when`, so bands are
written from the most restrictive end:

```yaml
    - id: tr_share
      plugin: rule
      params:
        fail_when: "default(evidence.language.shares.tr, 0) < 0.3"
        warn_when: "default(evidence.language.shares.tr, 0) < 0.8"
        # neither holds → pass (automatic default)
        score: "clamp(default(evidence.language.shares.tr, 0) / 0.8)"
        messages: {fail: "little Turkish text", warn: "partly Turkish"}
```

### Conditional criteria

```yaml
    - id: volume
      applies_when: "source.kind in ['website', 'collection']"
    - id: quality
      applies_when: "not matches(source.path, '[.](csv|json|xml)$')"
```

`applies_when` may use `source`, `evidence`, `criteria` and `vars`, but not `labels`:
classification runs after verification.

### Labels

```yaml
classification:
  classifiers:
    - id: sector
      plugin: rules
      params:
        mode: first                 # first matching rule per label wins
        rules:
          - {label: sector, value: kamu, when: "host_in(source.host, ['gov.tr', 'bel.tr'])"}
          - {label: sector, value: akademik, when: "host_in(source.host, ['edu.tr'])"}
          - {label: sector, value: diğer}
          - label: size_class
            value_expr: "'large' if default(evidence.volume.estimated_pages, 0) > 10000 else 'small'"
```

### Score adjustments

```yaml
prioritization:
  prioritizer:
    params:
      adjustments:
        - when: "labels.sector == 'kamu' and criteria.license.passed"
          multiply: 1.15
          reason: openly licensed public sector source
        - when: "criteria.privacy.status == 'warn'"
          add: -5
```

## Testing rules

```bash
sdisc rules test "host_in('www.ibb.gov.tr', ['gov.tr'])"                    # true
sdisc rules test "evidence.license.primary.id" --source https://example.org/  # against stored evidence
sdisc rules test '{all: [{field: source.tld, op: eq, value: tr}]}' --source https://example.org/
```

`rules test` prints the value as JSON, or `UNKNOWN`. `config validate` compiles every
rule of a profile and reports syntax errors, unknown functions and names a layer cannot
use.
