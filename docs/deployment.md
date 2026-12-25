# Deployment

Source Discovery is a single Python package with no database server and no paid
services. It runs anywhere Python 3.10+ runs, on ARM64 and x86-64. This guide shows a
zero-cost setup on an Oracle Cloud *Always Free* VM, run by a systemd timer or Docker.

* [Sizing](#sizing)
* [Oracle Cloud Always Free](#oracle-cloud-always-free)
* [Install with the script](#install-with-the-script)
* [Install by hand](#install-by-hand)
* [Docker](#docker)
* [JavaScript pages](#javascript-pages)
* [Scanned documents (OCR)](#scanned-documents-ocr)
* [Operations](#operations): logs, reports, backups, upgrades, integrity checks
* [Hardening](#hardening)

## Sizing

Peak memory (proportional set size) of the engine and of the processes it starts
(document workers, and the browser for pages that need it), measured with Python 3.13
and the `all` and `render` extras:

| Run | Engine | Workers and browser | Together |
|---|---|---|---|
| three sites, `ai-training` profile, default settings, no rendering | ≈ 165 MB | – | ≈ 165 MB |
| 200 records and sites of the Turkish Commons profile (datasets on Hugging Face and Zenodo, Turkish websites; one page rendered), default settings | ≈ 323 MB | ≈ 378 MB | ≈ 701 MB |
| the same with the settings for a small machine (below) | ≈ 325 MB | ≈ 364 MB | ≈ 588 MB |

At the peak with the default settings, a single document worker held 378 MB; these runs
came before word-processing documents and spreadsheets were read a piece at a time. The
core install without extras takes about 100 MB less. What makes the peak:

* `verification.concurrency` (4): sources verified at once. Each holds its pages and
  samples, at most `http.max_bytes` (5 MB) per response.
* `verification.extraction.concurrency` (2): documents (PDF, Word, Excel …) parsed at
  once, each in a worker process of its own; files larger than 8 MB are downloaded and
  parsed one at a time. Most documents take a worker 40–70 MB. Word-processing
  documents, spreadsheets and presentations are read a piece at a time (one with 30 MB
  of text in about 50 MB); a PDF is read whole, so a large one takes more. One worker
  may use at most `verification.extraction.memory_mb` (1024 MB of address space).
* `http.cache_mb` (48): responses kept for reuse within a run.
* JavaScript rendering, when installed, adds a headless Chromium: about 250–300 MB for
  one page at a time, more with `verification.render.concurrency` above 1. It is
  closed after a minute without a page to render (`verification.render.close_after`).
* The catalog grows with each run: at the default 200 verifications a day, by up to
  6,000 verified sources a month. The stages after verification (rescoring,
  classification, prioritisation and the report) read the sources a page at a time, so
  their memory does not grow with it: with 6,027 verified sources they peaked at 59, 58,
  65 and about 100 MB.

The service unit lets the service use 1.5 GB before the kernel slows it down and takes
memory back (`MemoryHigh`), and 2 GB at most (`MemoryMax`); on a machine with less than
3 GB, the install script lowers these to 60 % and 75 % of its memory. If memory runs out
anyway, the kernel ends a document worker first: that document is reported as not read,
and the run goes on (`OOMPolicy=continue`).

On a machine with 1 GB (`VM.Standard.E2.1.Micro`), do fewer things at once; the install
script writes these settings into the profile it creates on a machine with less than
2 GB:

```yaml
http:
  cache_mb: 16
verification:
  concurrency: 2
  extraction:
    concurrency: 1
    memory_mb: 512
  render:
    concurrency: 1
```

CPU is mostly idle: the engine waits for polite per-host delays.

Disk use is dominated by archived page bodies (gzip-compressed; typically 10–50 KB per
page, 4–5 pages per source with the default sampling), i.e. roughly 0.1–0.3 MB per
verification. A page that changed is archived again when its source is verified again:
verifying the 200 sources of the run above once more added 55 MB. Each discovery also
archives the API responses it read, as evidence of where its candidates came from: about
23 MB, 4 MB compressed, for the Turkish Commons profile (`discovery.store_responses`).
Artefacts not stored again for 90 days (`evidence.keep_artifacts_for`) are deleted unless
the latest evidence of a source or a discovery cites them, so at the default
`verification.max_sources` (200 per run) a daily run keeps about 5 GB of them; without the
limit they grew by about 21 GB a year. The evidence records are kept: about 38 KB per
verification, 2.8 GB a year at 200 a day. `verification.store_bodies: false` archives no
page bodies at all.

Reports take about 50 KB per reported source for the newest run, most of it in the JSON
and JSON Lines reports, which list every source (the HTML report shows 2,000 at most). In
older runs these two are compressed (`reporting.compress_older`), to about 3 KB per
source. The `latest` copy links to the newest files, so it takes no space of its own.
With 6,000 reported sources and the default `reporting.keep` of 30 runs, that is about
1.1 GB. The reports grow with the catalog, which can gain 6,000 verified sources a month:
after a year (72,000) they take about 10 GB, and about 10 GB more each year after that.
`reporting.keep: 7` (a week of daily reports) halves that; `reporting.top` bounds each
report. The catalog itself takes about 16 KB per source (1.2 GB at 72,000).

Throughput is limited by politeness, not hardware: with `per_host_delay: 1` and a dozen
requests per source, verifying a few thousand sources per day is realistic.

## Oracle Cloud Always Free

Either free shape works:

| Shape | Architecture | Notes |
|---|---|---|
| `VM.Standard.E2.1.Micro` | x86-64 (AMD) | 1/8 OCPU, 1 GB RAM; up to two instances are free. Use the settings for a small machine ([Sizing](#sizing)) and add a swap file (below). |
| `VM.Standard.A1.Flex` | ARM64 (Ampere) | free within your tenancy's A1 allowance (check the *Limits* page; it has changed over time). Plenty for this workload with the default settings, JavaScript rendering included. |

Recommendations:

* Image: Ubuntu 24.04 (Python 3.12, recommended) or Ubuntu 22.04 (Python 3.10, which is
  past its upstream end of life but still patched by Ubuntu). On Oracle Linux 9
  install `python3.12` (`dnf install python3.12`), the default `python3` is too old.
* Keep the boot volume within the free block storage allowance (200 GB in all). After a
  year at the default limits the workspace takes about 20 GB (reports 10 GB, evidence
  records 3, artefacts 5, catalog 1) and then grows by about 14 GB a year (see
  [Sizing](#sizing)): on the default boot volume of about 47 GB, enlarge it or lower
  `reporting.keep` during the second year. `df -h /var/lib/source-discovery` shows the
  space left.
* Outbound traffic of an audit workload is small (a few MB per source at most).
* No inbound ports are needed. Keep SSH restricted to your address.
* On the 1 GB micro shape, add swap so that occasional large pages do not trigger the
  OOM killer:

  ```bash
  sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile
  sudo mkswap /swapfile && sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
  ```

## Install with the script

[`deploy/install.sh`](../deploy/install.sh) installs the package into
`/opt/source-discovery/venv`, creates an unprivileged `sdisc` user and the workspace in
`/var/lib/source-discovery`, writes `/etc/source-discovery/{env,profile.yaml}` (never
overwriting existing files) and installs and enables the systemd units. Running it
again upgrades the installation.

```bash
git clone https://github.com/The-Turkish-Commons/source-discovery.git
cd source-discovery
sudo ./deploy/install.sh                                   # Ubuntu / Debian
sudo ./deploy/install.sh --python /usr/bin/python3.12     # Oracle Linux 9
sudo ./deploy/install.sh --source "$PWD"                   # install this checkout instead of the latest main
```

To install a [release](https://github.com/The-Turkish-Commons/source-discovery/releases) rather than the latest main, clone its tag
(`git clone --branch v0.2.0 …`) and install the checkout with `--source "$PWD"`.

Options: `--extras all|none` (default `all`), `--render` (a browser for JavaScript pages,
see [below](#javascript-pages)), `--ocr` and `--ocr-models "tur eng"` (Tesseract to read
scanned PDFs, see [below](#scanned-documents-ocr)), `--no-packages` (do not use apt/dnf),
`--no-timer` (install units without enabling them).

Then edit the configuration and start a first run:

```bash
sudoedit /etc/source-discovery/env            # set SD_CONTACT, optional SD_RUN_ARGS
sudoedit /etc/source-discovery/profile.yaml   # your profile (or point SD_PROFILE elsewhere)
sudo systemctl start source-discovery.service
journalctl -fu source-discovery.service
```

To use the Turkish Commons example, copy its directory to
`/etc/source-discovery/turkish-commons/` and set
`SD_PROFILE=/etc/source-discovery/turkish-commons/profile.yaml`.

## Install by hand

```bash
sudo useradd --system --home-dir /var/lib/source-discovery --shell /usr/sbin/nologin sdisc
sudo install -d -o sdisc -g sdisc -m 0750 /var/lib/source-discovery
sudo python3 -m venv /opt/source-discovery/venv
sudo /opt/source-discovery/venv/bin/pip install \
  "source-discovery[all] @ git+https://github.com/The-Turkish-Commons/source-discovery"
sudo install -d /etc/source-discovery
sudo cp deploy/env.example /etc/source-discovery/env
sudo cp deploy/systemd/source-discovery*.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now source-discovery.timer source-discovery-verify.timer
```

The units:

| Unit | Does |
|---|---|
| `source-discovery.service` | one `source-discovery run $SD_RUN_ARGS` as user `sdisc`, sandboxed (read-only system, write access only to `/var/lib/source-discovery`), low CPU/IO priority, memory limited to 1.5 GB (2 GB at most; less on a machine with under 3 GB, see [Sizing](#sizing)) |
| `source-discovery.timer` | daily between 02:00 and 04:00 (randomised); catches up missed runs after downtime |
| `source-discovery-verify.service` / `.timer` | weekly `evidence verify` without network access; the unit fails if evidence was altered |

Change the schedule with `sudo systemctl edit source-discovery.timer`, e.g.
`OnCalendar=*-*-* 00/6:00:00` for every six hours. A run that is still going when the
timer fires again is not started twice (oneshot units do not overlap), and a run
started by hand, by cron or in a container on the same workspace while another is
going stops at once with "another run (process N) is using the workspace" (exit 1):
every run holds an advisory lock on `run.lock` in the workspace, released when its
process ends, however it ends.

## Docker

The [Dockerfile](../Dockerfile) builds a small multi-architecture image
(`linux/amd64`, `linux/arm64`) that runs as an unprivileged user and keeps all state in
the `/data` volume.

```bash
docker build -t source-discovery .
# multi-arch: docker buildx build --platform linux/amd64,linux/arm64 -t source-discovery .

mkdir -p sd-data && sudo chown 10001:10001 sd-data
docker run --rm -v "$PWD/sd-data:/data" -e SD_CONTACT=https://example.org/contact \
  source-discovery --profile ai-training evaluate https://example.org/

# with your own profile: put it in sd-data/profiles/ (on SD_PROFILE_PATH inside the image)
docker run --rm -v "$PWD/sd-data:/data" source-discovery --profile my-profile run
```

Inside the container the workspace is `/data/workspace` and profile names are also
searched in `/data/profiles`. Schedule runs with the host's systemd timer or cron
calling `docker run`. `docker stop` stops a run as `systemctl stop` does (see
[Operations](#operations)): the run is recorded as `interrupted` and the container exits
with code 143. Docker kills the container after 10 seconds; `docker stop -t 30` leaves
more time to close a browser. The image includes Poppler and Tesseract with its English and
Turkish models to read scanned PDFs; `--build-arg OCR_MODELS="tur eng deu"` picks other
models. Without OCR (`--build-arg OCR_MODELS=`) the image is about 235 MB; the OCR
packages add a few tens of megabytes (the CI job prints the image size). Build with
`--build-arg EXTRAS=none --build-arg OCR_MODELS=` for a 140 MB image without the
optional language and extraction libraries, or with
`--build-arg EXTRAS=all,render` for one that renders JavaScript pages (Chromium and its
libraries add about 400 MB).

## JavaScript pages

Some sites send an empty page that scripts fill in (a single-page application: the TDK
dictionary, many portals and catalogues). The engine recognises such a page and, when a
browser is installed, renders it in headless Chromium before judging its language and
quality (see [`verification.render`](configuration.md#verification)); without a browser
it says so in the verdicts instead of judging an empty page. The browser is optional:

```bash
sudo ./deploy/install.sh --render        # Ubuntu / Debian: the render extra, Chromium and its libraries
```

`--render` installs the `render` extra (Playwright), downloads Chromium for the
machine's architecture (ARM64 and x86-64 are both supported) to
`/opt/source-discovery/browsers` and adds `PLAYWRIGHT_BROWSERS_PATH` to
`/etc/source-discovery/env` so the service finds it. On Oracle Linux and other dnf-based
systems Playwright cannot install Chromium's system libraries itself: install them
yourself (roughly `sudo dnf install nss atk at-spi2-atk cups-libs libdrm libxkbcommon
libXcomposite libXdamage libXrandr mesa-libgbm pango alsa-lib`; `ldd` on the browser
binary under `/opt/source-discovery/browsers` lists any still missing) or use Ubuntu,
which Playwright supports directly. By hand:

```bash
sudo /opt/source-discovery/venv/bin/pip install "source-discovery[all,render] @ git+https://github.com/The-Turkish-Commons/source-discovery"
sudo PLAYWRIGHT_BROWSERS_PATH=/opt/source-discovery/browsers \
  /opt/source-discovery/venv/bin/python -m playwright install --with-deps chromium
echo PLAYWRIGHT_BROWSERS_PATH=/opt/source-discovery/browsers | sudo tee -a /etc/source-discovery/env
```

A rendered page takes a few seconds (up to `render.timeout` plus `render.idle_timeout`),
and the browser runs only while pages need it: it is closed after a minute without one
(`render.close_after`) and started again for the next. Verifying the TDK
dictionary (five pages rendered, one at a time) peaked at about 480 MB for the engine
and the browser together, against about 165 MB without rendering; at most
`render.concurrency` pages (2) are open at once, and only pages that need it are
rendered. On a 1 GB machine (`VM.Standard.E2.1.Micro`) render one page at a time
(`verification.render.concurrency: 1`, as in the settings for a small machine) with a
swap file, or leave rendering off; on a larger machine the service's default memory
limits leave room for the browser. Chromium runs inside the service's sandbox without
a sandbox of its own (Playwright's default), as the unprivileged service user. If it
cannot start there, the verdicts and the log say "rendering unavailable: the browser
could not start (…)" with the cause; running `source-discovery evaluate <url>` as that
user outside the service (`sudo -u sdisc env PLAYWRIGHT_BROWSERS_PATH=… …`) tells a
missing library from a restriction of the unit.

## Scanned documents (OCR)

Old journals, gazettes and archives are often published as scans: PDFs whose pages are
images, with no text layer. The engine recognises them and, when Tesseract is installed,
draws a few of their pages with Poppler's `pdftoppm` and reads them (see
[`verification.extraction.ocr`](configuration.md#verification)); without Tesseract it
says that the text needs OCR, and why, instead of judging an empty document. Both are
free programs of the operating system:

```bash
sudo ./deploy/install.sh --ocr                         # Poppler, Tesseract, models tur and eng
sudo ./deploy/install.sh --ocr-models "tur eng deu"    # other models
```

By hand:

```bash
sudo apt install poppler-utils tesseract-ocr tesseract-ocr-tur        # Ubuntu / Debian
sudo dnf install oracle-epel-release-el9 && \
  sudo dnf install poppler-utils tesseract tesseract-langpack-tur     # Oracle Linux 9 (EPEL)
tesseract --list-langs                                                # the installed models
```

The models read are those of the profile's `languages` (`tr` → `tur`) unless
`verification.extraction.ocr.languages` names them; a model that is not installed is left
out, and with none installed the verdicts name the model missing. `--ocr-models` takes
language models (`tur`, `chi_sim` …); Ottoman Turkish (`ota`) is read with the Arabic
script model (`script/Arabic`), installed by hand (Debian package
`tesseract-ocr-script-arab`).

OCR runs inside the extraction worker, under its memory and CPU limits, one thread per
document. Measured on a 4-core x86-64 machine, a 200 dpi page of a 1983 Official Gazette
scan took about 1.1 s and 60 MB of memory, and a document of three pages about 4 s
including the worker's start; Tesseract's mean confidence was 89% on a Turkish page. ARM64 and the burstable `VM.Standard.E2.1.Micro` were not measured; expect
the micro shape to be several times slower. `ocr.max_pages` (3) bounds the pages read per
document and `ocr.timeout` (60 s) the time: a document that runs out of time keeps the
pages read so far, and the volume verdict's `details.ocr.note` says that OCR stopped.

## Operations

**Logs.** `journalctl -u source-discovery.service`; add `-v` to `SD_RUN_ARGS` for more
detail. `sdisc runs list` shows every run with its status and evidence root.

**Reports.** Each run writes `reports/<run-id>/` (`report.html`, `report.md`,
`report.json`, `sources.csv`, `sources.jsonl`) and refreshes `reports/latest/`. To look
at them from your computer without opening ports:

```bash
ssh -L 8000:127.0.0.1:8000 ubuntu@your-vm \
  'cd /var/lib/source-discovery/workspace/reports/latest && python3 -m http.server --bind 127.0.0.1 8000'
# then open http://localhost:8000/report.html
```

or copy them: `rsync -a your-vm:/var/lib/source-discovery/workspace/reports/latest/ ./reports/`.

**Backups.** The workspace is plain files: `catalog.sqlite`, `evidence/evidence.sqlite`
and the `evidence/blobs/` tree (immutable, content-addressed: incremental backups are
cheap; without `--delete`, `rsync` keeps the artefacts pruned since in the backup). Back
up between runs, or take consistent SQLite copies while a run is going, databases first
(an artefact is written before the record that cites it). The `sqlite3` program is in the
`sqlite3` package on Ubuntu and Debian, `sqlite` on Oracle Linux:

```bash
cd /var/lib/source-discovery/workspace
sqlite3 catalog.sqlite ".backup /backup/catalog.sqlite"
sqlite3 evidence/evidence.sqlite ".backup /backup/evidence.sqlite"
rsync -a evidence/blobs/ /backup/blobs/
```

Then copy `/backup` off the machine (another VM, your computer, or object storage within
your free allowance). `sdisc evidence verify` on the restored copy proves it is intact.

**Upgrades.** Re-run `deploy/install.sh` (or `pip install --upgrade` in the venv) and
`sdisc config validate`. The catalog records its schema version and an older release
refuses to open a workspace written by a newer one; release notes describe any
migration.

**AI agent list.** The catalogue of AI crawlers ships with the package. To refresh it
from [ai.robots.txt](https://github.com/ai-robots-txt/ai.robots.txt) between releases,
run `python scripts/update_ai_agents.py` in a checkout (it rewrites
`src/source_discovery/data/ai_agents.yaml`), review the diff and reinstall from the
checkout (`install.sh --source "$PWD"`), or copy the generated file next to your profile
and list it under `data.ai_agents`.

**Integrity.** The weekly verify timer fails visibly (`systemctl --failed`) if any
evidence record, artefact or run root no longer matches its digest.

**Stopping a run.** `sudo systemctl stop source-discovery.service` sends SIGTERM, as the
12-hour limit (`TimeoutStartSec`) does. The run stops within seconds while it verifies;
in the stages after verification, which do not wait on the network, at the end of the
current one. It is recorded as `interrupted`, the evidence it stored is sealed, the
browser and the connections are closed, and the next run goes on from the catalog. A run
killed outright (over `MemoryMax`, or not stopped within 90 seconds of SIGTERM) cannot do
that, nor can one that stopped on a full disk (`error: workspace database: database or
disk is full`): the next run seals its evidence, marks it `interrupted` and logs a
warning.

## Hardening

* The engine refuses requests to loopback, private, link-local and reserved addresses,
  including after DNS resolution and on redirects, so a malicious page cannot make it
  read the cloud metadata service (169.254.169.254) or internal hosts. It connects to
  the address it checked, so a name that answers differently the second time (DNS
  rebinding) cannot lead it there either. Keep
  `http.block_private_networks: true`; list exceptions explicitly in
  `http.allow_private_hosts` (e.g. a SearXNG instance on localhost).
* XML is parsed with entity expansion disabled, response bodies are size-capped, rule
  expressions are sandboxed and length-limited.
* Run as the unprivileged `sdisc` user with the provided systemd sandboxing, or as the
  non-root user of the container image.
* Profiles can load Python plugins (`plugins.modules`, `module:Class` references). Only
  use profiles from people you trust, or set `plugins.allow_module_refs: false` and do
  not list modules.
* The workspace can contain personal data from archived pages: keep it readable only by
  the service user (`0750`), encrypt backups, and define a retention period.
