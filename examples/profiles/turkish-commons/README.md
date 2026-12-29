# The Turkish Commons profile

An example profile for **The Turkish Commons**: finding Turkish-language sources whose
content may be used for an open, legally clean Turkish corpus (for example to train
language models), with verifiable evidence for every decision.

It is an ordinary profile — nothing in the engine is specific to it. It extends the
built-in [`ai-training`](../../../src/source_discovery/profiles/ai-training.yaml) profile
and only changes what is specific to Turkish sources. Use it as it is, or as a template
for a profile of your own.

| File | Contents |
|---|---|
| [`profile.yaml`](profile.yaml) | the profile |
| [`licenses.yaml`](licenses.yaml) | Turkish licence knowledge merged into the built-in licence base |
| [`seeds.txt`](seeds.txt) | hand-picked starting points (`url \| kind \| title`) |
| [`ttc-1000.yaml`](ttc-1000.yaml) | the same conditions with the limits of a bulk run, for collecting 1000 sources that meet all of them |
| [`ttc-policy.yaml`](ttc-policy.yaml) | a bulk run under TTC's own content policy: counts only per-document sources under CC0, CC BY or CC BY-SA that TTC can take (open Turkish publications on Zenodo, journals in DOAJ); datasets and websites go to review |
| [`ttc-v026.yaml`](ttc-v026.yaml) | judges as `ttc-policy.yaml` for a 10,000-source run: every open Turkish publication on Zenodo under those licences (searched by year, past Zenodo's 10,000-hit window, and records that name no language but have Turkish titles), journals in DOAJ; leaves out the sources in an exclusion file and waits 3 s between requests to zenodo.org |
| [`1000-kaynak.md`](1000-kaynak.md) | how to collect them on a server with [`scripts/collect_qualified.py`](../../../scripts/collect_qualified.py) (in Turkish) |

## What it does

**Discovery** — free, key-less sources only:

| Discoverer | Finds |
|---|---|
| `seeds` | the sites in `seeds.txt` (Vikipedi and sister projects, DergiPark, İBB open data, legislation portals, TDK …) |
| `hf_turkish` | Hugging Face datasets tagged `language:tr` and at most two other languages (speech and image datasets are skipped) |
| `hf_multilingual` | Hugging Face datasets in four or more languages including Turkish (capped at 150): only their Turkish part counts |
| `hf_turkish_tur`, `hf_multilingual_tur` | the same two searches for datasets tagged `language:tur` (the three-letter code) without `language:tr` |
| `zenodo_turkish` | open Zenodo datasets in Turkish (set `ZENODO_TOKEN` for higher rate limits; optional) |
| `zenodo_turkish_pub` | open Zenodo publications in Turkish (articles, papers, theses): each record is one source, its licence from the record |
| `doaj_turkish` | open-access journals that publish in Turkish (DOAJ) |
| `archive_turkish` | Turkish texts and collections on the Internet Archive whose uploader states a licence |
| `wikidata_public_bodies` | official websites of Turkish government agencies, universities, libraries and museums (Wikidata) |
| `commoncrawl_tr` | hosts under `gov.tr`, `edu.tr`, `bel.tr`, `org.tr`, `k12.tr`, `av.tr` with Turkish pages in the latest Common Crawl index, read from its files on `data.commoncrawl.org` |
| `ibb_open_data` | datasets of the Istanbul Metropolitan Municipality CKAN portal |
| `corpus_scan_tr` | websites whose pages state an open licence, found in the rows of Turkish web corpora read from their Parquet files on the Hugging Face Hub: 58 phrases such as *Creative Commons Atıf 4.0 Uluslararası Lisansı* or *kaynak gösterilmek kaydıyla serbestçe*, looked for in samples of mogan-turkish-web, FineWeb-2 and HPLT 2.0 spread over their files (needs `pyarrow`: `pip install 'source-discovery[parquet]'`, included in `[all]`) |
| `corpus_search_tr` | the same phrases searched through the Hugging Face Dataset Viewer (disabled: late in 2026 its search answered "the dataset index is loading" for these corpora) |
| `outlinks` | links from sources that scored at least 70, restricted to `.tr` hosts |
| `dergipark_oai` | OAI-PMH harvesting (disabled; check the endpoints you need first) |

Social networks are excluded.

A page of a web corpus is an old copy made by someone else, and one sentence on a page
does not license a site: `corpus_scan_tr` records the phrase it found and where, but no
licence. The sites it finds are verified like any other, on the sites themselves. It reads
up to `max_bytes` of each corpus (500 MB in `profile.yaml`, 3 GB in `ttc-1000.yaml`), its
files taken in an order spread over all of them; some 70 rows per GB of mogan-turkish-web
match one of the phrases.

**Verification** — everything from `ai-training` (robots.txt, every machine-readable AI
opt-out signal, licence, usage rights for AI training, quality, volume, privacy,
access, freshness), plus:

* **language**: Turkish must make up at least 60 % of the sampled text (30 %: warning);
  four internal pages are sampled per site. Datasets, archive items and other records
  are judged by their own content, never by the platform's page: an archived book by
  its text, a multilingual dataset by the size of its Turkish part (a separate Turkish
  configuration such as Wikipedia's `20231101.tr` passes), otherwise by its first rows
  or, as a last resort, by the languages it declares (most of them must be Turkish);
* **volume**: only the Turkish part of a multilingual record counts;
* **uploaded records**: a licence stated by whoever uploaded an Internet Archive item
  is not trusted on its own — the licence and usage-rights criteria warn and ask for
  verification;
* **licences** ([`licenses.yaml`](licenses.yaml)): the İBB open data licence, Turkish
  attribution statements, *tüm hakları saklıdır*, and official works (*resmi eser*) as a
  licence that always needs review;
* **web corpora**: a licence that covers a compilation and not the texts in it does not
  make the texts usable. Corpora built from crawled web pages (C4, mC4, FineWeb,
  MADLAD-400 under ODC-By, a database licence; OSCAR, HPLT under CC0 for "the packaging")
  get a licence warning (`on_contents_not_covered: warn`), as do those known by name and
  their copies (`web_crawl_corpus`): they are kept for review, never counted as openly
  licensed;
* **terms of use**: Turkish legal page names (*kullanım koşulları*, *yasal uyarı*,
  *telif*, *KVKK* …) are followed; Turkish restriction phrases (*yasaktır*, *izinsiz* …)
  are part of the built-in terms probe;
* **privacy** (KVKK): Turkish identity numbers (T.C. kimlik no, checksum-validated),
  Turkish mobile numbers and Turkish IBANs; identity numbers, IBANs and payment cards
  fail the privacy criterion on the first validated match;
* **official works** (FSEK art. 31): laws, regulations, circulars and court decisions
  may be freely reproducible as official works, but the boundary needs legal judgement.
  The `official_works` rule and exceptions in `license` and `usage_rights` flag such
  sources with `warn` and `review: true` instead of deciding: a site-wide *Tüm hakları
  saklıdır* footer on mevzuat.gov.tr or resmigazete.gov.tr sends the source to legal
  review rather than excluding it;
* **domain**: a mild preference for public, academic and civil-society domains.

**Classification** adds a `sector` label (`kamu`, `akademik`, `sivil_toplum`) and a
`needs_legal_review` label.

**Prioritisation** weighs language highest and excludes sources that are unavailable,
disallow crawling, opt out of AI use, have no acceptable licence, do not permit AI
training or are not predominantly Turkish. Openly licensed public-sector sources get a
10 % bonus. The report has a Turkish title and is marked as Turkish (`lang: tr`); a
translated template can be set with the HTML reporter's `template` parameter.

## Running it

```bash
export SD_CONTACT="https://your-project.example/contact"   # shown in the User-Agent
export ZENODO_TOKEN=...                                      # optional: Zenodo access token
sdisc -p examples/profiles/turkish-commons config validate
sdisc -p examples/profiles/turkish-commons run --limit 50     # a first, small run
sdisc -p examples/profiles/turkish-commons sources list
xdg-open sd-workspace/reports/latest/report.html
```

Only the seeds and some discoverers:

```bash
sdisc -p examples/profiles/turkish-commons run --discoverer seeds --discoverer hf_turkish
```

Stricter or looser decisions without fetching again:

```bash
sdisc -p examples/profiles/turkish-commons \
  --set verification.criteria.language.params.min_share=0.8 \
  --set prioritization.prioritizer.params.gates=[availability,robots,ai_optout,license] \
  rescore
```

## Collecting a number of sources

[`scripts/collect_qualified.py`](../../../scripts/collect_qualified.py) runs a profile until
a given number of sources meet every one of its conditions: not excluded by the
prioritiser, and every gate `pass` (a `warn` or `unknown` gate does not count; such
sources are listed apart for review). It discovers in waves (`vars.collect_waves`),
verifies in rounds, stops as soon as enough sources qualify and writes them to CSV and
JSON Lines. It can be stopped and started again at any time. With
[`ttc-1000.yaml`](ttc-1000.yaml):

```bash
python scripts/collect_qualified.py -p examples/profiles/turkish-commons/ttc-1000.yaml -w ~/ttc-1000
```

[`1000-kaynak.md`](1000-kaynak.md) describes a run on a server (in Turkish).

## Adapting it

* Add seeds to `seeds.txt` (being listed is not a judgement: seeds are verified like
  any other candidate).
* Enable `dergipark_oai` after checking the OAI-PMH endpoints of the journals you need.
* Copy the directory and change `vars`, the language criterion and the discoverers'
  queries to build the same pipeline for another language.

## Disclaimer

Nothing here is legal advice. Licence, terms and opt-out findings are heuristics over
what sites publish; results marked `review` or `warn` must be checked by a person, and
the applicable law (FSEK, KVKK, database rights, the terms of each site) decides.

---

## Türkçe özet

Bu profil, The Turkish Commons için Türkçe kaynakları bulur, her kaynak hakkında
doğrulanabilir kanıt toplar ve kaynakları açık ve hukuken temiz bir Türkçe derlem
(ör. dil modeli eğitimi) için değerlendirir. Yerleşik `ai-training` profilini genişletir:
Türkçe oranı en az %60 olmalıdır; robots.txt ve tüm makine-okunur yapay zekâ ret
sinyallerine (AI opt-out) uyulur; açık lisans ve yapay zekâ eğitimine izin şarttır.
Türkçe lisans ifadeleri (Türkçe karakterler olmadan yazılmış olanlar dâhil), İBB Açık Veri
Lisansı, KVKK açısından T.C. kimlik numarası, Türk cep telefonu ve TR IBAN tespiti ile FSEK
m.31 kapsamındaki resmî eserler için hukuki inceleme işareti eklenmiştir (mevzuat ve Resmî
Gazete sitelerindeki "Tüm hakları saklıdır" ibaresi bu kaynakları elemez, incelemeye
gönderir). Web taramasından derlenen veri setleri (FineWeb, C4, OSCAR, HPLT …) açık lisanslı
sayılmaz: lisansları derlemeyi kapsar, içindeki sayfaların metinlerini değil. Bu kaynaklar
incelemeye gönderilir. Veri setleri ve
arşiv kayıtları platformun sayfasıyla değil kendi içerikleriyle değerlendirilir: bir kitap
metniyle, çok dilli bir veri seti Türkçe bölümünün boyutuyla. Internet Archive'a
yükleyenlerin beyan ettiği lisanslar doğrulanması gereken uyarı olarak işaretlenir. Keşif için yalnızca ücretsiz ve anahtarsız kaynaklar
kullanılır (Hugging Face, Zenodo, DOAJ, Internet Archive, Wikidata, Common Crawl, İBB CKAN).
Çalıştırmak için yukarıdaki komutlara bakın. Profilin bütün koşullarına uyan 1000 kaynağı bir
sunucuda toplamak için [`1000-kaynak.md`](1000-kaynak.md) kılavuzunu izleyin. Buradaki hiçbir şey
hukuki tavsiye değildir.
