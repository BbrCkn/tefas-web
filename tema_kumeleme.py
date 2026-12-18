"""
Tema kumeleme -- Excel'deki yeni `Temalar` makrosunun Python karsiligi.

Mantik (VBA ile ayni):
  * Sadece valoru > 0 olan fonlar dahil edilir (BBR, END, HLL vb. dahil degil)
  * Son 91 fiyattan 3 gunluk ortusen getiri (en yeni = indeks 0)
  * Her gun fon medyani cikarilir (piyasa-notr), sonra fon bazinda z-skor
  * Mesafe = (1 - korelasyon) + |valor farki| * 0.1
             + 0.08 (iki fon de "belirli" turde ve turleri farkliysa)
             + 0.08 (biri katilim digeri degilse)
  * 6..9 tema arasi k-medoids++ (her biri icin 30 restart), siluet + 0.015*(k-6) ile secim
  * Cikti: {kod: "AnaGrup.Sira"} ornegin "3.07"; Sira = temadaki uye sirasi (liste sirasi)
"""
import numpy as np

PENCERE = 3
VALOR_CEZA = 0.1
TUR_CEZA = 0.08
KATILIM_CEZA = 0.08
MIN_TEMA = 6
MAX_TEMA = 9
DENEME_SAY = 30
SEED = 12345

_BELIRSIZ_TURLER = {"DEGISKEN", "FON_SEPETI", "KARMA", "DIGER", "KATILIM"}


def _buyuk_harf_tr(isim: str) -> str:
    s = (isim or "").upper()
    for a, b in (("İ", "I"), ("ı", "I"), ("Ğ", "G"), ("Ü", "U"),
                 ("Ş", "S"), ("Ö", "O"), ("Ç", "C")):
        s = s.replace(a, b)
    return s


def katilim_mi(isim: str) -> bool:
    s = _buyuk_harf_tr(isim)
    return "KATILIM" in s or "KIRA" in s


def fon_tipi_bul(isim: str) -> str:
    s = _buyuk_harf_tr(isim)
    if "PARA PIYASASI" in s:
        return "PARA_PIYASASI"
    if "ALTIN" in s or "KIYMETLI MADEN" in s:
        return "ALTIN"
    if "YABANCI" in s and "HISSE" in s:
        return "YABANCI_HISSE"
    if "YABANCI" in s and "BORCLANMA" in s:
        return "YABANCI_BORCLANMA"
    if "YABANCI" in s and "FON SEPETI" in s:
        return "YABANCI_FON_SEPETI"
    if "FON SEPETI" in s:
        return "FON_SEPETI"
    if "HISSE" in s:
        return "HISSE"
    if "BORCLANMA" in s:
        return "BORCLANMA"
    if "KATILIM" in s or "KIRA" in s:
        return "KATILIM"
    if "DEGISKEN" in s:
        return "DEGISKEN"
    if "KARMA" in s:
        return "KARMA"
    return "DIGER"


def _belirli_tip(tip: str) -> bool:
    return tip not in _BELIRSIZ_TURLER


def _valor_sayi(v):
    try:
        f = float(v)
        return f if np.isfinite(f) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _mesafe_matrisi(fiyat, valor, tur, katilim):
    n, kol = fiyat.shape
    gun_say = kol - PENCERE
    p1 = fiyat[:, :gun_say]
    p2 = fiyat[:, PENCERE:PENCERE + gun_say]
    gecerli = np.isfinite(p1) & np.isfinite(p2) & (p2 != 0)
    getiri = np.zeros((n, gun_say))
    getiri[gecerli] = p1[gecerli] / p2[gecerli] - 1.0

    # piyasa-notr: her gunun medyanini cikar
    getiri = getiri - np.median(getiri, axis=0, keepdims=True)

    ort = getiri.mean(axis=1, keepdims=True)
    sd = np.sqrt(((getiri - ort) ** 2).mean(axis=1, keepdims=True))
    sd[sd < 0.00001] = 1.0
    z = (getiri - ort) / sd

    c = np.clip(z @ z.T / gun_say, -1.0, 1.0)
    d = (1.0 - c) + np.abs(valor[:, None] - valor[None, :]) * VALOR_CEZA

    belirli = np.array([_belirli_tip(t) for t in tur])
    tur_arr = np.array(tur)
    tur_farkli = (tur_arr[:, None] != tur_arr[None, :]) & belirli[:, None] & belirli[None, :]
    d = d + tur_farkli * TUR_CEZA
    kat = np.array(katilim)
    d = d + (kat[:, None] != kat[None, :]) * KATILIM_CEZA

    np.fill_diagonal(d, 0.0)
    return d


def _kmedoids(dist, k, rs):
    """Tek restart: k-medoids++ baslangic + atama/medoid iterasyonu (VBA ile ayni)."""
    n = dist.shape[0]
    merkez = np.zeros(k, dtype=int)
    merkez[0] = int(rs.random_sample() * n)
    for s in range(1, k):
        min_d = dist[:, merkez[:s]].min(axis=1)
        agirlik = min_d * min_d
        r = rs.random_sample() * agirlik.sum()
        birikim = np.cumsum(agirlik)
        uygun = np.nonzero(birikim >= r)[0]
        merkez[s] = int(uygun[0]) if len(uygun) else n - 1

    grup = np.full(n, -1, dtype=int)
    for _ in range(50):
        yeni = dist[:, merkez].argmin(axis=1)
        degisim = bool((yeni != grup).any())
        grup = yeni
        for g in range(k):
            uyeler = np.nonzero(grup == g)[0]
            if len(uyeler):
                toplam = dist[np.ix_(uyeler, uyeler)].sum(axis=1)
                merkez[g] = uyeler[int(toplam.argmin())]
        if not degisim:
            break

    amac = float(dist[np.arange(n), merkez[grup]].sum())
    buyukluk = np.bincount(grup, minlength=k)
    amac += 2.0 * int((buyukluk < 3).sum())
    return amac, grup.copy()


def _siluet(dist, grup, k):
    n = dist.shape[0]
    toplam = 0.0
    for i in range(n):
        a, a_say, b = 0.0, 0, 999.0
        for g in range(k):
            maske = (grup == g)
            maske[i] = False
            say = int(maske.sum())
            if say == 0:
                continue
            ort = float(dist[i, maske].mean())
            if g == grup[i]:
                a, a_say = ort, say
            elif ort < b:
                b = ort
        if a_say > 0 and b < 999.0:
            payda = max(a, b)
            if payda > 0:
                toplam += (b - a) / payda
    return toplam / n


def tema_olustur(fiyat_91, kodlar, valorler, adlar):
    """
    fiyat_91 : (n_fon, >=91) en yeni fiyat 0. indekste
    kodlar   : fon kodlari (liste sirasi = Excel'deki satir sirasi)
    valorler : her fon icin valor (None olabilir)
    adlar    : fon adlari (tur / katilim tespiti icin)
    Donus    : [(kod, "AnaGrup.Sira"), ...]  -- valoru 0/None olan fonlar dahil degildir
    """
    fiyat_91 = np.asarray(fiyat_91, dtype=float)
    secili = [i for i, v in enumerate(valorler) if _valor_sayi(v) > 0]
    n = len(secili)
    if n < MAX_TEMA + 2:
        return []

    fiyat = fiyat_91[secili, :]
    valor = np.array([_valor_sayi(valorler[i]) for i in secili])
    isimler = [adlar[i] or "" for i in secili]
    tur = [fon_tipi_bul(a) for a in isimler]
    katilim = [katilim_mi(a) for a in isimler]

    dist = _mesafe_matrisi(fiyat, valor, tur, katilim)

    rs = np.random.RandomState(SEED)
    final_skor, final_grup, final_tema = -99.0, None, 0
    for k in range(MIN_TEMA, MAX_TEMA + 1):
        en_iyi_amac, en_iyi_grup = 1e99, None
        for _ in range(DENEME_SAY):
            amac, grup = _kmedoids(dist, k, rs)
            if amac < en_iyi_amac:
                en_iyi_amac, en_iyi_grup = amac, grup
        skor = _siluet(dist, en_iyi_grup, k) + 0.015 * (k - MIN_TEMA)
        if skor > final_skor:
            final_skor, final_grup, final_tema = skor, en_iyi_grup, k

    # Numaralandirma: temanin ilk uyesinin liste sirasina gore
    ilk = {}
    for idx in range(n):
        ilk.setdefault(int(final_grup[idx]), idx)
    yeni_no = {g: no for no, g in enumerate(sorted(ilk, key=lambda g: ilk[g]), start=1)}

    sayac = {}
    sonuc = []
    for idx in range(n):
        g = yeni_no[int(final_grup[idx])]
        sayac[g] = sayac.get(g, 0) + 1
        sonuc.append((kodlar[secili[idx]], f"{g}.{sayac[g]:02d}"))
    return sonuc
