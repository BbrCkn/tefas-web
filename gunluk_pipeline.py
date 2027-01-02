"""
gunluk_pipeline.py
---------------------
Her gun otomatik calisacak ana betik. Sirasiyla:
1. TEFAS'tan bugunun fiyatlarini ceker
2. Fiyat gecmisini gunceller (yeni gunu ekler, en eskiyi atar -- 255 gunluk
   pencere korunur)
3. 6 donemsel getiriyi sabitler.json'daki katsayilarla (su an hepsi 1) toplayip
   Z skorunu uretir (2026-10-01'den itibaren: risk metrikleri, Sortino, periyod yok)
4. Tema kumelemeyi (TemaOlustur) calistirir
5. Sirala, dunku sirayi kaydet, docs/data.json'i yazar (dashboard'un
   okudugu dosya)

Bu betik Babur'un mudahalesine gerek kalmadan GitHub Actions tarafindan
her gun calistirilacak.
"""

import json
import os
import datetime
from pathlib import Path

import numpy as np
import requests
from zoneinfo import ZoneInfo
from pytefas import Crawler, TefasAPIError, TefasRateLimitError

from puanlama_metrikleri import (
    donemsel_getiriler, puanlama_motoru,
)
from tema_kumeleme import tema_olustur
import bbr_hesap

try:
    import openpyxl
except ImportError:
    openpyxl = None

KOK = Path(__file__).parent
GUN_SAYISI = 255

# --- FAZ 1 KAPSAM SINIRI ---
# Babur'un talebiyle: once sadece fiyat cekme + skor + siralama + tema +
# data.json (goruntu) kismi dogru calissin, o dogrulandiktan sonra emir
# motoru (AL/SAT islemleri) tekrar acilacak. False iken bekleyen_emirler.json
# HIC DOKUNULMADAN oldugu gibi kalir (ne islenir ne silinir) -- Faz 2'de
# True yapildiginda kaldigi yerden islenmeye devam eder.
EMIR_MOTORU_AKTIF = True

# Serenity (Cenker) katsayi senkronu. False iken sabitler.json'daki degerler
# (donemsel_katsayilar vb.) HIC DEGISMEZ, pipeline bunlarla
# calisir. Nedeni: Serenity katsayilari DE ciktisi ve walk-forward testte baseline'i
# gecemedi (2026-10-01). Tekrar acmak icin True yap.
SERENITY_SENKRON_AKTIF = False

SERENITY_PARAMETERS_URL = (
    "https://firebasestorage.googleapis.com/v0/b/serenity-go.firebasestorage.app/"
    "o/public%2Fparameters.json?alt=media"
)


def serenity_katsayilarini_guncelle(sabitler: dict) -> dict:
    """
    Cenker'in Serenity sisteminin gunluk (hafta ici ~11:18 TR'de yenilenen),
    auth gerektirmeyen public API'sinden donemsel katsayilari + Sortino
    periyodu/agirligini ceker ve sabitler.json'a yazar.

    SIRALAMA: main() icinde fiyat cekme/skor hesaplamadan ONCE cagrilir --
    once katsayilar guncellensin, skor hesabi ONDAN SONRA o katsayilarla
    yapilsin diye.

    Basarisiz olursa (network hatasi, timeout, bozuk/eksik JSON, mantiksiz
    deger) sabitler'e HIC DOKUNMAZ ve oldugu gibi geri doner -- boylece o
    gunku pipeline calismasi otomatik olarak EN SON BASARILI senkronun
    degerleriyle devam eder (ayri bir cache dosyasina gerek yok, sabitler.json
    zaten her basarili senkronda guncellenip commit'lendigi icin kendisi
    "son bilinen iyi deger" gorevini goruyor).
    """
    try:
        # Cache-busting: Firebase Storage/CDN katmaninda bu sabit URL'nin
        # eski icerigi cache'lemis olma ihtimaline karsi her istekte
        # degisen bir sorgu parametresi ekleniyor (2026-09-19: generated_at
        # gunlerdir 2026-09-09'da donuk kaliyordu, fetch'in kendisi hata
        # vermeden basariyla calisiyordu -- ya CDN cache ya da Cenker
        # tarafinda public/parameters.json'un fiilen guncellenmemesi
        # ihtimali var; bu sadece ilkini bertaraf etmeye yonelik).
        cache_buster = f"&_cb={int(datetime.datetime.now().timestamp())}"
        yanit = requests.get(
            SERENITY_PARAMETERS_URL + cache_buster,
            headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
            timeout=10,
        )
        yanit.raise_for_status()
        veri = yanit.json()
        w = veri["weights"]
        yeni_dk = {
            "gunluk": float(w["1D"]),
            "haftalik": float(w["1W"]),
            "aylik": float(w["1M"]),
            "uc_aylik": float(w["3M"]),
            "alti_aylik": float(w["6M"]),
            "yillik": float(w["1Y"]),
        }
        yeni_periyod = int(round(float(w["Sortino Period"])))
        yeni_sortino_agirlik = float(w["Sortino Weight"])
        if yeni_periyod <= 1 or any(v < 0 for v in yeni_dk.values()) or yeni_sortino_agirlik < 0:
            raise ValueError(f"Serenity'den gelen degerler mantiksiz: {w}")
    except Exception as e:
        print(f"[Serenity UYARI] Katsayilar cekilemedi, sabitler.json'daki "
              f"mevcut (bir onceki basarili senkrondan kalma) degerlerle "
              f"devam ediliyor: {e}")
        return sabitler

    sabitler = {
        **sabitler,
        "donemsel_katsayilar": yeni_dk,
        "periyod": yeni_periyod,
        "sortino_agirlik": yeni_sortino_agirlik,
        "serenity_generated_at": veri.get("generated_at"),
    }
    kaydet(sabitler, "sabitler.json")
    print(f"[Serenity] Katsayilar guncellendi (generated_at={veri.get('generated_at')}): "
          f"donemsel={yeni_dk}, periyod={yeni_periyod}, "
          f"sortino_agirlik={yeni_sortino_agirlik}")
    return sabitler


def bildirim_gonder(mesaj: str) -> None:
    """ntfy.sh uzerinden telefona bildirim yollar. NTFY_TOPIC (GitHub Secret)
    tanimli degilse sessizce atlar; hata olursa pipeline'i ASLA durdurmaz."""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return
    try:
        requests.post(f"https://ntfy.sh/{topic}",
                      data=mesaj.encode("utf-8"),
                      headers={"Title": "TEFAS"}, timeout=10)
        print(f"[Bildirim] gonderildi: {mesaj}")
    except Exception as e:
        print(f"[Bildirim UYARI] gonderilemedi: {e}")


def tarih_tr(t: str) -> str:
    """'2026-11-10' -> '10.11.2026'"""
    return datetime.date.fromisoformat(t).strftime("%d.%m.%Y")


def eksik_metni(eksik: list, en_fazla: int = 8) -> str:
    s = ", ".join(eksik[:en_fazla])
    return s + (f" +{len(eksik) - en_fazla}" if len(eksik) > en_fazla else "")


def durum_bildir(tarih: str, eksik: list, yeni_gun_var_mi: bool, deneme_no, kp_fonlar=()) -> None:
    """Gun sonu/tamamlanma bildirimi (sadece 1-5. deneme -- elle tetiklemede gitmez).

    - Gun ILK KEZ tamamlandiysa (yeni_gun_var_mi) "tamamlandi" gider; hangi denemede
      olursa olsun. Sonraki denemelerde yeni gun olmadigi icin tekrar mesaj GITMEZ.
    - 1./2./3./4. denemede eksik varsa mesaj zaten erken cikista ("tamamlanmadi") gonderilir.
    - 5. denemede (14:00, SON deneme) eksikle bitiyorsa
      "ABC eksik manuel guncelleme gerekli" gider. Ayni gunun tekrar calistirmasi
      olsa bile (yeni_gun_var_mi False) bu uyari GIDER, cunku eksik hala suruyor
      ve o gun icin baska otomatik sans kalmadi.
    - Tatil (TEFAS bugun yeni veri yayinlamadi): sadece 5. denemede bilgi mesaji."""
    if deneme_no not in (1, 2, 3, 4, 5):
        return
    bugun = datetime.datetime.now(ZoneInfo("Europe/Istanbul")).date().isoformat()
    if tarih != bugun:
        if deneme_no == 5:
            bildirim_gonder(f"{tarih_tr(bugun)} için TEFAS'ta yeni veri yok "
                            f"(son veri: {tarih_tr(tarih)})")
        return
    # Yalnizca piyasasi kapali fonlar eksikse manuel islem gerekmez
    if eksik and deneme_no == 5 and all(k in kp_fonlar for k in eksik):
        bildirim_gonder(f"{tarih_tr(tarih)} Güncelleme tamamlandı. "
                        f"Piyasa kapalı (KP): {eksik_metni(eksik)}")
        return
    if eksik and deneme_no == 5:
        bildirim_gonder(f"{tarih_tr(tarih)} {eksik_metni(eksik)} eksik "
                        f"manuel güncelleme gerekli")
        return
    if not yeni_gun_var_mi:
        return  # gun daha once tamamlanmis, o zaman bildirim gitti
    if eksik:
        bildirim_gonder(f"{tarih_tr(tarih)} Güncelleme eksik tamamlandı. "
                        f"Eksik: {eksik_metni(eksik)}")
    else:
        bildirim_gonder(f"{tarih_tr(tarih)} Güncelleme tamamlandı")


def bugunun_tarihi_veya_son_is_gunu() -> str:
    bugun = datetime.date.today()
    while bugun.weekday() >= 5:
        bugun = bugun - datetime.timedelta(days=1)
    return bugun.strftime("%Y-%m-%d")


def yeni_fon_gecmisini_cek(kod: str, gun_sayisi: int = GUN_SAYISI):
    """Yeni eklenen bir fon icin gecmis fiyat serisini TEFAS'tan ceker.
    Donus: (fon_adi, fiyatlar_listesi_yeniden_eskiye) ya da (None, None)."""
    bugun = datetime.date.today()
    baslangic = bugun - datetime.timedelta(days=int(gun_sayisi * 1.5))  # hafta sonlari icin pay
    tefas = Crawler()
    df = tefas.fetch(baslangic.strftime("%Y-%m-%d"), bugun.strftime("%Y-%m-%d"),
                      columns="info", kind="YAT", fund_code=kod)
    kayitlar = json.loads(df.to_json(orient="records"))
    if not kayitlar:
        return None, None
    # tarihe gore yeniden eskiye sirala
    kayitlar.sort(key=lambda k: k.get("date", ""), reverse=True)
    fiyatlar = [k.get("price", 0.0) for k in kayitlar][:gun_sayisi]
    ad = kayitlar[0].get("fund_name")
    if len(fiyatlar) < gun_sayisi:
        # yetersiz gecmis (yeni kurulmus fon olabilir) -- ilk degerle doldur
        doldurma = fiyatlar[-1] if fiyatlar else 0.0
        fiyatlar = fiyatlar + [doldurma] * (gun_sayisi - len(fiyatlar))
    return ad, fiyatlar


def yukle(dosya):
    with open(KOK / dosya, encoding="utf-8") as f:
        return json.load(f)


def tarihte_fiyat(tarihler, fiyatlar, hedef_tarih):
    """tarihler (en yeniden eskiye siralı) icinde hedef_tarih'e esit ya da
    ondan once gelen ilk (en yakin) fiyati dondurur. Bulunamazsa None."""
    for i, t in enumerate(tarihler):
        if t and t <= hedef_tarih:
            return fiyatlar[i]
    return None


def ay_yil_baslangici(tarih_str):
    """'YYYY-MM-DD' -> (ay_baslangici, yil_baslangici)ayni formatta."""
    yil, ay = tarih_str[:4], tarih_str[5:7]
    return f"{yil}-{ay}-01", f"{yil}-01-01"


def is_gunu_ekle(tarih_str, gun_sayisi, tatil_gunleri=()):
    """tarih_str ('YYYY-MM-DD') uzerine gun_sayisi kadar IS GUNU (hafta
    sonu haric) ekler. Valor hesaplamasi icin (resmi tatiller dahil
    edilmiyor, yaklasik bir tahmindir)."""
    tarih = datetime.date.fromisoformat(tarih_str)
    kalan = int(gun_sayisi)
    while kalan > 0:
        tarih += datetime.timedelta(days=1)
        if tarih.weekday() < 5 and tarih.isoformat() not in tatil_gunleri:  # hafta ici ve tatil degil
            kalan -= 1
    return tarih.strftime("%Y-%m-%d")


def eksik_gunu_excelden_doldur(fon_listesi: dict, fiyat_gecmisi: dict) -> None:
    """Babur'un TEFAS'tan elle okuyup 'eksik_gun_manuel.xlsx' sablonuna
    girdigi bir gunu price_history.json'a isler. Kod bilmedigi icin JSON
    yerine Excel kullaniyor. Islem basariyla bitince (ya da tarih zaten
    mevcutsa) sablondaki Tarih ve Fiyat hucreleri otomatik bosaltilir --
    ayni dosya bir sonraki eksik gun icin tekrar kullanilabilir."""
    yol = KOK / "eksik_gun_manuel.xlsx"
    if not yol.is_file():
        return
    if openpyxl is None:
        print("UYARI: openpyxl kurulu degil, eksik_gun_manuel.xlsx islenemedi.")
        return

    wb = openpyxl.load_workbook(yol)
    ws = wb["Eksik Gun"] if "Eksik Gun" in wb.sheetnames else wb.active
    hedef_tarih = str(ws["B9"].value or "").strip()
    if not hedef_tarih:
        return  # sablon bos, yapilacak bir sey yok

    HDR_ROW = 11
    try:
        datetime.date.fromisoformat(hedef_tarih)
        gecerli_tarih = True
    except ValueError:
        print(f"UYARI: eksik_gun_manuel.xlsx'teki tarih ('{hedef_tarih}') "
              f"YYYY-AA-GG formatinda degil, islem yapilmadi ama sablon temizlendi.")
        gecerli_tarih = False

    if gecerli_tarih:
        if hedef_tarih in fiyat_gecmisi["tarihler"]:
            print(f"eksik_gun_manuel.xlsx: {hedef_tarih} zaten fiyat gecmisinde var, atlaniyor.")
        else:
            fiyatlar_girilen = {}
            r = HDR_ROW + 1
            while ws.cell(row=r, column=1).value:
                kod = str(ws.cell(row=r, column=1).value).strip()
                deger = ws.cell(row=r, column=3).value
                if deger not in (None, "") and kod in fon_listesi:
                    try:
                        fiyatlar_girilen[kod] = float(deger)
                    except (TypeError, ValueError):
                        print(f"  UYARI: {kod} icin gecersiz fiyat ('{deger}'), atlandi.")
                r += 1

            # tarihler azalan (yeniden eskiye) sirali -- hedef_tarih'in
            # gitmesi gereken indeksi bul (ayni mantik eksik_gun_doldur.json ile)
            ekleme_idx = len(fiyat_gecmisi["tarihler"])
            for i, t in enumerate(fiyat_gecmisi["tarihler"]):
                if t < hedef_tarih:
                    ekleme_idx = i
                    break
            fiyat_gecmisi["tarihler"].insert(ekleme_idx, hedef_tarih)
            fiyat_gecmisi["tarihler"] = fiyat_gecmisi["tarihler"][:GUN_SAYISI]
            for kod in fon_listesi:
                seri = fiyat_gecmisi["fiyatlar"].get(kod, [0.0] * GUN_SAYISI)
                komsu = seri[ekleme_idx] if ekleme_idx < len(seri) else (
                    seri[ekleme_idx - 1] if ekleme_idx > 0 and ekleme_idx - 1 < len(seri) else 0.0)
                doldurulacak = fiyatlar_girilen.get(kod, komsu)
                seri.insert(ekleme_idx, doldurulacak)
                fiyat_gecmisi["fiyatlar"][kod] = seri[:GUN_SAYISI]
            kaydet(fiyat_gecmisi, "price_history.json")
            eksik_sayisi = len(fon_listesi) - len(fiyatlar_girilen)
            print(f"eksik_gun_manuel.xlsx: {hedef_tarih} eklendi -- {len(fiyatlar_girilen)} fon "
                  f"Excel'den girilen gercek fiyatla, {eksik_sayisi} fon komsu gunun fiyatiyla "
                  f"(indeks {ekleme_idx}).")

    # sablonu temizle -- Tarih ve tum Fiyat hucreleri bosalsin, bir sonraki
    # eksik gun icin ayni dosya tekrar kullanilabilsin
    ws["B9"] = None
    r = HDR_ROW + 1
    while ws.cell(row=r, column=1).value:
        ws.cell(row=r, column=3).value = None
        r += 1
    wb.save(yol)


def tatilleri_yukle() -> dict:
    """tatiller.json yoksa ya da bozuksa bos doner -- pipeline eskisi gibi calisir."""
    try:
        return yukle("tatiller.json")
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as e:
        print(f"[Tatil UYARI] tatiller.json okunamadi, tatil kontrolu yapilmiyor: {e}")
        return {}


def piyasa_kapali_mi(kod: str, tarih: str, tatiller: dict) -> bool:
    """Fonun bagli oldugu yabanci piyasa veri tarihinde ya da bir onceki hafta
    ici gunde (yabanci fon fiyati bir gun geriden gelebilir) kapali miydi?"""
    onceki = datetime.date.fromisoformat(tarih) - datetime.timedelta(days=1)
    while onceki.weekday() >= 5:
        onceki -= datetime.timedelta(days=1)
    gunler = {tarih, onceki.isoformat()}
    return any(gunler & set(tatiller.get(p, []))
               for p in tatiller.get("fon_piyasa", {}).get(kod, []))


def kaydet(veri, dosya):
    with open(KOK / dosya, "w", encoding="utf-8") as f:
        json.dump(veri, f, ensure_ascii=False, indent=1)


def eksik_gunleri_bul(tarihler: list, yoksayilanlar: list = (), en_fazla: int = 10) -> list:
    """price_history.json'daki tarih dizisinde (en yeniden en eskiye dogru
    sirali) hafta ici oldugu halde atlanmis gunleri tespit eder. Sadece
    hafta sonlarini eler; resmi tatiller nedeniyle TEFAS'in zaten
    yayinlamadigi gunler burada da 'eksik' olarak gorunebilir -- bu
    yanlis alarm degil, sadece TEFAS o gun veri yayinlamadiysa gercekten
    doldurulacak bir sey olmadigi anlamina gelir. Kullanici arayuzden
    boyle bir gunu 'yoksay' dediginde tarih eksik_gun_yoksay.json'a
    eklenir ve bundan sonra kalici olarak listeye hic girmez. En guncel
    en_fazla kaydi doner (cok eski bosluklarla listeyi sismemek icin)."""
    if len(tarihler) < 2:
        return []
    yoksay_set = set(yoksayilanlar)
    eksikler = []
    for i in range(len(tarihler) - 1):
        sonraki = datetime.date.fromisoformat(tarihler[i])   # daha yeni
        onceki = datetime.date.fromisoformat(tarihler[i + 1])  # daha eski
        gun = onceki + datetime.timedelta(days=1)
        while gun < sonraki:
            if gun.weekday() < 5 and gun.isoformat() not in yoksay_set:  # 0=Pzt ... 4=Cuma, hafta ici
                eksikler.append(gun.isoformat())
            gun += datetime.timedelta(days=1)
    eksikler.sort(reverse=True)
    return eksikler[:en_fazla]


def bugunku_fiyatlari_cek(fon_kodlari: set, tarih: str):
    """TEFAS'tan o gune ait tum fon fiyatlarini ceker, sadece takip
    listemizdeki fonlari dondurur: (fiyatlar_dict, tefas_tarihi).
    tefas_tarihi, TEFAS'in kendi dondurdugu 'date' alanindan okunur --
    yerel tarih tahminine guvenilmez (hafta sonu/tatil/henuz yayinlanmamis
    veri durumlarinda yanlis olabilir)."""
    tefas = Crawler()
    df = tefas.fetch(tarih, columns="info", kind="YAT")
    kayitlar = json.loads(df.to_json(orient="records"))
    sonuc = {}
    tefas_tarihi = None
    for k in kayitlar:
        kod = k.get("fund_code")
        if kod in fon_kodlari:
            # Fiyati 0 / bos / gecersiz gelen fon (TEFAS henuz yayinlamamis, ornegin
            # sabah erken saatte Garanti grubu) sonuca HIC EKLENMEZ -- boylece 'eksik'
            # sayilir, fiyat gecmisine 0 yazilmaz, sonraki calistirmada tamamlanir.
            try:
                fiyat = float(k.get("price"))
            except (TypeError, ValueError):
                fiyat = 0.0
            if fiyat > 0:
                sonuc[kod] = fiyat
        if tefas_tarihi is None and k.get("date"):
            tefas_tarihi = str(k["date"])[:10]
    return sonuc, tefas_tarihi


def main():
    tatiller = tatilleri_yukle()
    tr_tatil = set(tatiller.get("TR", []))
    bugun_tr = datetime.datetime.now(ZoneInfo("Europe/Istanbul")).date().isoformat()
    # Sadece zamanlanmis tetikler atlanir; elle calistirma tatilde de calisir.
    if os.environ.get("TETIK_ZAMANI", "").strip() and bugun_tr in tr_tatil:
        print(f"{bugun_tr} Turkiye'de tatil -> hicbir sey yapilmadan cikiliyor.")
        return

    fon_listesi = yukle("fon_listesi.json")
    sabitler = yukle("sabitler.json")
    if SERENITY_SENKRON_AKTIF:
        sabitler = serenity_katsayilarini_guncelle(sabitler)
    else:
        print("[Serenity] Senkron KAPALI, sabitler.json oldugu gibi kullaniliyor.")
    fiyat_gecmisi = yukle("price_history.json")
    try:
        onceki_rank = yukle("onceki_rank.json")
    except FileNotFoundError:
        onceki_rank = {}
    try:
        portfoy = yukle("portfoy.json")  # {kod: {adet, alis_tarihi?}} -- elde tutulan fonlar
    except FileNotFoundError:
        portfoy = {}
    try:
        bekleyen_emirler = yukle("bekleyen_emirler.json")
    except FileNotFoundError:
        bekleyen_emirler = []
    try:
        bekleyen_valorler = yukle("bekleyen_valorler.json")
    except FileNotFoundError:
        bekleyen_valorler = []
    try:
        eklenecek_fonlar = yukle("eklenecek_fonlar.json")
    except FileNotFoundError:
        eklenecek_fonlar = []
    try:
        eksik_gun_yoksay = yukle("eksik_gun_yoksay.json")  # kullanicinin "bu gun tatil, eksik degil" dedigi tarihler
    except FileNotFoundError:
        eksik_gun_yoksay = []

    # --- yeni eklenen fonlarin 1 yillik gecmisini cek ---
    if eklenecek_fonlar:
        print(f"{len(eklenecek_fonlar)} yeni fon icin gecmis veri cekiliyor...")
        kalan_eklenecek = []
        for istek in eklenecek_fonlar:
            kod = istek.get("kod")
            valor = istek.get("valor")
            if kod in fon_listesi:
                print(f"  {kod} zaten listede, atlandi.")
                continue
            try:
                ad, fiyatlar = yeni_fon_gecmisini_cek(kod)
            except (TefasRateLimitError, TefasAPIError) as e:
                print(f"  HATA: {kod} icin veri cekilemedi ({e}), tekrar denenecek.")
                kalan_eklenecek.append(istek)
                continue
            if not ad:
                print(f"  UYARI: {kod} icin TEFAS'ta veri bulunamadi, kod hatali olabilir.")
                continue
            fon_listesi[kod] = {"ad": ad, "valor": valor}
            fiyat_gecmisi["fiyatlar"][kod] = fiyatlar
            print(f"  {kod} ({ad}) eklendi, {len(fiyatlar)} gunluk gecmisle.")
        eklenecek_fonlar = kalan_eklenecek
        kaydet(eklenecek_fonlar, "eklenecek_fonlar.json")
        kaydet(fon_listesi, "fon_listesi.json")
        kaydet(fiyat_gecmisi, "price_history.json")

    # --- eksik/atlanmis bir gunu doldur (tek seferlik talimat dosyasi) ---
    try:
        eksik_gun = yukle("eksik_gun_doldur.json")
    except FileNotFoundError:
        eksik_gun = {}
    if eksik_gun.get("tarih"):
        hedef_tarih = eksik_gun["tarih"]
        if hedef_tarih in fiyat_gecmisi["tarihler"]:
            print(f"{hedef_tarih} zaten fiyat gecmisinde var, atlaniyor.")
        else:
            print(f"Eksik gun dolduruluyor: {hedef_tarih}")
            eksik_fiyatlar, dogrulanan_tarih = bugunku_fiyatlari_cek(set(fon_listesi.keys()), hedef_tarih)
            if dogrulanan_tarih != hedef_tarih:
                print(f"  UYARI: TEFAS bu tarih icin '{dogrulanan_tarih}' dondurdu "
                      f"(istenen: {hedef_tarih}) -- islem yapilmadi, tarihi kontrol edin.")
            else:
                # tarihler azalan (yeniden eskiye) sirali -- hedef_tarih'in
                # gitmesi gereken indeksi bul (ilk index'in tarihi <
                # hedef_tarih olan yer)
                ekleme_idx = len(fiyat_gecmisi["tarihler"])
                for i, t in enumerate(fiyat_gecmisi["tarihler"]):
                    if t < hedef_tarih:
                        ekleme_idx = i
                        break
                fiyat_gecmisi["tarihler"].insert(ekleme_idx, hedef_tarih)
                fiyat_gecmisi["tarihler"] = fiyat_gecmisi["tarihler"][:GUN_SAYISI]
                for kod in fon_listesi:
                    seri = fiyat_gecmisi["fiyatlar"].get(kod, [0.0] * GUN_SAYISI)
                    komsu = seri[ekleme_idx] if ekleme_idx < len(seri) else (
                        seri[ekleme_idx - 1] if ekleme_idx > 0 and ekleme_idx - 1 < len(seri) else 0.0)
                    doldurulacak = eksik_fiyatlar.get(kod, komsu)
                    seri.insert(ekleme_idx, doldurulacak)
                    fiyat_gecmisi["fiyatlar"][kod] = seri[:GUN_SAYISI]
                kaydet(fiyat_gecmisi, "price_history.json")
                print(f"  {hedef_tarih} eklendi ({len(eksik_fiyatlar)} fon icin gercek fiyatla), "
                      f"indeks {ekleme_idx}.")
        kaydet({}, "eksik_gun_doldur.json")  # tek seferlik -- tuketildi

    # --- eksik/atlanmis bir gunu Excel sablonundan doldur (Babur kod bilmedigi icin) ---
    eksik_gunu_excelden_doldur(fon_listesi, fiyat_gecmisi)

    tarih_tahmin = bugunun_tarihi_veya_son_is_gunu()
    print(f"Tahmini tarih: {tarih_tahmin} (TEFAS'in kendi tarihiyle dogrulanacak)")

    print("TEFAS'tan bugunun fiyatlari cekiliyor...")
    try:
        bugun_fiyat, tefas_tarihi = bugunku_fiyatlari_cek(set(fon_listesi.keys()), tarih_tahmin)
    except (TefasRateLimitError, TefasAPIError) as e:
        print(f"HATA: TEFAS'tan veri cekilemedi: {e}")
        bildirim_gonder("Güncelleme tamamlanmadı. TEFAS'tan veri çekilemedi")
        return

    if not tefas_tarihi:
        print("HATA: TEFAS'tan tarih bilgisi alinamadi, islem durduruldu.")
        bildirim_gonder("Güncelleme tamamlanmadı. TEFAS tarihi alınamadı")
        return

    son_bilinen_tarih = fiyat_gecmisi["tarihler"][0] if fiyat_gecmisi["tarihler"] else None
    yeni_gun_var_mi = (tefas_tarihi != son_bilinen_tarih)
    tarih = tefas_tarihi
    print(f"TEFAS'in gercek veri tarihi: {tarih} (elimizdeki en yeni: {son_bilinen_tarih}) "
          f"-> {'YENI GUN' if yeni_gun_var_mi else 'henuz yeni veri yok, pencere kaydirilmayacak'}")

    eksik = [k for k in fon_listesi if k not in bugun_fiyat and k not in ("END", "BBR")]
    # Yabanci piyasasi kapali oldugu icin fiyati gelmeyen fonlar da "eksik" sayilir
    # (1-4. deneme bekler, 5. deneme eldeki fiyatlarla kapatir); tabloda gunluk
    # sutununda KP gorunur.
    kp_fonlar = [k for k in eksik if piyasa_kapali_mi(k, tarih, tatiller)]
    if kp_fonlar:
        print(f"Piyasa kapali (KP): {kp_fonlar}")

    # --- Deneme mantigi (TEK kaynak: cron-job.org) ---
    # 10:30=1, 11:00=2, 11:30=3, 13:00=4, 14:00=5. Deneme numarasi
    # DENEME_NO ile dogrudan gelir (cron-job.org payload: {"deneme": N}).
    # GitHub schedule KALDIRILDI, o yuzden eski GitHub cron dizelerini
    # deneme numarasina ceviren harita da kaldirildi.
    # 1-4. deneme eksik fiyat varsa HICBIR SEY KAYDETMEDEN cikar
    # (sonraki deneme tamamlasin); 5. deneme (14:00, SON) ve elle
    # tetiklemeler eksik olsa da bitirir, eksikler tabloda gorunur ve
    # 5. denemede "manuel guncelleme gerekli" uyarisi gider.
    deneme_no = None  # None = elle tetikleme
    dis_deneme = os.environ.get("DENEME_NO", "").strip()
    if dis_deneme in ("1", "2", "3", "4", "5"):
        deneme_no = int(dis_deneme)

    if eksik:
        print(f"UYARI: {len(eksik)} fon icin bugun fiyat gelmedi (islem "
              f"gormemis olabilir): {eksik[:10]}{'...' if len(eksik)>10 else ''}")

        if deneme_no in (1, 2, 3, 4):
            print(f"Deneme {deneme_no}/5: {len(eksik)} fon eksik, kaydedilmeden cikiliyor "
                  f"(sonraki deneme bekleniyor).")
            # 2026-10-14: fiyat/skor/pencereye DOKUNMADAN sadece durum bilgisini yaz:
            # sitede "Son guncelleme <bu denemenin saati> + eksik fon kodlari" gorunsun.
            # Bu alanlar sonraki TAM calismada data_json bastan uretildigi icin kendiliginden silinir.
            try:
                mevcut = yukle("docs/data.json")
                mevcut["eksikFonlar"] = eksik
                mevcut["sonDenemeZamani"] = int(datetime.datetime.now().timestamp() * 1000)
                mevcut["sonDenemeNo"] = deneme_no
                kaydet(mevcut, "docs/data.json")
                print("  Durum bilgisi (eksik fon kodlari + deneme saati) docs/data.json'a yazildi.")
            except Exception as e:
                print(f"  UYARI: durum bilgisi yazilamadi: {e}")
            bildirim_gonder(f"Güncelleme tamamlanmadı. {eksik_metni(eksik)} eksik")
            return
        print(f"Deneme: {deneme_no if deneme_no else 'elle'} -- eksik fonlarla devam ediliyor.")

    # 2026-10-06: ZAMANLANMIS calisma (cron), yeni gun yok, eksik fon yok ve
    # hicbir fonun bugunku fiyati degismediyse -> gun zaten tamamlanmis demektir
    # (1. deneme isi bitirdi). Hicbir sey yazmadan cik; gereksiz skor/commit olmasin.
    # Elle tetiklemeler (TETIK_ZAMANI bos) bundan etkilenmez, her zaman tam calisir.
    # Eksik fon sonradan gelmisse (fiyat degismis) bu kosul saglanmaz, normal akis surer.
    if os.environ.get("TETIK_ZAMANI", "").strip() and not yeni_gun_var_mi and not eksik:
        degisen_fon = 0
        for kod, yeni_fiyat in bugun_fiyat.items():
            seri = fiyat_gecmisi["fiyatlar"].get(kod)
            if seri and yeni_fiyat is not None and abs(seri[0] - yeni_fiyat) > 1e-9:
                degisen_fon += 1
        if degisen_fon == 0:
            print("Gun zaten tamamlanmis (yeni gun yok, eksik fon yok, fiyat degismedi) "
                  "-> bu zamanlanmis calisma hicbir sey yapmadan cikiyor.")
            durum_bildir(tarih, eksik, yeni_gun_var_mi, deneme_no, kp_fonlar)
            return

    # "onceki_gun_indeksi": END hesaplarken ve genel getiri karsilastirmalarinda
    # "dunku fiyat" olarak hangi sutuna bakacagimizi belirler.
    # - Yeni bir gun ise: index 0 henuz DUNKU fiyati tutuyor (bugunku fiyati
    #   az sonra basa ekleyecegiz), yani onceki gun = index 0.
    # - Ayni gunun tekrar calistirilmasiysa (sabah birkac kez guncelleme --
    #   Excel'deki eski calisma seklinizin ayni): index 0 zaten BUGUNUN
    #   (kismi/eksik) fiyatini tutuyor, gercek onceki gun index 1'de.
    onceki_gun_indeksi = 0 if yeni_gun_var_mi else 1

    # --- END sentetik endeksi (Endeks.bas / EndeksHesapla ile ayni mantik) ---
    # Her calistirmada yeniden hesaplanir (sabah birkac kez guncellemede de
    # dahil) -- boylece eksik fonlar sonradan gelince END de dogru guncellenir.
    haric = {"END", "BBR"}
    getiriler = []
    for kod in fon_listesi:
        if kod in haric:
            continue
        onceki_seri = fiyat_gecmisi["fiyatlar"].get(kod, [0.0])
        dun_fiyat = onceki_seri[onceki_gun_indeksi] if len(onceki_seri) > onceki_gun_indeksi else 0.0
        bugun_fiyat_kod = bugun_fiyat.get(kod)
        if dun_fiyat and bugun_fiyat_kod:
            getiriler.append((bugun_fiyat_kod - dun_fiyat) / dun_fiyat * 100)
    if getiriler:
        ort_getiri = sum(getiriler) / len(getiriler)
        end_onceki_seri = fiyat_gecmisi["fiyatlar"].get("END", [0.0])
        end_dun = end_onceki_seri[onceki_gun_indeksi] if len(end_onceki_seri) > onceki_gun_indeksi else 0.0
        if not end_dun or end_dun <= 0:
            end_dun = 100.0  # ilk calistirma tabani
        bugun_fiyat["END"] = end_dun * (1 + ort_getiri / 100)
        print(f"END guncellendi: ortalama getiri %{ort_getiri:.4f} ({len(getiriler)} fon), "
              f"yeni deger {bugun_fiyat['END']:.4f}")

    # --- fiyat gecmisi guncellemesi ---
    fiyat_degisti = True   # yeni gun ise her zaman True; asagida ayni-gun kolunda belirlenir
    if yeni_gun_var_mi:
        # gercekten yeni bir gun: pencereyi kaydir, bugunun (o an elde
        # olan) fiyatlarini basa ekle
        fiyat_gecmisi["tarihler"].insert(0, tarih)
        fiyat_gecmisi["tarihler"] = fiyat_gecmisi["tarihler"][:GUN_SAYISI]
        for kod in fon_listesi:
            eski_seri = fiyat_gecmisi["fiyatlar"].get(kod, [0.0] * GUN_SAYISI)
            yeni_fiyat = bugun_fiyat.get(kod, eski_seri[0] if eski_seri else 0.0)
            eski_seri = [yeni_fiyat] + eski_seri
            fiyat_gecmisi["fiyatlar"][kod] = eski_seri[:GUN_SAYISI]
        print(f"Pencere kaydirildi, yeni gun eklendi ({len(bugun_fiyat)} fon fiyati ile).")
    else:
        # ayni gunun tekrar calistirilmasi: pencereyi KAYDIRMA, sadece
        # bugunun (index 0) sutununu -- yeni gelen fiyatlarla -- guncelle.
        # Boylece sabah eksik olan bir fon, sonraki calistirmada
        # tamamlanabiliyor (Excel'deki "tum fiyatlar gelene kadar
        # tekrar tekrar guncelle" aliskanliginizin karsiligi).
        guncellenen_sayisi = 0
        for kod, yeni_fiyat in bugun_fiyat.items():
            seri = fiyat_gecmisi["fiyatlar"].get(kod)
            if seri:
                # END her calistirmada yeniden hesaplanan sentetik endeks,
                # fiyat degisti sayilmaz (kayan nokta farki yanlis alarm vermesin)
                if kod != "END" and yeni_fiyat is not None and abs(seri[0] - yeni_fiyat) > 1e-9:
                    guncellenen_sayisi += 1
                seri[0] = yeni_fiyat
        fiyat_degisti = guncellenen_sayisi > 0
        print(f"Pencere kaydirilmadi -- bugunun sutunu {guncellenen_sayisi} fonda "
              f"tazelendi, skorlar yeniden hesaplanacak.")

    # --- GUNLUK KAZANC BIRIKTIRICILERI (Ay/Yil sutunlari) ---
    # KRITIK SIRALAMA: bu blok, bekleyen AL/SAT emirleri islenmeden ONCE
    # calisir. Boylece bugun SAT edilecek bir fonun o gunku getirisi,
    # portfoyden silinmeden once Aylik/Yillik biriktiriciye eklenmis olur.
    # adet burada portfoy'un DUNDEN devreden hali (henuz bugunku emirler
    # uygulanmadi) -- bugun AL edilen bir fon icin adet=0 cikar, yani o
    # fonun bugunku kazanci otomatik 0 olur (ayrica ozel durum gerekmez).
    #
    # IDEMPOTENCY (2026-09-07 duzeltmesi): TEFAS'in veri tarihi (tarih)
    # degismedigi surece (hafta sonu/ayni gun tekrar calistirma) bu blok
    # gunde birden fazla kez calisabilir. Once bu, ayni gunun kazancini
    # her calistirmada tekrar tekrar ay_deger/yil_deger'e EKLEYIP birikimi
    # sismesine sebep oluyordu (KHA/BRG Eylul 2026 hatasi). Cozum: her fon
    # icin en son hangi tarihte ne kadar kazanc uygulandigini
    # ("son_uygulanan_tarih" / "son_uygulanan_kazanc") sakliyoruz; ayni
    # tarih icin tekrar calisirsa once ONCEKI uygulamayi geri aliyoruz,
    # sonra yeni (guncel fiyatla hesaplanan) kazanci ekliyoruz -- boylece
    # bir TEFAS tarihi icin biriktiriciye net katki her zaman TEK SEFERLIK
    # ve en guncel hesaplanan degerdir.
    try:
        fon_kazanc = yukle("fon_kazanc.json")
    except FileNotFoundError:
        fon_kazanc = {}
    bugun_ay_kk, bugun_yil_kk = tarih[:7], tarih[:4]
    gunluk_kazanc = {}
    # 2026-10-05: YENI GUN YOK ve hicbir fonun fiyati degismediyse (hafta sonu,
    # resmi tatil, TEFAS ayni veriyi donduruyor) HICBIR getiri hesabi/birikimi
    # yapilmaz: fon_kazanc.json'a dokunulmaz, gosterilecek gunluk kazanc o
    # TEFAS tarihi icin en son uygulanmis degerden okunur.
    if not fiyat_degisti:
        print("Yeni gun yok ve fiyat degismedi -> getiri hesabi/birikimi ATLANDI.")
        for kod in fon_listesi:
            g = fon_kazanc.get(kod, {})
            gunluk_kazanc[kod] = g.get("son_uygulanan_kazanc", 0.0) if g.get("son_uygulanan_tarih") == tarih else 0.0
    for kod in (fon_listesi if fiyat_degisti else []):
        pozisyon = portfoy.get(kod)
        adet_dun = pozisyon.get("adet", 0) if isinstance(pozisyon, dict) else (pozisyon or 0)
        # Bugun ALINMIS bir pozisyon icin (alis_tarihi==tarih), pipeline
        # bu gun icinde ikinci/ucuncu kez calistirilirse portfoy.json
        # artik bugunku alimi icerir ve sanki dun de elde tutuluyormus
        # gibi tam gunluk fiyat farki hesaplanip ay_deger/yil_deger'e
        # sizardi (2026-09-11: DFI'da +126 TL fazladan aylik/yillik
        # kazanc, gunlukte gorunmuyor -- alt tarafta 597. satirdaki ayni
        # kontrolle simetrik hale getirildi).
        # PPF ANLIK ISLEMLER (2026-10-05): site, PPF AL/SAT'ta portfoy.json'a
        # adeti hemen yazar (tablo aninda gorunsun diye) AMA ayni anda
        # gun basi adedi (onceki_adet) ve islem tarihini (islem_tarihi) de
        # kaydeder. Getiri, Excel'deki gibi, o gunun islemleri HARIC
        # (onceki gunun kapanisindaki adetle) hesaplanir: satilan paylar satis
        # gununun kazancini alir, alinan paylar alis gununun kazancini almaz.
        if (isinstance(pozisyon, dict) and pozisyon.get("islem_tarihi")
                and pozisyon["islem_tarihi"] >= tarih and "onceki_adet" in pozisyon):
            adet_dun = pozisyon["onceki_adet"]
        if isinstance(pozisyon, dict) and pozisyon.get("alis_tarihi") == tarih:
            adet_dun = 0
        # 2026-10-05: AYNI TEFAS tarihi icin tekrar calistirmada, ilk
        # calistirmada kullanilan adet AYNEN yeniden kullanilir. Aksi halde
        # o gun SATILAN bir fon (portfoyden silinmis, adet=0) ikinci
        # calistirmada kazanc=0 hesaplanir ve onceki katki geri alinip yerine
        # 0 yazildigi icin o gunun gercek kazanci aylik/yillikten SILINIR
        # (ayni sekilde gun icinde PPF anlik AL/SAT yapilirsa gunun kazanci
        # yeni adetle yeniden hesaplanirdi).
        girdi_once = fon_kazanc.get(kod, {})
        if girdi_once.get("son_uygulanan_tarih") == tarih and "son_uygulanan_adet" in girdi_once:
            adet_dun = girdi_once["son_uygulanan_adet"]
        seri = fiyat_gecmisi["fiyatlar"].get(kod, [0.0, 0.0])
        f_bugun = seri[0] if len(seri) > 0 else 0.0
        f_dun = seri[1] if len(seri) > 1 else f_bugun
        kazanc = round(adet_dun * (f_bugun - f_dun), 2) if adet_dun else 0.0
        gunluk_kazanc[kod] = kazanc

        girdi = fon_kazanc.get(kod, {})
        if girdi.get("ay") != bugun_ay_kk:
            girdi = {**girdi, "ay": bugun_ay_kk, "ay_deger": 0.0}
        if girdi.get("yil") != bugun_yil_kk:
            girdi = {**girdi, "yil": bugun_yil_kk, "yil_deger": 0.0}

        # ayni TEFAS tarihi icin daha once bir kazanc uygulanmissa (bu
        # gunun ikinci/ucuncu... calistirmasi), once o eski katkiyi geri al
        onceki_katki = girdi.get("son_uygulanan_kazanc", 0.0) if girdi.get("son_uygulanan_tarih") == tarih else 0.0

        girdi["ay_deger"] = round(girdi.get("ay_deger", 0.0) - onceki_katki + kazanc, 2)
        girdi["yil_deger"] = round(girdi.get("yil_deger", 0.0) - onceki_katki + kazanc, 2)
        girdi["son_uygulanan_tarih"] = tarih
        girdi["son_uygulanan_kazanc"] = kazanc
        girdi["son_uygulanan_adet"] = adet_dun
        fon_kazanc[kod] = girdi
    if fiyat_degisti:
        kaydet(fon_kazanc, "fon_kazanc.json")

    # --- bekleyen AL/SAT emirlerini isle (Rutin'in 212/213 mantiginin karsiligi) ---
    if not EMIR_MOTORU_AKTIF:
        if bekleyen_emirler:
            print(f"FAZ 1: emir motoru kapali, {len(bekleyen_emirler)} bekleyen emire "
                  f"DOKUNULMADI (bekleyen_emirler.json degismedi).")
    elif bekleyen_emirler:
        print(f"{len(bekleyen_emirler)} bekleyen emir isleniyor...")
        kalan_emirler = []
        for emir in bekleyen_emirler:
            kod = emir.get("kod")
            tip = emir.get("tip")
            fiyat_bugun_kod = bugun_fiyat.get(kod)
            if fiyat_bugun_kod is None or fiyat_bugun_kod <= 0:
                print(f"  UYARI: {kod} icin bugun fiyat yok, emir ertelendi.")
                kalan_emirler.append(emir)
                continue
            if tip == "AL":
                tutar = emir.get("tutar", 0)
                adet = int(tutar / fiyat_bugun_kod)
                portfoy[kod] = {"adet": adet, "alis_tarihi": tarih}
                print(f"  AL: {kod} {adet} adet ({tutar} TL / {fiyat_bugun_kod})")
            elif tip == "SAT":
                # Non-PPF fonlar sadece BLOK satilir -- emirde adet
                # gonderilse bile yok sayilir, mevcut pozisyonun tamami satilir.
                mevcut = portfoy.get(kod)
                mevcut_adet = mevcut.get("adet", 0) if isinstance(mevcut, dict) else (mevcut or 0)
                satilacak_adet = mevcut_adet
                satis_tutari = round(satilacak_adet * fiyat_bugun_kod, 2)
                valor_gun = fon_listesi.get(kod, {}).get("valor") or 0
                hesaba_gecis = is_gunu_ekle(tarih, valor_gun, tr_tatil)
                bekleyen_valorler.append({
                    "kod": kod, "tutar": satis_tutari,
                    "satis_tarihi": tarih, "hesaba_gecis_tarihi": hesaba_gecis,
                })
                if kod in portfoy:
                    del portfoy[kod]
                print(f"  SAT (blok): {kod} pozisyonu tamamen kapatildi "
                      f"({satilacak_adet} adet, {satis_tutari} TL "
                      f"{hesaba_gecis} tarihinde hesaba gecer)")
        bekleyen_emirler = kalan_emirler  # sadece ertelenenler kalir
        kaydet(bekleyen_emirler, "bekleyen_emirler.json")
        kaydet(portfoy, "portfoy.json")

    # --- suresi gecmis (hesaba gecmis) valor hatirlaticilarini temizle ---
    bekleyen_valorler = [v for v in bekleyen_valorler if v["hesaba_gecis_tarihi"] > tarih]
    kaydet(bekleyen_valorler, "bekleyen_valorler.json")

    # --- BBR (portfoyun bilesik fon payi fiyati) -- Excel Rutin G221/G222 blogu ---
    # Emirler islendikten SONRA, skor hesabindan ONCE: BBR'nin bugunku fiyati
    # price_history'ye yazilir ki donemsel getiriler dogru hesaplansin.
    # (2026-10-13: bu blok yoktu, BBR her gun dunku fiyatini kopyalayip duz gidiyordu.)
    if "BBR" in fon_listesi and "BBR" in fiyat_gecmisi["fiyatlar"]:
        try:
            bbr_durum = bbr_hesap.excelden_baslat(fiyat_gecmisi)
            if bbr_durum is None:
                bbr_durum = yukle("bbr_durum.json")
        except FileNotFoundError:
            bbr_durum = None
        if bbr_durum is not None:
            deger_bugun = 0.0
            for k_, poz_ in portfoy.items():
                adet_ = poz_.get("adet", 0) if isinstance(poz_, dict) else (poz_ or 0)
                seri_ = fiyat_gecmisi["fiyatlar"].get(k_)
                if adet_ and seri_:
                    deger_bugun += adet_ * seri_[0]
            kazanc_toplam = sum(gunluk_kazanc.values())
            bbr_fiyat, bbr_durum = bbr_hesap.gunluk_hesapla(
                bbr_durum, tarih, round(deger_bugun, 2), kazanc_toplam)
            if bbr_fiyat is not None:
                fiyat_gecmisi["fiyatlar"]["BBR"][0] = bbr_fiyat
                bbr_hesap.kaydet_durum(bbr_durum)
                print(f"BBR guncellendi: fiyat {bbr_fiyat:.6f} (deger {deger_bugun:.2f}, "
                      f"gunluk kazanc {kazanc_toplam:.2f})")
            else:
                print("BBR: hesaplanamadi, fiyat degismedi.")
        else:
            print("BBR: durum dosyasi yok (bbr_excel_baslangic.json eksik), atlandi.")

    kodlar = list(fon_listesi.keys())
    fiyat_full = np.array([fiyat_gecmisi["fiyatlar"][k] for k in kodlar])

    print("Skorlar hesaplaniyor...")
    k_sigmoid = sabitler["k"]
    dk = sabitler["donemsel_katsayilar"]
    Z = np.zeros(len(kodlar))
    donemsel = donemsel_getiriler(fiyat_full)
    donem_map = {"gunluk": "gunluk", "haftalik": "haftalik", "aylik": "aylik",
                 "uc_aylik": "uc_aylik", "alti_aylik": "alti_aylik", "yillik": "yillik"}
    for ad, kat_anahtar in donem_map.items():
        Z += puanlama_motoru(donemsel[ad], yon=1, katsayi=dk[kat_anahtar], k=k_sigmoid, winsor=True)

    # Skor SADECE 6 donemsel getiri metriginden olusur (2026-10-01). Sortino ve
    # periyod kaldirildi: risk metrikleri + Sortino + Serenity katsayilari walk-forward
    # testte baseline'i gecemedi. Katsayilar sabitler.json'daki donemsel_katsayilar (su an hepsi 1 = esit agirlik).

    print("Tema kumeleme calisiyor...")
    valorler = np.array([fon_listesi[k].get("valor") for k in kodlar], dtype=object)
    fiyat_91 = fiyat_full[:, :91]
    adlar = [fon_listesi[k].get("ad") for k in kodlar]
    tema_sonuc = dict(tema_olustur(fiyat_91, kodlar, valorler, adlar))

    # --- Is gunu sayilari (TarihKontrol'un G216/G217 karsiligi) ---
    # tarih formati YYYY-MM-DD; ay/yil karsilastirmasi bugunku (en yeni) tarihe gore
    bugun_ay, bugun_yil = tarih[:7], tarih[:4]
    ay_sayisi = sum(1 for t in fiyat_gecmisi["tarihler"] if t and t[:7] == bugun_ay)
    yil_sayisi = sum(1 for t in fiyat_gecmisi["tarihler"] if t and t[:4] == bugun_yil)

    sira = np.argsort(-Z)

    # --- Tema catisma kurali: rank1 ve rank2 ayni temaysa dogrudan yer degistir ---
    # Sıradaki ilk FARKLI temali fon rank2 olur; eski rank2 fonu, o fonun
    # eski sirasina gecer (duz yer degistirme, aradakiler kaymaz).
    tema_swap_oldu = False
    if len(sira) >= 3:
        def _tema_grubu(kod):
            t = tema_sonuc.get(kod)
            return t.split(".")[0] if t else None

        top1_kod, top2_kod = kodlar[sira[0]], kodlar[sira[1]]
        tema1 = _tema_grubu(top1_kod)
        if tema1 is not None and tema1 == _tema_grubu(top2_kod):
            for j in range(2, len(sira)):
                aday_kod = kodlar[sira[j]]
                if _tema_grubu(aday_kod) != tema1:
                    sira = sira.copy()
                    sira[1], sira[j] = sira[j], sira[1]
                    tema_swap_oldu = True
                    print(f"Tema catismasi: {top1_kod} ve {top2_kod} ayni temada ({tema1}). "
                          f"{aday_kod} yeni rank2 oldu, {top2_kod} sira {j+1}'e tasindi.")
                    break

    yeni_rank = {}
    dashboard_funds = []
    for sirano, idx in enumerate(sira, start=1):
        kod = kodlar[idx]
        yeni_rank[kod] = sirano
        dunku = onceki_rank.get(kod)
        pozisyon = portfoy.get(kod)
        adet = pozisyon.get("adet", 0) if isinstance(pozisyon, dict) else (pozisyon or 0)
        alis_tarihi = pozisyon.get("alis_tarihi") if isinstance(pozisyon, dict) else None
        fiyat_bugun = float(fiyat_full[idx, 0])
        fiyat_dun = float(fiyat_full[idx, 1]) if fiyat_full.shape[1] > 1 else fiyat_bugun
        guncel = round(adet * fiyat_bugun, 2)
        # Bugun ALINAN bir fon icin gosterilecek gunluk getiri her zaman 0
        # (o gunku fiyat hareketini sahiplenmedi) -- diger tum gunlerde
        # gunluk_kazanc[kod] (emirler islenmeden ONCE, dunden devreden adetle
        # hesaplanmisti) kullanilir; SAT ile bugun kapanan pozisyonlar icin de
        # bu deger zaten dogru hesaplanip biriktiriciye eklenmis durumda.
        if alis_tarihi == tarih:
            gunluk_tl = 0.0
        else:
            gunluk_tl = gunluk_kazanc.get(kod, round(adet * (fiyat_bugun - fiyat_dun), 2))

        # Aylik/Yillik kar-zarar: artik kalici biriktiriciden okunuyor
        # (fon_kazanc.json) -- gunluk kazancin fon bazinda ay/yil basinda
        # sifirlanarak biriktirilmis hali. PPF/blok ayrimi ya da maliyet
        # bazina ihtiyac yok; fon portfoyden cikmis olsa bile o ay/yil
        # icindeki son degeri donmus halde gorunmeye devam eder.
        kazanc_girdi = fon_kazanc.get(kod, {})
        ay_kar = kazanc_girdi.get("ay_deger", 0.0)
        yil_kar = kazanc_girdi.get("yil_deger", 0.0)

        dashboard_funds.append({
            "kod": kod,
            "ad": fon_listesi[kod].get("ad"),
            "val": fon_listesi[kod].get("valor"),
            "rnk": sirano,
            "dunRnk": dunku,
            "isBold": bool(dunku is not None and sirano <= dunku),
            "gun": round(float(donemsel["gunluk"][idx]), 4),
            "haf": round(float(donemsel["haftalik"][idx]), 4),
            "ay": round(float(donemsel["aylik"][idx]), 4),
            "ay3": round(float(donemsel["uc_aylik"][idx]), 4),
            "ay6": round(float(donemsel["alti_aylik"][idx]), 4),
            "yil": round(float(donemsel["yillik"][idx]), 4),
            "tema": tema_sonuc.get(kod),
            "kp": kod in kp_fonlar,  # yabanci piyasa kapali, fiyat yok
            "fiyat": round(fiyat_bugun, 6),  # site, PPF islemini aninda gostermek icin kullanir
            "adet": adet,             # elde tutulan pay adedi
            "guncel": guncel,         # elde tutulan fonun bugunku TL degeri (adet x fiyat)
            "gunlukTL": gunluk_tl,    # bugunku TL bazli kar/zarar
            "ayKarZarar": ay_kar,     # ay basindan beri biriken TL kazanc (fon_kazanc.json)
            "yilKarZarar": yil_kar,   # yil basindan beri biriken TL kazanc (fon_kazanc.json)
        })


    portfolio = [f for f in dashboard_funds if f["guncel"] and f["guncel"] > 0]
    toplam_guncel_deger = round(sum(f["guncel"] for f in portfolio), 2)

    # --- TOPLAM Gunluk/Aylik/Yillik kar-zarar: fon_listesi bazli ---
    # (2026-09-19: Babur'un netlestirmesiyle) DFI gibi tamamen listeden
    # cikarilan/kapatilan fonlarin eski kar-zarari toplamdan dusmeli
    # ("sanki hic alinip satilmamis gibi"), AMA hala fon_listesi'nde takip
    # edilen (o an elde tutuluyor olsun olmasin -- ornegin RBR, AES gibi
    # gecmiste alinip satilmis ama listede kalan) fonlarin eski gerceklesen
    # kar-zarari toplama DAHIL olmaya devam eder -- Excel'deki OZET
    # satirinin (butun fon satirlarinin TOPLAM sutunu toplami) mantigiyla
    # birebir ayni: sadece "portfolio" (o an elde tutulan) uzerinden DEGIL,
    # fon_listesi'nde olan TUM fonlar uzerinden toplaniyor. Bir fon
    # fon_listesi'nden tamamen cikarildiginda (DFI gibi) bu dongude hic
    # yer almaz, katkisi otomatik olarak duser.
    totals = {
        "daily": round(sum(gunluk_kazanc.values()), 2),
        "monthly": round(sum(v.get("ay_deger", 0.0) for k, v in fon_kazanc.items() if k in fon_listesi), 2),
        "yearly": round(sum(v.get("yil_deger", 0.0) for k, v in fon_kazanc.items() if k in fon_listesi), 2),
    }

    data_json = {
        "funds": dashboard_funds,
        "portfolio": portfolio,
        "totals": totals,
        "timestamp": int(datetime.datetime.now().timestamp() * 1000),
        "tableDate": tarih,
        "serenityGeneratedAt": sabitler.get("serenity_generated_at"),
        "isGunuSayilari": {"aylik": ay_sayisi, "yillik": yil_sayisi},
        "bekleyenValorler": bekleyen_valorler,
        "eksikFonlar": eksik,
        "temaSwapOldu": tema_swap_oldu,
        "eksikGunler": eksik_gunleri_bul(fiyat_gecmisi["tarihler"], list(eksik_gun_yoksay) + list(tr_tatil)),
    }

    kaydet(fiyat_gecmisi, "price_history.json")
    kaydet(yeni_rank, "onceki_rank.json")
    kaydet(data_json, "docs/data.json")
    print(f"Tamamlandi: {len(dashboard_funds)} fon icin docs/data.json yazildi.")
    durum_bildir(tarih, eksik, yeni_gun_var_mi, deneme_no, kp_fonlar)


if __name__ == "__main__":
    main()
