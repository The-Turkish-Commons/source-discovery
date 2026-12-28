# Commit history rewrite of 2026-12-28

On 2026-12-28 the messages of the commits on `main` from #29 onwards were rewritten to remove
tool attribution lines (co-author trailers and session links). Only the messages changed: every
rewritten commit has the same tree, author, committer and dates as the commit it replaces. Because
each commit names its parent, the identifiers of all later commits changed too. The tags `v0.1.0`
and `v0.2.0` point to earlier commits and did not change.

Old identifiers still appear in merged pull requests and in release records made before the
rewrite. This table maps each of them to its commit on `main` now.

| Old commit | New commit | Subject |
|---|---|---|
| `3b9a7ec667cd` | `3349b7339d15` | Collect sources until enough meet every condition of a profile (#29) |
| `a589ffd2b69c` | `460c65106d77` | Read Hugging Face dataset cards written by hand without stopping the listing (#30) |
| `af28081bca30` | `e3da3cca7121` | Recognise licences that cover a compilation and not the texts in it (#31) |
| `a7a52465af0a` | `ba23eaff41ec` | Find sites through the rows of web corpora that keep their addresses (#32) |
| `ce8a861c090d` | `9712dc703216` | Keep a corpus search that leaves a few searches undone, and report its progress (#33) |
| `faf5a2e82c76` | `8248efddaf9c` | Ask a failed corpus search again for real, and wait when the viewer says to slow down (#34) |
| `c88f0f0f6c47` | `4c93fe3d6b76` | Go on without a refused Hugging Face token, and never take an empty corpus search for done (#35) |
| `6e534bbd978d` | `0bae03bceeb9` | Follow a malformed redirect instead of failing the whole fetch (#36) |
| `e823e8acfadd` | `762ecf4089e9` | Read the Common Crawl index a page at a time (#37) |
| `80e9d1b754c2` | `7f47dc0bdec6` | Apply Common Crawl filters to the captures read, not in the index query (#38) |
| `7e4332bc191a` | `d2b4107df828` | Find sites in the Parquet files of datasets, not through the viewer's search (#39) |
| `34e4f5621078` | `200369590d8c` | Have --status count against the last target; log each file the dataset scan reads (#40) |
| `6d6e037bd49c` | `8d17adc0bf85` | Leave the İBB portal out of the bulk Turkish Commons run (#41) |
| `be836153602a` | `04f270cbcfbb` | Read the Common Crawl index from its files, not the overloaded index server (#42) |
| `2396c3f87c84` | `d0d421d70903` | Make a licence found only in a page's main text a review case (#43) |
| `9c2909ab02d2` | `675c1316f7da` | Search Hugging Face for datasets tagged language:tur alone (#44) |
| `587b705c9732` | `cc64303d5553` | Count open Turkish Zenodo publications as sources (#45) |
| `45c55775324c` | `387a7c8faf65` | Add a Turkish Commons profile under TTC's own content policy (#46) |
| `e6e8d638fc43` | `cec17d9db786` | Compare the licence statements of a record's documents with its licence (#47) |
