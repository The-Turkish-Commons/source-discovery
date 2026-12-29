# Koşullara uyan 1000 kaynak toplamak (sunucuda çalıştırma kılavuzu)

Bu kılavuz, The Turkish Commons profilinin **bütün koşullarına uyan** 1000 kaynağı bir
sunucuda (VPS) nasıl toplayacağınızı anlatır. İki dosya kullanılır:

* [`ttc-1000.yaml`](ttc-1000.yaml): [`profile.yaml`](profile.yaml) profilini genişletir.
  Hiçbir koşulu değiştirmez. Yalnızca sınırları yükseltir (bir çalıştırmada daha çok aday
  keşfedilir ve doğrulanır) ve keşifçilerin hangi sırayla kullanılacağını belirler.
* [`collect_qualified.py`](../../../scripts/collect_qualified.py): `source-discovery`
  komutlarını adım adım çalıştırır. Yeterli kaynak koşullara uyunca durur ve listeleri yazar.

## "Koşullara uyan" ne demek

Bir kaynak, önceliklendirici onu elememişse ve profildeki altı koşulun **hepsi** `pass`
ise sayılır:

| Koşul | Anlamı |
|---|---|
| `availability` | kaynağa ulaşılabiliyor |
| `robots` | robots.txt taranmasına izin veriyor |
| `ai_optout` | hiçbir makine-okunur yapay zekâ ret sinyali (AI opt-out) yok |
| `license` | kabul edilen açık bir lisans bulundu |
| `usage_rights` | kullanım koşulları yapay zekâ eğitimine izin veriyor |
| `language` | örneklenen metnin en az %60'ı Türkçe |

`warn` (insan incelemesi gerekir) ya da `unknown` (karar verilemedi) olan bir koşul
**uymak sayılmaz**. Böyle kaynaklar hedefe sayılmaz, ayrı bir listede (`review.csv`)
incelemeye aday olarak verilir. Bir koşulu `fail` olan kaynak hiçbir listede yer almaz.

### Web derlemleri neden sayılmaz

FineWeb, C4, mC4, MADLAD-400, OSCAR, HPLT, CulturaX gibi derlemler Common Crawl'ın taradığı
sıradan web sayfalarından oluşur. Bu sayfaların çoğu "tüm hakları saklı"dır. Derlemin
üzerindeki lisans (ODC-By, CC0) yalnızca derlemenin kendisini kapsar: sayfaların seçilmesini,
paketlenmesini, üst veriyi. İçindeki metinleri kapsamaz:

* ODC-By ve ODbL bunu kendi metinlerinde söyler (madde 2.4: lisans, veritabanındaki tek tek
  içeriklerdeki hakları kapsamaz). source-discovery bunu lisans bilgi tabanından bilir.
* OSCAR ve HPLT kartlarında metinlerin sahibi olmadıklarını, yalnızca paketlemeyi
  lisansladıklarını yazar; FineWeb ve C4, kullanımın Common Crawl'ın koşullarına da tabi
  olduğunu ekler. source-discovery bu ifadeleri kanıtıyla (alıntı ve sayfanın kopyası) saklar.
* Bu ifadeleri kartından çıkarmış kopyalar için profil, bilinen derlemleri adlarından da
  tanır (`web_crawl_corpus`: fineweb, c4, oscar, hplt, culturax, madlad, cc100 …).

Böyle bir kaynağın `license` koşulu `warn` olur: 1000'e sayılmaz, `review.csv`'de gerekçesiyle
yer alır.

### Derlemlerde arama

FineWeb-2, HPLT ve benzeri web derlemleri, içerdikleri her sayfanın adresini de saklar.
`corpus_scan_tr`, bu derlemlerin Hugging Face'teki Parquet dosyalarından bir kısmını indirip
her satırın metninde 58 ifadeyi arar ve eşleşen sayfaların sitelerini aday olarak ekler. En
çok eşleşen sayfası olan siteler önce doğrulanır. Aranan ifadeler, sayfaların koşulların
kabul ettiği bir lisansı (CC BY, CC BY-SA, CC0, kamu malı) belirtirken kullandığı
ifadelerdir: *Creative Commons Atıf 4.0 Uluslararası Lisansı*, *kaynak gösterilmek kaydıyla
serbestçe*, *licensed under CC BY 4.0* … NC ve ND lisansları aranmaz, çünkü bu siteler
zaten elenirdi.

* Dosyalar `huggingface.co`'dan (ve yönlendirdiği `*.hf.co` adresinden) parça parça
  geçici bir dosyaya indirilir, okunur ve silinir. Okumak için `pyarrow` gerekir;
  `pip install -e ".[all]"` onu da kurar.
* Her derlemden en çok `max_bytes` kadar dosya okunur (`ttc-1000.yaml`: 3 GB). Dosyalar
  bütün derleme yayılmış bir sırayla seçilir: önce ortadaki, sonra çeyrekler … Böylece
  okunan örnek derlemin yalnızca başı olmaz.
* Bir satır, metninde ifadenin kendisi geçiyorsa sayılır (büyük-küçük harf, Türkçe
  karakterler ve noktalama farkı gözetilmez).
* Satırdaki ifade lisans kanıtı **sayılmaz**. Satır, başkasının yıllar önce aldığı bir
  kopyadır, bir sayfadaki tek bir cümle de bütün siteyi lisanslamaz. Bulunan siteler her
  aday gibi kendi sayfalarında doğrulanır. Adayın kaydında hangi ifadenin, hangi derlemde,
  kaç sayfada bulunduğu ve bir alıntı yer alır.
* İndirilemeyen ya da okunamayan bir dosya uyarıyla atlanır. Bir derlemin hiçbir dosyası
  okunamazsa keşifçi hata vermiş sayılır ve sonra yeniden denenir.
* Günlükte her derlem için bir satır görünür (`moganai/mogan-turkish-web default/train:
  13 of 392 files read (878 MB), 1059454 rows, 73 matching`), sonunda da en çok sayfası
  eşleşen siteler yazılır.

Aynı ifadeleri Hugging Face Dataset Viewer ile arayan `corpus_search_tr` kapalıdır: 2026
sonunda bu derlemlerin hepsi için saatlerce "the dataset index is loading" yanıtı verdi.
Açmak için `--set discovery.discoverers.corpus_search_tr.enabled=true`.

## Nasıl çalışır

1. Bir *dalganın* keşifçilerini çalıştırır. Dalgalar, `ttc-1000.yaml` içindeki
   `vars.collect_waves` sırasıyla şunlardır:
   1. `seeds`, `zenodo_turkish`, `doaj_turkish`, `hf_turkish`,
      `hf_multilingual`, `hf_turkish_tur`, `hf_multilingual_tur` (yalnız üç harfli
      `language:tur` etiketli veri setleri), `zenodo_turkish_pub` (Zenodo'daki açık
      erişimli Türkçe yayınlar; her kayıt bir kaynak), `corpus_scan_tr`: açık platformlardaki kayıtlar ve lisansını
      belirten siteler (koşullara uyma olasılığı en yüksek olanlar; yukarıdaki
      "Derlemlerde arama" bölümü);
   2. `wikidata_public_bodies`, `commoncrawl_tr`: kamu kurumlarının siteleri (açık
      lisanslı olanı az, ama sayıları çok);
   3. `outlinks`: o ana kadar bulunan en iyi kaynaklardan verilen bağlantılar.
2. Adayları 100'erlik turlar hâlinde doğrular, sınıflandırır, önceliklendirir. Her turdan
   sonra koşullara uyanları sayar.
3. 1000'e ulaşınca durur. Ulaşamazsa bir sonraki dalgaya geçer.
4. Listeleri yazar. Bunu Ctrl-C ya da `kill` ile durdurulduğunda da yapar.

Her şey çalışma alanında saklanır. Betik istendiği an durdurulup aynı komutla yeniden
başlatılabilir, kaldığı yerden devam eder. Uzun bir çalışmayı bozabilecek durumlara karşı
şu önlemler vardır:

* İki kez doğrulanamayan (zaman aşımı, çökme) bir kaynak kenara ayrılır. Her turda yeniden
  denenip turları tıkamaz.
* Bir turdaki kaynakların neredeyse hepsine geçici bir hatayla ulaşılamazsa (ağ ya da bir
  platform çökmüşse) tur geri alınır. Kaynaklar bu yüzden "ulaşılamadı" diye harcanmaz.
  Betik 5, 15, 30 ve 60 dakika bekleyip yeniden dener. Sorun sürerse durur. Yeniden
  başlatınca kaldığı yerden devam eder.
* Hata veren bir keşifçi tek başına iki kez daha denenir. Önceki başlatmada da hata
  vermişse (ör. sunucudan erişilemeyen bir site) beklenmeden bir kez denenir ve çalışma
  sürer. Günlükte nasıl kapatılacağı yazar. Tamamlanmış bir keşif, yeniden başlatmada
  tekrarlanmaz (ayarları ya da tohum dosyası değişmediyse).
* Aynı çalışma alanını başka bir `source-discovery` çalıştırması kullanıyorsa onun bitmesi
  beklenir. Diskte 2 GB'tan az yer kalırsa betik düzenli olarak durur.
* SSH bağlantısı koparsa betik düzenli olarak durur. `nohup` ile başlatıldıysa çalışmayı
  sürdürür.

Betiğin testleri benzetilmiş bir web üzerinde çalışır. Gerçek web'de kaç kaynağın
koşullara uyacağı önceden bilinemez: 1000'e ulaşmak olası, ama garanti değil.

## Gerekenler

* Linux bir sunucu (Ubuntu 22.04/24.04 ya da Debian 12), Python 3.10 ya da üstü.
* Bellek: 2 GB önerilir. 1 GB'lık bir makinede aşağıdaki "Bellek" ayarlarını kullanın
  ve swap ekleyin.
* Disk: en az 10 GB boş yer. Her doğrulama kanıt olarak yaklaşık 0,1–0,3 MB yer tutar
  (sayfalar sıkıştırılarak saklanır). 5000 doğrulama yaklaşık 1–2 GB eder.
* Dışarıya HTTPS erişimi. API anahtarı gerekmez. `ZENODO_TOKEN` isteğe bağlıdır ve
  Zenodo'nun hız sınırını yükseltir.

## Kurulum

```bash
sudo apt update && sudo apt install -y git python3-venv tmux
git clone https://github.com/The-Turkish-Commons/source-discovery.git
cd source-discovery
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[all]"

export SD_CONTACT="https://projeniz.example/iletisim"   # kendi adresiniz: sitelere User-Agent içinde gösterilir
# export ZENODO_TOKEN="<anahtarınız>"                   # isteğe bağlı: Zenodo'nun hız sınırını yükseltir
# export HF_TOKEN="<anahtarınız>"                       # isteğe bağlı: Hugging Face'in hız sınırını yükseltir
sdisc -p examples/profiles/turkish-commons/ttc-1000.yaml config validate
```

Hugging Face anahtarı için `Read` yetkisi yeter (huggingface.co → Settings → Access Tokens →
Create new token → Read); `Write` vermeyin. Anahtarı ekranda ve komut geçmişinde görünmeden
tanımlamak, sonra denetlemek için:

```bash
read -rsp "HF_TOKEN: " HF_TOKEN; echo; export HF_TOKEN
echo "${#HF_TOKEN} karakter, başı: ${HF_TOKEN:0:3}"
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $HF_TOKEN" https://huggingface.co/api/whoami-v2
```

Gizli istemde yapıştırılan görünmez, ve çoğu terminalde Ctrl+V yapıştırmaz (Ctrl+Shift+V,
sağ tık ya da Mac'te Cmd+V). İkinci satır `hf_` ile başlayan, 30'dan uzun bir anahtar
göstermeli; üçüncü satırda `200` geçerli, `401` yanlış ya da silinmiş demektir.

`.[all]` dil tanıma, PDF ve metin çıkarma paketlerini de kurar. Kaynakların doğru
değerlendirilmesi için bunlar gereklidir.

Sunucuda `source-discovery` zaten systemd ile çalışıyorsa toplayıcıya **ayrı bir çalışma
alanı** verin (aşağıdaki `-w ~/ttc-1000`). Aynı çalışma alanında zamanlayıcı bir çalıştırma
başlatırsa toplayıcı onun bitmesini bekler. Bu çalışır, ama süreyi uzatır.

## Önce kısa bir deneme

Kurulumun ve ağın çalıştığını birkaç dakikada görmek için yalnızca tohumları kullanın:

```bash
python scripts/collect_qualified.py -p examples/profiles/turkish-commons/ttc-1000.yaml \
  -w ~/ttc-deneme --wave seeds --target 5 --batch 10 --max-rounds 1
```

Ekranda `keşif: … aday` ve `tur 1 · doğrulanan …` satırları görünmeli, `~/ttc-deneme/collected/`
altına listeler yazılmalı. Bu denemede çıkış kodunun 3 olması (hedefe ulaşılamadı)
olağandır. Amaç verim değil, kurulumun çalıştığını görmektir.

## Asıl çalışma

`nohup` ile, SSH bağlantısı kopsa da çalışmayı sürdürecek biçimde:

```bash
cd ~/source-discovery && . .venv/bin/activate
export SD_CONTACT="https://projeniz.example/iletisim"
nohup python scripts/collect_qualified.py \
  -p examples/profiles/turkish-commons/ttc-1000.yaml -w ~/ttc-1000 >> ~/ttc-1000.log 2>&1 &
```

Ya da `tmux` içinde, çıktıyı hem ekranda görüp hem günlüğe yazarak:

```bash
tmux new -s ttc
cd ~/source-discovery && . .venv/bin/activate
export SD_CONTACT="https://projeniz.example/iletisim"
python scripts/collect_qualified.py -p examples/profiles/turkish-commons/ttc-1000.yaml -w ~/ttc-1000 2>&1 | tee -ia ~/ttc-1000.log
```

`Ctrl-b d` ile ayrılın, `tmux attach -t ttc` ile geri dönün. tmux penceresini kapatmak
çalışmayı düzenli olarak durdurur.

### İzleme

```bash
tail -f ~/ttc-1000.log
python scripts/collect_qualified.py -p examples/profiles/turkish-commons/ttc-1000.yaml -w ~/ttc-1000 --status
```

Her turdan sonra bir satır yazılır:

```text
[14:02:11] tur 7 · doğrulanan 684 · uygun 152/1000 (%15) · incelemeye aday 301 · bekleyen 4210 · hata 3 · bu turda +21 uygun
```

Uzun bir adım sürerken günlüğe on dakikada bir `çalışıyor (40. dakika): doğrulanan …, bekleyen …`
biçiminde bir satır düşer.
`--status` ve `--export-only` ağa çıkmaz. Çalışma sürerken de kullanılabilirler.
`--export-only`, o ana kadar bulunanlarla listeleri yeniden yazar.

### Durdurma ve devam

```bash
kill $(pgrep -f collect_qualified.py)   # ya da ön plandaysa Ctrl-C
```

Betik, çalışan adıma durmasını söyler. Adım kanıtlarını kapatır (bu birkaç dakika
sürebilir), sonra listeler yazılır. Devam etmek için aynı komutu yeniden çalıştırın.
Daha önce tamamlanan keşifler atlanır (`--rediscover` hepsini, `--rediscover corpus_scan_tr`
yalnızca adı verileni yeniden yaptırır), doğrulanmış kaynaklar yeniden doğrulanmaz.

### Koşullar değişince (güncelleme sonrası)

`git pull` source-discovery'ye yeni koşul ya da lisans bilgisi getirdiyse, profili
değiştirdiyseniz ya da başka bir `--set` verdiyseniz, betik başlarken bunu fark eder.
Kaldığı yerden devam etmeden önce doğrulanmış kaynakları **saklı kanıtlarıyla bir kez yeniden
değerlendirir** (`source-discovery rescore`). Sayfalar yeniden indirilmez; birkaç bin kaynak
birkaç dakika sürer. Günlükte şöyle görünür:

```text
koşullar ya da source-discovery değişti: doğrulanmış 2400 kaynak saklı kanıtlarıyla yeniden değerlendiriliyor (sayfalar yeniden indirilmez)
  yeniden değerlendirildi: uygun 1000 → 930, incelemeye aday 600 → 670
```

Ardından eksilenlerin yerini doldurmak için doğrulamaya devam eder. Çalışan bir toplayıcıyı
güncellemek için:

```bash
kill $(pgrep -f collect_qualified.py)        # düzenli durur, listeleri yazar
while pgrep -f collect_qualified.py > /dev/null; do sleep 5; done   # durmasını bekler
cd ~/source-discovery && git pull && . .venv/bin/activate
export SD_CONTACT="https://projeniz.example/iletisim"
nohup python scripts/collect_qualified.py \
  -p examples/profiles/turkish-commons/ttc-1000.yaml -w ~/ttc-1000 >> ~/ttc-1000.log 2>&1 &
```

## Çıktılar

`~/ttc-1000/collected/` dizinine yazılır:

| Dosya | İçerik |
|---|---|
| `qualified.csv` | koşulların hepsine uyan en iyi 1000 kaynak, puana göre |
| `qualified.jsonl` | aynı kaynaklar, her koşulun durumu, iletisi ve dayandığı kanıt kimlikleriyle |
| `qualified-extra.csv` | hedefin ötesinde koşullara uyan kaynaklar (varsa) |
| `review.csv` | hiçbir koşulu `fail` olmayan ama en az biri `warn` ya da `unknown` olan kaynaklar (hedefe sayılmaz) |
| `summary.md` | sayılar, koşul başına sonuçlar, keşifçi, lisans ve tür dağılımları |

CSV sütunlarından bazıları:

* `score`, `tier`: önceliklendiricinin puanı.
* `license`, `license_family`, `license_confidence`.
* `language_score`: örneklenen metindeki Türkçe payı.
* `text_bytes`: metin miktarı.
* `discovered_by`: kaynağı bulan keşifçi.
* `review_reasons`: incelemeye adaylarda `pass` olmayan her koşulun iletisi. Örneğin bir web
  derlemi için `license: CC0-1.0 (public_domain) covers the compilation, not the works in it: …`.
* `last_error`: incelemeye adaylarda kararın neden verilemediği. Örneğin `transient: …`
  ile başlayan bir değer, sitenin geçici olarak ulaşılamadığını gösterir. Böyle bir site
  bir gün sonra yeniden denenir.
* `<koşul>.status`: her kriterin sonucu.

Bir kaynağın tam açıklaması ve kanıtları:

```bash
sdisc -p examples/profiles/turkish-commons/ttc-1000.yaml -w ~/ttc-1000 sources show <adres>
sdisc -p examples/profiles/turkish-commons/ttc-1000.yaml -w ~/ttc-1000 evidence verify
```

## Çıkış kodları

| Kod | Anlamı |
|---|---|
| 0 | hedefe ulaşıldı |
| 3 | hedefe ulaşılmadan durdu: dalgalar bitti ya da bir sınır (`--max-rounds`, `--max-hours`, disk) doldu |
| 1 | bir komut tekrar tekrar başarısız oldu ya da ağ uzun süre yok (günlükteki son satırlara bakın) |
| 2 | kullanım ya da yapılandırma hatası |
| 130 / 143 / 129 | Ctrl-C / SIGTERM / SIGHUP ile durduruldu |

1 ya da 3 ile biten bir çalışma, sorun giderildikten sonra aynı komutla sürdürülebilir.

## Süre, bellek, disk

**Süre.** Hız, donanımla değil nezaket kurallarıyla sınırlıdır. Aynı siteye iki istek
arasında 2 saniye beklenir. Hugging Face veri setlerinin hepsi aynı adreste
(`huggingface.co`) bulunur. Bir veri seti bu adrese 1–4 istek yapar, bu da saatte
yaklaşık 450–1800 veri seti eder. Farklı sitelere ise paralel gidilir. Tüm çalışmanın
birkaç saatten bir-iki güne kadar sürmesini bekleyin. Süreyi sınırlamak için `--max-hours`
kullanın. Bekleme süresini kısaltmak (`--set http.per_host_delay=1`) siteleri daha sık
yoklar. Bunu yalnızca platformların kurallarına uyduğundan eminseniz yapın.

Derlemlerde arama (`corpus_scan_tr`) üç derlemden en çok 3'er GB dosya indirip okur.
Küçük bir sunucuda bu birinci dalganın başında 30–60 dakika sürer.

İkinci dalgadaki Common Crawl dizini (`commoncrawl_tr`), dizin sunucusuna sorulmadan dizinin
kendi dosyalarından (`data.commoncrawl.org`) okunur: dizinde her alan adı kalıbının hangi
bloklarda olduğu `cluster.idx` dosyasından bulunur, bloklar (her biri yaklaşık 3000 kayıt) parça
parça indirilip açılır. Her kalıbın dizinine yayılmış en çok 15 blok okunur. Altı kalıp birkaç
dakika sürer. Günlükte her kalıp için bir satır görünür (`*.gov.tr: 15 of 15 index pages read
(spread over 105), 44023 captures, 36086 kept`). Okunamayan blok yarıdan azsa keşif tamamlanmış
sayılır. Dizin sunucusunu kullanmak için (2026 sonunda çoğu isteğe 504 veriyordu):
`--set discovery.discoverers.commoncrawl_tr.params.source=index`.

**Bellek.** `ttc-1000.yaml` aynı anda 8 kaynak doğrular. Bu ayarla en yüksek bellek
kullanımı 1 GB'a yaklaşabilir. Günlükte `SIGKILL` görürseniz bellek yetmemiştir. 1 GB'lık
bir makinede [küçük makine ayarlarını](../../../docs/deployment.md#sizing) kullanın ve
swap ekleyin:

```bash
python scripts/collect_qualified.py -p examples/profiles/turkish-commons/ttc-1000.yaml -w ~/ttc-1000 \
  --set verification.concurrency=2 --set verification.extraction.concurrency=1 \
  --set verification.extraction.memory_mb=512 --set http.cache_mb=16
```

**Disk.** Doğrulama başına yaklaşık 0,1–0,3 MB sayfa arşivi ve 40 KB kanıt kaydı tutulur.
Keşfin okuduğu API yanıtları da kanıt olarak saklanır. Diskte 2 GB'tan az yer kalınca
betik düzenli olarak durur (`--min-free-gb`). Yer açıp aynı komutla devam edin.

## Hedefe ulaşılamazsa

Günlük `hedefe ulaşılamadı` diye biter ve çıkış kodu 3 olur. `summary.md`, koşul başına
sonuçlarla hangi koşulun en çok kaynağı elediğini gösterir. Şunları deneyebilirsiniz:

* **Ertesi gün yeniden çalıştırmak.** Geçici bir hatayla ulaşılamayan kaynaklar
  (`summary.md` içindeki "geçici bir hatayla ulaşılamayan" satırı) bir gün sonra yeniden
  denenir. Hâlâ hata veren keşifçiler de yeniden çalıştırmada yeniden denenir.
* **Tohum eklemek.** [`seeds.txt`](seeds.txt) dosyasına lisansını açıkça belirten Türkçe
  siteler ekleyin. Dosya değiştiği için tohum keşfi yeniden yapılır.
* **DergiPark'ı açmak.** İhtiyacınız olan dergilerin OAI-PMH uç noktalarını denetledikten
  sonra: `--set discovery.discoverers.dergipark_oai.enabled=true`.
* **İnceleme listesine bakmak.** `review.csv` içindeki kaynakların lisansını ya da kullanım
  koşullarını bir kişi doğrulayabilir. Betik bunları hiçbir zaman hedefe saymaz.
* `archive_turkish` keşifçisini açmak (`--set discovery.discoverers.archive_turkish.enabled=true`)
  yalnızca inceleme listesini büyütür. Internet Archive'a yükleyenin beyan ettiği lisansa
  bir kişi doğrulayana kadar güvenilmez, bu yüzden bu kayıtlar `license` koşulunu geçemez.

Koşulları gevşetmek (ör. `--gate` ile daha az koşul vermek), "koşullara uyan" tanımını
değiştirir. Hangi koşulların kullanıldığı her zaman `summary.md` dosyasının başında yazar.

## Sorun giderme

| Günlükte | Ne yapmalı |
|---|---|
| `bu çalışma alanında başka bir toplayıcı çalışıyor` | aynı çalışma alanında ikinci bir toplayıcı başlatılmış: `pgrep -f collect_qualified.py` |
| `çalışma alanını başka bir source-discovery çalıştırması kullanıyor` | zamanlayıcı ya da elle başlatılmış bir çalıştırma bitene kadar beklenir. Ayrı bir çalışma alanı (`-w`) kullanın |
| `komut SIGKILL ile sonlandırıldı` | bellek yetmedi: yukarıdaki "Bellek" ayarları |
| `kaynaklara art arda … turdur ulaşılamıyor` | ağ ya da platformlar uzun süredir yanıt vermiyor: bağlantıyı denetleyip yeniden çalıştırın |
| `hâlâ hata veren keşifçiler` | bir platformun API'si hata verdi. Yeniden çalıştırmada yalnızca o keşifçi denenir |
| `önceki başlatmada da hata verdi, beklemeden geçiliyor` | keşifçinin sitesine bu sunucudan ulaşılamıyor olabilir (ör. `data.ibb.gov.tr`). İletideki `--set discovery.discoverers.<ad>.enabled=false` ile kapatabilirsiniz |
| `cannot be searched, skipped` | derlem araması bir veri setini atladı: veri seti kaldırılmış, erişimi kısıtlı (`HF_TOKEN` gerekir) ya da Dataset Viewer'da aranamıyor. Diğerleri aranmaya devam eder |
| `the Dataset Viewer asks to slow down` | Hugging Face'in hız sınırına gelindi: arama bekler ve aynı sayfayı yeniden sorar. Sık görülürse `HF_TOKEN` tanımlayın (huggingface.co'da ücretsiz bir hesapla: Settings → Access Tokens, `read` yetkisi yeter) |
| `no dataset can be searched` | derlem araması hiçbir veri setinde arama yapamadı (adres, anahtar ya da veri setleri değişmiş olabilir; sebep satırda yazar). Hata sayılır: toplayıcı aramayı bir sonraki başlatmada yeniden dener |
| `the token in HF_TOKEN was refused` | Hugging Face anahtarı kabul etmedi (yanlış yazılmış, süresi geçmiş ya da silinmiş). Derlem araması anahtarsız sürer, ama hız sınırı düşük kalır: yeni bir `Read` anahtarı alın |
| `searches not done after two tries, skipped` | derlem araması bir veri setinin birkaç aramasını iki denemede de yapamadı (çoğu zaman zaman aşımı). Diğer aramaların sonuçları kullanılır; sık görülürse `HF_TOKEN` tanımlayın |
| `commoncrawl_tr: *.gov.tr: page 7 of 105: HTTP 504` ya da `no answer in 60 s` | Common Crawl'ın dizin sunucusu yoğun: o sayfa atlanır. Bir kalıbın sayfalarının yarısından fazlası okunamazsa ya da art arda iki istek başarısız olursa (kalan sayfalar ve kalıplar sorulmaz) bu bir hatadır: toplayıcı keşfi bir sonraki başlatmada yeniden dener |
| `ayrıldı (2 kez doğrulanamadı)` | doğrulaması iki kez çöken bir kaynak kenara ayrıldı (`summary.md`: "doğrulanamayan") |
| `diskte yer azaldı` | yer açın ve yeniden çalıştırın |
| `yapılandırma hatası` | iletideki seçeneği ya da profili düzeltin |

## TTC politikasına göre çalıştırma

`ttc-1000.yaml` profilin koşullarına uyan her kaynağı sayar: açık lisans, yapay zekâ
eğitimine izin, Türkçe. TTC'nin kendi içerik politikası (TTC deposunda
`docs/content-policy.md`) daha dardır. 2026-12-28'de toplanan 1.500 kaynaktan yaklaşık 75'i
TTC'ye uydu, çünkü çoğu MIT ya da Apache lisanslı veya başka metinleri kopyalayan Hugging Face
veri setleriydi.

[`ttc-policy.yaml`](ttc-policy.yaml) yalnızca TTC'nin başka bir karar gerekmeden
alabileceği kaynakları sayar:

* Lisans CC0 1.0, CC BY ya da CC BY-SA (2.0–4.0) olmalı. MIT, Apache, GFDL ya da yalnızca
  kamu malı işareti incelemeye düşer.
* Veri setleri incelemeye düşer: TTC bir derlemin metinlerini ancak yükleyenin kendi metniyse
  alır.
* Web siteleri incelemeye düşer: bir alan adı TTC'ye ancak proje sahibinin alan adı
  incelemesinden sonra girer. DOAJ'da bulunan dergiler, TTC'nin dergileri gibi makale makale
  alındığı için sayılır.
* TTC'nin zaten aldığı kaynaklar ve DergiPark'taki dergiler incelemeye düşer.

Keşif de farklıdır: Zenodo'da yalnızca bu lisanslardaki açık erişimli Türkçe yayınlar
(2026-12-28'de yaklaşık 13.000 kayıt) ve DOAJ'daki Türkçe dergiler aranır. Kendi çalışma
alanıyla çalıştırın:

```bash
nohup python3 scripts/collect_qualified.py -p examples/profiles/turkish-commons/ttc-policy.yaml \
  -w ~/ttc-policy --target 1000 >> ~/ttc-policy.log 2>&1 &
```

Zenodo kayıtları aynı sunucudan tek tek doğrulandığı için 1000 kaynak birkaç saat sürer.

### 10.000 kaynak (v0.2.6)

[`ttc-v026.yaml`](ttc-v026.yaml) aynı kurallarla değerlendirir, ama daha geniş arar:

* Zenodo'daki bu lisanslı açık erişimli Türkçe yayınların hepsi. Zenodo bir aramada en çok
  10.000 sonuç verir; 2026-12-29'da 13.416 kayıt vardı, bu yüzden arama yayın yılına göre
  dörde bölünür.
* Hiç dil belirtmeyen ama başlığında Türkçe sözcükler geçen kayıtlar (yaklaşık 5.000). Dil
  ölçütü her belgeyi yine okur.
* DOAJ'daki Türkçe dergiler.

Daha önce alınan ya da değerlendirilen kaynaklar bir dışlama dosyasıyla dışarıda kalır
(`discovery.exclude_uri_files`, satır başına bir adres). Zenodo jetonsuz dakikada 30 isteğe izin
verir; aynı sunucuda TTC'nin Zenodo'dan indirmesi sürerken bu profil zenodo.org'a 3 saniyede bir
istek gönderir. İndirme bitince `--set 'http.host_delays={"zenodo.org": 2}'` ile yeniden
başlatılabilir.

## Uyarı

Bulgular insan incelemesi için kanıttır, hukuki tavsiye değildir. Lisans, kullanım koşulu
ve yapay zekâ ret sinyali tespiti sitelerin yayımladıklarına dayanan sezgisel
yöntemlerdir. Resmî eserler (FSEK m.31), veritabanı hakları, KVKK ve her sitenin kendi
koşulları ayrıca değerlendirilmelidir.
