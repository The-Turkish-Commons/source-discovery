# Source Discovery

[![CI](https://github.com/The-Turkish-Commons/source-discovery/actions/workflows/ci.yml/badge.svg)](https://github.com/The-Turkish-Commons/source-discovery/actions/workflows/ci.yml)
[![Lisans: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.10–3.14](https://img.shields.io/badge/python-3.10%E2%80%933.14-blue.svg)

**Source Discovery**; internette kaynakları **keşfeden**, bu kaynaklar hakkında
**doğrulanabilir kanıt toplayan**, onları sizin tanımladığınız kriterlere göre
**değerlendiren** ve **önceliklendiren** tamamen ücretsiz, açık kaynaklı, otonom ve genel
amaçlı bir motordur.

Motora gömülü bir kullanım senaryosu yoktur. Dil, lisans, robots.txt, yapay zekâ ret
sinyalleri (AI opt-out), kullanım hakları, erişim yöntemleri, içerik kalitesi, veri
hacmi, gizlilik ve diğer tüm denetimler; bir **profilin** açıp kapattığı, ayarladığı,
ağırlıklandırdığı veya değiştirdiği eklentilerdir. Kod yazmadan kendi kurallarınızı,
birkaç satır Python ile de kendi eklentilerinizi ekleyebilirsiniz.

*[English README](README.md)*

* **Önce kanıt.** Her karar; saklanan ve SHA-256 ile adreslenen gözlemlere (HTTP
  yanıtları, robots.txt dosyaları, alıntılarıyla birlikte lisans beyanları) dayanır.
  Her çalıştırma bir manifest kökü ile mühürlenir; `evidence verify` sonradan yapılan
  her değişikliği tespit eder. Kanıtlar JSONL, BagIt ve WARC olarak dışa aktarılabilir.
* **Her şey yapılandırılabilir.** Profiller birbirinden miras alabilen YAML
  dosyalarıdır. Kriterler, prob'lar, keşifçiler, sınıflandırıcılar, ağırlıklar, eşikler
  (gate), katmanlar (tier) ve raporlar profilde yapılandırılır, açılıp kapatılır ve komut
  satırından geçersiz kılınabilir.
* **Özel kurallar.** Kural kriterleri, uygulanabilirlik koşulları, sınıflandırma
  etiketleri ve puan düzeltmeleri için üç değerli mantığa (`true`, `false`, `unknown`)
  sahip güvenli bir ifade dili.
* **Bağımsız katmanlar.** Keşif, doğrulama, kanıt saklama, sınıflandırma,
  önceliklendirme ve raporlama yalnızca çalışma alanı (workspace) üzerinden veri
  paylaşır; her biri tek başına çalıştırılabilir ve değiştirilebilir. Kuralları veya
  ağırlıkları değiştirip saklı kanıtları yeniden puanlamak ağ erişimi gerektirmez
  (`rescore`).
* **Varsayılan olarak nazik ve güvenli.** robots.txt'ye (RFC 9309) uyulur; istekler
  sunucu başına hız sınırlıdır, `Crawl-delay` ve `Retry-After` dikkate alınır; özel
  ağlara erişim engellenir, yanıt boyutları sınırlanır, XML varlık genişletmesi
  kapalıdır.
* **Bir okurun okuduğunu okur.** Betiklerin doldurduğu sayfalar, isteğe bağlı başsız
  (headless) bir tarayıcıda aynı robots.txt ve ağ kurallarıyla görüntülenir. PDF, Word,
  OpenDocument ve EPUB dosyaları ile arşivler (zip, gzip, tar, Parquet) açılıp örneklenir;
  taranmış PDF'ler Tesseract OCR ile okunur. Çok dilli bir sitede istenen dildeki sürüm
  (`hreflang`, `/tr/…`) örneklenir. Geçici olarak erişilemeyen bir sayfa yüzünden yarıda
  kalan bir denetim, önceki kararı geri almaz.
* **Sıfır maliyet.** Yalnızca ücretsiz ve anahtarsız açık API'ler (Common Crawl,
  Wikidata, Zenodo, Hugging Face, DOAJ, Internet Archive, CKAN, OAI-PMH, kendi
  SearXNG'niz). Oracle Cloud *Always Free* gibi tek bir küçük ARM64 veya x86-64 sanal
  makinede çalışır; veritabanı sunucusu gerekmez, SQLite ve düz dosyalar kullanılır.

## Nasıl çalışır

```mermaid
flowchart LR
    P[Profil YAML] -.-> D & V & C & R & O
    D[1 Keşif<br/>keşifçiler] -->|adaylar| CAT[(catalog.sqlite)]
    CAT --> V[2 Doğrulama<br/>prob'lar → kriterler]
    V -->|kanıt + artefaktlar| E[(3 Kanıt deposu)]
    V -->|kriter sonuçları| CAT
    CAT --> C[4 Sınıflandırma<br/>etiketler]
    CAT --> R[5 Önceliklendirme<br/>ağırlıklar, eşikler, katmanlar]
    CAT --> O[6 Raporlama]
    O --> F[JSON · JSONL · CSV · Markdown · HTML]
    R -. dış bağlantı geri beslemesi .-> D
```

1. **Keşifçiler** aday kaynakları bulur (tohum listeleri, Common Crawl dizini,
   Wikidata, CKAN, Zenodo, Hugging Face, DOAJ, Internet Archive, OAI-PMH, SearXNG,
   herhangi bir JSON API, iyi kaynakların bağlantıları).
2. **Prob'lar** kaynağı gözlemler ve *kanıt* saklar (sayfa, robots.txt, üst veriler,
   lisans beyanları, dil oranları, metin kalitesi ölçütleri, hacim tahminleri, erişim
   yöntemleri, kişisel veri yoğunluğu, kullanım koşulları, TDMRep, RSL, ai.txt, Wayback
   geçmişi). **Kriterler** kanıtı değerlendirir: `pass`, `warn`, `fail`, `unknown`,
   `skipped` veya `error`; bir puan, bir güven değeri ve dayandıkları kanıtların
   kimlikleriyle. Yalnızca etkin kriterlerin ihtiyaç duyduğu prob'lar çalışır.
3. **Kanıt deposu**, kanıt kayıtlarını ve ham artefaktları içerik adresli ve özet
   (digest) korumalı olarak saklar.
4. **Sınıflandırıcılar** etiket ekler (lisans ailesi, alan kategorisi, platform, kural
   tabanlı kendi etiketleriniz).
5. **Önceliklendirici** sonuçları 0–100 arası bir puana, sıraya ve katmana
   dönüştürür; eşikler (zorunlu koşullar), düzeltmeler ve her puanın açıklaması ile.
6. **Raporlayıcılar** sonuçları yazar.

Tasarım için [docs/architecture.md](docs/architecture.md), temel aldığı mevcut araç ve
standartların incelemesi için [docs/research.md](docs/research.md) belgelerine bakın.

## Hızlı başlangıç

Python 3.10 veya üstü gerekir. Proje henüz PyPI'da değildir; depodan kurun:

```bash
pipx install "git+https://github.com/The-Turkish-Commons/source-discovery"
# veya: uv tool install "git+https://github.com/The-Turkish-Commons/source-discovery"
# isteğe bağlı ekler: daha iyi dil tanıma ve metin çıkarma
pipx install "source-discovery[all] @ git+https://github.com/The-Turkish-Commons/source-discovery"
```

Bunlar en son kodu kurar. Bunun yerine bir [sürüm](https://github.com/The-Turkish-Commons/source-discovery/releases) kurmak için etiketini
adrese ekleyin: `…/source-discovery@v0.2.0`.

Komut `source-discovery`'dir (kısa adı: `sdisc`). JavaScript ile yazılan sayfalar için
bir tarayıcı (`render` eki ve Chromium), taranmış PDF'ler için Tesseract gerekir; ikisi de
isteğe bağlıdır, bkz. [JavaScript sayfaları](docs/deployment.md#javascript-pages) ve
[taranmış belgeler](docs/deployment.md#scanned-documents-ocr).

Yerleşik bir profille birkaç siteyi hemen değerlendirin:

```console
$ export SD_CONTACT="https://example.org/iletisim"   # User-Agent'a eklenir; önerilir
$ sdisc --profile ai-training evaluate https://example.org/

https://example.org/  score 81.9  A
  · license: pass
  · language: pass
  · ai_optout: pass
criterion     status  score  finding
------------  ------  -----  -------------------------------------------------------------
access        pass    0.72   methods: html, sitemap (probably also api, feed)
ai_optout     pass    0.80   no opt-out signal found (10 signals checked)
availability  pass    1.00   HTTP 200 in 210 ms
...
```

Yerleşik profiller İngilizce metin arar. Başka bir dil için `vars.languages` ayarlayın
(`--set vars.languages=[tr]`): sayfalar, site bir seçenek sunduğunda o dilde okunur ve
`language` kriteri o dili arar.

Kendi projenizi başlatın:

```bash
sdisc init projem --extends ai-training --name derlemim
cd projem
$EDITOR profile.yaml seeds.txt          # diller, tohumlar, keşifçiler, ağırlıklar …
sdisc --profile profile.yaml config validate
sdisc --profile profile.yaml run        # keşif → doğrulama → sınıflandırma → önceliklendirme → rapor
xdg-open sd-workspace/reports/latest/report.html
```

Bir kuralı veya ağırlığı değiştirip hiçbir şeyi yeniden indirmeden yeniden puanlayın:

```bash
sdisc --profile profile.yaml --set prioritization.prioritizer.params.weights.volume=4 rescore
```

## Profiller

Profil, eklentileri seçer ve yapılandırır. Yerleşik profiller:

| Profil | Amaç |
|---|---|
| `default` | Tarafsız değerlendirme: tüm kanıtları toplar, puanlar, yalnızca erişilebilirlikte eşik uygular. Yapay zekâ ret sinyalleri ve lisanslar raporlanır ama zorunlu tutulmaz. |
| `open-data` | Açık lisanslı veri setleri: Open Definition uyumlu lisans, yeniden dağıtım ve ticari kullanım izni, makine dostu erişim. Zenodo, CKAN ve Hugging Face keşifçileri. |
| `ai-training` | Tüm makine-okunur ret sinyallerine saygı gösteren, yapay zekâ eğitimi için açık lisanslı metin; robots.txt, AI opt-out, lisans ve kullanım haklarında eşik uygular. |

[`examples/profiles/turkish-commons`](examples/profiles/turkish-commons), **The Turkish
Commons** için eksiksiz bir örnek profildir: Türkçe kaynaklar, Wikidata'dan Türk kamu
kurumları, Common Crawl dizininden `.tr` alan adları, DOAJ dergileri, Hugging Face ve
Zenodo veri setleri, İBB açık veri portalı, Türkçe lisans ifadeleri, Türkçe kişisel veri
dedektörleri (T.C. kimlik numarası, telefon, IBAN) ve resmî eserler (FSEK m.31) için
hukuki inceleme işareti. Profilin bütün koşullarına uyan 1000 kaynağı bir sunucuda toplamak için
[`1000-kaynak.md`](examples/profiles/turkish-commons/1000-kaynak.md) kılavuzuna bakın.

Kendi profiliniz genellikle şöyle başlar:

```yaml
extends: ai-training            # miras al, sonra yalnızca farklı olanı değiştir
profile: {name: derlemim}
vars: {languages: [tr]}

discovery:
  discoverers:
    - id: seeds
      params: {files: [seeds.txt]}
    - id: cc
      plugin: commoncrawl
      params: {patterns: ["*.edu.tr"], language: tr}

verification:
  criteria:
    - id: language
      params: {languages: [tr], min_share: 0.6}
    - id: forum_degil                   # bir kural kriteri: kod gerekmez
      plugin: rule
      params:
        fail_when: >-
          matches(source.path, '/(forum|topic|konu)/')
          or contains(default(evidence.html_meta.jsonld_types, []), 'DiscussionForumPosting')
        messages: {fail: "kullanıcı üretimi forum içeriği"}

prioritization:
  prioritizer:
    params:
      weights: {language: 4, volume: 2}
      gates: [availability, robots, ai_optout, license, language]
```

Eklenti listeleri `id` ile birleştirilir; `enabled: false` bir eklentiyi kapatır,
`remove: true` siler. Her değer komut satırından `--set nokta.yolu=değer` ile geçersiz
kılınabilir. Bkz. [docs/configuration.md](docs/configuration.md).

## Neler denetlenir

| Kriter | Baktığı yer | Tipik sonuç |
|---|---|---|
| `availability` | HTTP durumu, yönlendirmeler, yanıt süresi | hata veya engellenen isteklerde `fail` |
| `robots` | yapılandırılan ürün belirteci için robots.txt (RFC 9309) | tarama yasaksa `fail` |
| `ai_optout` | robots.txt'de yapay zekâ tarayıcı engelleri, `__usage_ai-training` politika belirteci, IETF aipref `Content-Usage` (başlık ve robots.txt), Cloudflare `Content-Signal`, TDMRep, RSL lisansları, `noai`/`noimageai`, Spawning ai.txt, isteğe bağlı olarak kullanım koşulları | açık bir retde `fail` veya `warn` |
| `license` | `rel=license`, JSON-LD, Dublin Core, lisans sayfaları, alt bilgiler, birçok dilde Creative Commons ifadeleri, katalog üst verileri | izin verilen ailelerde `pass`, reddedilenlerde `fail`, çelişkide `warn` |
| `usage_rights` | amaç bazında lisans nitelikleri × kullanım koşulları × AI opt-out (yapay zekâ eğitimi, yeniden dağıtım, ticari kullanım, türev, araştırma), yapılandırılabilir istisnalarla | amaç başına `pass` / `warn` / `fail` |
| `language` | örneklenen sayfalardaki dil oranları (yerleşik dedektör veya py3langid), beyan edilen diller | `min_share` üzerinde `pass` |
| `quality` | örneklenen metinde Gopher/C4/FineWeb tarzı sezgiseller | puan = geçilen denetimlerin oranı |
| `volume` | site haritaları, beyan edilen boyutlar, ortalama metin boyutu | hedefe kadar logaritmik puan |
| `privacy` | e-posta, telefon, kart (Luhn), IBAN ve özel dedektörler; gizlilik politikası; kullanıcı üretimi içerik sinyalleri | hassas tanımlayıcılarda veya yüksek yoğunlukta `fail` |
| `access` | API'ler, OAI-PMH, toplu indirme, git, beslemeler, site haritaları; giriş duvarları, ödeme duvarları, CAPTCHA'lar | erişim yöntemi başına puan |
| `freshness` | `Last-Modified`, site haritası `lastmod`, sayfa tarihleri, beyan edilen güncelleme tarihleri | yarı ömürle azalan puan |
| `domain` | alan adı izin/ret listeleri ve alan adı başına puanlar | — |
| `rule` | kaynak, kanıt, sonuçlar ve değişkenler üzerinde herhangi bir ifade | sizin mantığınız |

Her eklentinin prob'ları, parametreleri ve varsayılanları:
[docs/plugin-reference.md](docs/plugin-reference.md). Kriterlerin nasıl karar verdiği:
[docs/criteria.md](docs/criteria.md).

## Kanıt ve tekrarlanabilirlik

Kriter sonuçları kanıt kimliklerine atıf yapar, artefaktlar SHA-256 ile bir kez
saklanır ve her çalıştırmanın kanıt özetleri bir manifest köküyle mühürlenir.

```bash
sdisc evidence verify                           # tüm özetleri ve hash'leri yeniden hesapla
sdisc evidence export --format bagit -o bag/    # veya jsonl, warc / warc.gz
sdisc sources show https://example.org/         # sonuçlar, etiketler, puan açıklaması
```

Bkz. [docs/evidence.md](docs/evidence.md).

## Genişletme

* **Kurallar** — [docs/rules.md](docs/rules.md): `rule` kriterleri, `applies_when`
  koşulları, `rules` sınıflandırıcısı ve önceliklendirici düzeltmeleri.
* **Eklentiler** — [docs/plugins.md](docs/plugins.md): keşifçiler, prob'lar, kriterler,
  sınıflandırıcılar, önceliklendiriciler, raporlayıcılar ve kanıt depoları; giriş
  noktaları (entry points) veya `register_plugins()` ile kaydedilen Python
  sınıflarıdır. [examples/plugins](examples/plugins) kurulabilir eksiksiz bir eklenti
  paketi içerir (İngilizce için Flesch, Türkçe için Ateşman okunabilirlik formülü).
* **Bilgi tabanları** — lisanslar, yapay zekâ ajanları ve durak sözcükler, profillerin
  genişletebildiği YAML verileridir (`data.licenses`, `data.ai_agents`,
  `data.stopwords`). `scripts/update_ai_agents.py` yapay zekâ ajan listesini
  ai.robots.txt'den günceller.

## Sürekli çalıştırma

[docs/deployment.md](docs/deployment.md); Source Discovery'nin Oracle Cloud Always Free
sanal makinesinde (Ampere A1 ARM64 veya AMD x86-64) systemd zamanlayıcısı veya Docker ile
ücretsiz nasıl çalıştırılacağını, boyutlandırmayı ve çalışma alanının yedeklenmesini
anlatır.

## Sorumlu kullanım

* Bulgular **insan incelemesi için kanıttır, hukuki tavsiye değildir**. Lisans ve
  kullanım koşulu tespiti sezgiseldir; resmî eserler, veritabanı hakları ve yerel mevzuat
  hukuki inceleme gerektirir.
* Site sahiplerine saygı gösterin: robots.txt desteğini açık tutun, bir iletişim adresi
  (`SD_CONTACT`) belirtin, varsayılan hız sınırlarını koruyun.
* Saklanan sayfa gövdeleri kişisel veri içerebilir. Artefaktlara ihtiyacınız yoksa
  `verification.store_bodies: false` ayarlayın, çalışma alanına erişimi kısıtlayın ve
  yargı bölgenizin saklama kurallarını (ör. KVKK, GDPR) uygulayın. Sayfa gövdeleri en son
  saklandıklarından 90 gün sonra silinir (`evidence.keep_artifacts_for`); her kaynağın en
  sonuncusu hariç ([kişisel veriler](docs/evidence.md#personal-data)). Gizlilik prob'u
  yalnızca maskelenmiş örnekler saklar.

## Belgeler

| Belge | İçerik |
|---|---|
| [docs/configuration.md](docs/configuration.md) | Profil biçimi, miras, geçersiz kılma, tüm bölümler |
| [docs/criteria.md](docs/criteria.md) | Prob'lar ve kriterler, AI opt-out sinyalleri, lisans tespiti, puanlama |
| [docs/rules.md](docs/rules.md) | İfade dili ve yapılandırılmış koşullar |
| [docs/plugins.md](docs/plugins.md) | Eklenti yazma ve paketleme |
| [docs/plugin-reference.md](docs/plugin-reference.md) | Tüm yerleşik eklentilerin otomatik üretilen başvurusu |
| [docs/evidence.md](docs/evidence.md) | Kanıt modeli, bütünlük, dışa aktarma |
| [docs/cli.md](docs/cli.md) | Komut satırı başvurusu |
| [docs/deployment.md](docs/deployment.md) | Oracle Free Tier, systemd, Docker, işletim |
| [docs/architecture.md](docs/architecture.md) | Mimari ve tasarım kararları |
| [docs/research.md](docs/research.md) | Mevcut çözümler ve standartlar araştırması |

Ayrıntılı belgeler İngilizcedir.

## Katkı

Katkılarınızı bekliyoruz — bkz. [CONTRIBUTING.md](CONTRIBUTING.md). Güvenlik açıklarını
[SECURITY.md](SECURITY.md) belgesinde anlatıldığı gibi gizli olarak bildirin.

## Lisans

Apache Lisansı 2.0 — bkz. [LICENSE](LICENSE) ve [NOTICE](NOTICE). Yapay zekâ ajan
kataloğu [ai.robots.txt](https://github.com/ai-robots-txt/ai.robots.txt) projesinden
(MIT) türetilmiştir.
