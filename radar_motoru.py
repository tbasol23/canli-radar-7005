# -*- coding: utf-8 -*-
"""
CANLI KOPUŞ, EMİR OLASILIĞI VE TP1/TP2 POZİSYON TAKİP MOTORU (PORT 7005 v2)
===========================================================================
İki çalışma modunu her 5 saniyede bir canlı çalıştırır:
1. "ALIM" (Alım Emri Bekliyor):
   - Gerçek Hacimli Kopuş vs Sahte/Hacimsiz Süzülme (Fakeout) tespiti
   - Bekleyen Limit Alım Emrinin gerçekleşme olasılığı (%30dk, %1sa, %Seans)
   - Düşen bıçak (panik satış hacmi) uyarısı ve VWAP mıknatıs analizi
2. "POZISYON" (Elimde Var — Kâr Al TP1 / TP2 ve Stop Takibi):
   - Canlı Kâr/Zarar % (Maliyete göre)
   - TP1 bölgesinde "Hacimli Kırılım -> %50 Sat, Stopu Maliyete Çek, TP2'ye Sür!"
     ile "Hacim Bitti / Yorulma Var -> TP2 Beklemeden Kâr Al!" ayrımı
   - TP2 ana hedef tespiti ve Stop-Loss kırılım/yakınlık uyarısı
   - Üst bariyer İlk Geçiş Olasılığı (Gün içinde TP1 / TP2 görülme yüzdesi).
"""

from __future__ import annotations

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter

NY_TZ = ZoneInfo("America/New_York")
TR_TZ = ZoneInfo("Europe/Istanbul")

_GUNLUK_ONBELLEK: dict[str, tuple[dict[str, Any], float]] = {}
_GUNLUK_TTL_SN = 90.0
_OLAY_GECMISI: dict[str, list[dict[str, str]]] = {}  # "PIYASA:HISSE" -> son 8 durum değişimi
_KILIT = threading.Lock()


def _oturum_yarat() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    })
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


_SESSION = _oturum_yarat()


def sembol_coz(hisse: str, piyasa: str) -> tuple[str, str]:
    """Kullanıcı sembolünü (örn. HPE, THYAO, BTC) Yahoo ticker'ına ve norm piyasaya çevirir."""
    p = str(piyasa or "ABD").strip().upper()
    if p in ("BIST", "BORSA ISTANBUL", "BIST100"):
        p = "BIST"
    elif p in ("KRIPTO", "BINANCE", "CRYPTO", "COIN"):
        p = "KRIPTO"
    else:
        p = "ABD"

    h = str(hisse or "").strip().upper()
    if p == "BIST":
        if h.endswith(".IS"):
            h = h[:-3]
        ticker = f"{h}.IS"
    elif p == "KRIPTO":
        if h.endswith("USDT") and len(h) > 4:
            h = h[:-4]
        ticker = h if "-" in h else f"{h}-USD"
    else:
        ticker = h.replace(".", "-")
    return ticker, p


def wilder_rsi_hesapla(close: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(close)
    rsi = np.full(n, np.nan, dtype=float)
    if n < period + 1:
        return rsi
    diff = np.diff(close)
    gains = np.where(diff > 0, diff, 0.0)
    losses = np.where(diff < 0, -diff, 0.0)

    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))
    rsi[period] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))

    for i in range(period, len(diff)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss == 0:
            rsi[i + 1] = 100.0 if avg_gain > 0 else 50.0
        else:
            rs = avg_gain / avg_loss
            rsi[i + 1] = 100.0 - (100.0 / (1.0 + rs))
    return rsi


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def alt_bariyer_olasiligi(
    anlik_fiyat: float,
    hedef_alt: float,
    sigma_dk: float,
    dakika: int,
    drift_dk: float = 0.0,
) -> float:
    """Fiyatın verilen süre içinde hedef_alt seviyesine veya altına değme olasılığı (%)."""
    if hedef_alt <= 0 or anlik_fiyat <= 0:
        return 0.0
    if anlik_fiyat <= hedef_alt:
        return 100.0
    if dakika <= 0 or sigma_dk <= 1e-8:
        return 0.0

    x = math.log(anlik_fiyat / hedef_alt)
    mu = drift_dk - 0.5 * (sigma_dk ** 2)
    payda = sigma_dk * math.sqrt(float(dakika))
    z1 = (-x - mu * dakika) / payda
    z2 = (-x + mu * dakika) / payda
    ustel_arg = max(-50.0, min(50.0, (-2.0 * mu * x) / (sigma_dk ** 2)))
    olasilik = _norm_cdf(z1) + math.exp(ustel_arg) * _norm_cdf(z2)
    return round(min(99.9, max(0.1, olasilik * 100.0)), 1)


def ust_bariyer_olasiligi(
    anlik_fiyat: float,
    hedef_ust: float,
    sigma_dk: float,
    dakika: int,
    drift_dk: float = 0.0,
) -> float:
    """Fiyatın verilen süre içinde hedef_ust (TP1 / TP2) seviyesine veya üstüne değme olasılığı (%)."""
    if hedef_ust <= 0 or anlik_fiyat <= 0:
        return 0.0
    if anlik_fiyat >= hedef_ust:
        return 100.0
    if dakika <= 0 or sigma_dk <= 1e-8:
        return 0.0

    b = math.log(hedef_ust / anlik_fiyat)  # b > 0
    mu = drift_dk - 0.5 * (sigma_dk ** 2)
    payda = sigma_dk * math.sqrt(float(dakika))
    z1 = (-b + mu * dakika) / payda
    z2 = (-b - mu * dakika) / payda
    ustel_arg = max(-50.0, min(50.0, (2.0 * mu * b) / (sigma_dk ** 2)))
    olasilik = _norm_cdf(z1) + math.exp(ustel_arg) * _norm_cdf(z2)
    return round(min(99.9, max(0.1, olasilik * 100.0)), 1)


def _gunluk_baglam_getir(hisse: str, ticker: str, piyasa: str) -> dict[str, Any]:
    simdi = time.time()
    with _KILIT:
        kayit = _GUNLUK_ONBELLEK.get(ticker)
        if kayit and (simdi - kayit[1]) < _GUNLUK_TTL_SN:
            return kayit[0]

    sonuc: dict[str, Any] = {"sma50": None, "sma200": None, "rsi_1d": None, "onceki_kapanis": None}

    try:
        r7000 = _SESSION.get(
            "http://127.0.0.1:7000/api/grafik",
            params={"hisse": hisse, "piyasa": "BINANCE" if piyasa == "KRIPTO" else piyasa, "zaman_dilimi": "1d"},
            timeout=2.5,
        )
        if r7000.status_code == 200:
            j = r7000.json()
            gv = j.get("grafik_verisi") or []
            if len(gv) >= 20:
                closes = np.array([float(b["close"]) for b in gv], dtype=float)
                sonuc["sma50"] = round(float(np.mean(closes[-50:])), 4) if len(closes) >= 50 else None
                sonuc["sma200"] = round(float(np.mean(closes[-200:])), 4) if len(closes) >= 200 else None
                sonuc["rsi_1d"] = (j.get("rsi_ozet") or {}).get("guncel")
                sonuc["onceki_kapanis"] = float(closes[-2]) if len(closes) >= 2 else float(closes[-1])
                with _KILIT:
                    _GUNLUK_ONBELLEK[ticker] = (sonuc, simdi)
                return sonuc
    except Exception:
        pass

    try:
        ry = _SESSION.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
            params={"interval": "1d", "range": "1y", "includePrePost": "false"},
            timeout=5,
        )
        if ry.status_code == 200:
            res = ry.json()["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            closes = np.array([c for c in (q.get("close") or []) if c is not None], dtype=float)
            if len(closes) >= 20:
                sonuc["sma50"] = round(float(np.mean(closes[-50:])), 4) if len(closes) >= 50 else None
                sonuc["sma200"] = round(float(np.mean(closes[-200:])), 4) if len(closes) >= 200 else None
                rsi_d = wilder_rsi_hesapla(closes, 14)
                sonuc["rsi_1d"] = round(float(rsi_d[-1]), 2) if np.isfinite(rsi_d[-1]) else None
                sonuc["onceki_kapanis"] = float(closes[-2]) if len(closes) >= 2 else float(closes[-1])
    except Exception:
        pass

    with _KILIT:
        _GUNLUK_ONBELLEK[ticker] = (sonuc, simdi)
    return sonuc


def _kalan_seans_dakikasi(piyasa: str) -> tuple[int, bool, str]:
    simdi_tr = datetime.now(TR_TZ)
    if piyasa == "KRIPTO":
        return 240, True, "7/24 Açık (4s Pencere)"

    if piyasa == "BIST":
        hafta_sonu = simdi_tr.weekday() >= 5
        acik = (not hafta_sonu) and (
            (simdi_tr.hour > 10 or (simdi_tr.hour == 10 and simdi_tr.minute >= 0))
            and (simdi_tr.hour < 18 or (simdi_tr.hour == 18 and simdi_tr.minute <= 5))
        )
        if acik:
            kapanis = simdi_tr.replace(hour=18, minute=0, second=0, microsecond=0)
            kalan = max(1, int((kapanis - simdi_tr).total_seconds() / 60))
            return kalan, True, f"BIST Seans Açık ({kalan} dk kaldı)"
        return 240, False, "BIST Seans Kapalı (Sonraki Seans Projeksiyonu)"

    simdi_ny = datetime.now(NY_TZ)
    hafta_sonu = simdi_ny.weekday() >= 5
    acilis_ny = simdi_ny.replace(hour=9, minute=30, second=0, microsecond=0)
    kapanis_ny = simdi_ny.replace(hour=16, minute=0, second=0, microsecond=0)
    if (not hafta_sonu) and (acilis_ny <= simdi_ny <= kapanis_ny):
        kalan = max(1, int((kapanis_ny - simdi_ny).total_seconds() / 60))
        return kalan, True, f"ABD Seansı Açık ({kalan} dk kaldı · {simdi_ny.strftime('%H:%M')} NY)"
    return 390, False, f"ABD Normal Seans Dışı ({simdi_ny.strftime('%H:%M')} NY)"


def _fiyat_parse(v: Any) -> float | None:
    if v in (None, "", 0, "0", "null"):
        return None
    try:
        f = float(v)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def tek_hisse_canli_analiz(kayit: dict[str, Any]) -> dict[str, Any]:
    """Tek sembol için Alım Emri veya Elimde Var (TP1/TP2/Stop) canlı analizi."""
    hisse = str(kayit.get("hisse", "HPE")).strip().upper()
    piyasa_ham = str(kayit.get("piyasa", "ABD"))
    mod = str(kayit.get("mod") or "ALIM").strip().upper()
    if mod not in ("ALIM", "POZISYON"):
        mod = "ALIM"

    emir_fiyati = _fiyat_parse(kayit.get("emir_fiyati"))  # ALIM modunda limit emir, POZISYON modunda maliyet
    stop_fiyati = _fiyat_parse(kayit.get("stop_fiyati"))
    tp1_fiyati = _fiyat_parse(kayit.get("tp1_fiyati") or kayit.get("hedef_fiyati"))
    tp2_fiyati = _fiyat_parse(kayit.get("tp2_fiyati"))

    ticker, piyasa = sembol_coz(hisse, piyasa_ham)
    t0 = time.perf_counter()

    try:
        resp = _SESSION.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
            params={"interval": "1m", "range": "5d", "includePrePost": "false"},
            timeout=6,
        )
        resp.raise_for_status()
        payload = resp.json()["chart"]["result"][0]
        meta = payload.get("meta") or {}
        timestamps = payload.get("timestamp") or []
        quote = (payload.get("indicators") or {}).get("quote", [{}])[0]

        rows = []
        for ts, o, h, l, c, v in zip(
            timestamps,
            quote.get("open") or [],
            quote.get("high") or [],
            quote.get("low") or [],
            quote.get("close") or [],
            quote.get("volume") or [],
        ):
            if c is None or o is None or h is None or l is None:
                continue
            rows.append({
                "ts": int(ts),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": float(v or 0.0),
            })

        if len(rows) < 25:
            return {"hisse": hisse, "piyasa": piyasa, "mod": mod, "durum": "hata", "mesaj": "Yeterli 1dk veri bulunamadı."}

        df = pd.DataFrame(rows)
        baglam_tz = NY_TZ if piyasa == "ABD" else TR_TZ
        df["dt"] = pd.to_datetime(df["ts"], unit="s", utc=True).dt.tz_convert(baglam_tz)
        df["gun"] = df["dt"].dt.strftime("%Y-%m-%d")

        canli_p = meta.get("regularMarketPrice")
        if isinstance(canli_p, (int, float)) and canli_p > 0:
            son_idx = df.index[-1]
            cp = float(canli_p)
            df.loc[son_idx, "close"] = cp
            df.loc[son_idx, "high"] = max(float(df.loc[son_idx, "high"]), cp)
            df.loc[son_idx, "low"] = min(float(df.loc[son_idx, "low"]), cp)

        son_fiyat = float(df["close"].iloc[-1])
        son_gun = str(df["gun"].iloc[-1])
        df_bugun = df[df["gun"] == son_gun].copy()
        if len(df_bugun) < 3:
            df_bugun = df.tail(120).copy()

        gunluk_baglam = _gunluk_baglam_getir(hisse, ticker, piyasa)
        onceki_kapanis = (
            gunluk_baglam.get("onceki_kapanis")
            or meta.get("previousClose")
            or meta.get("chartPreviousClose")
            or float(df_bugun["open"].iloc[0])
        )
        degisim_yuzde = ((son_fiyat - float(onceki_kapanis)) / max(float(onceki_kapanis), 1e-8)) * 100.0

        # Bugünkü Seans VWAP
        tipik_fiyat = (df_bugun["high"] + df_bugun["low"] + df_bugun["close"]) / 3.0
        toplam_hacim = float(df_bugun["volume"].sum())
        if toplam_hacim > 0:
            vwap_serisi = (tipik_fiyat * df_bugun["volume"]).cumsum() / df_bugun["volume"].replace(0, np.nan).cumsum()
            vwap_serisi = vwap_serisi.ffill().fillna(df_bugun["close"])
            vwap = float(vwap_serisi.iloc[-1])
        else:
            vwap_serisi = df_bugun["close"].expanding().mean()
            vwap = float(vwap_serisi.iloc[-1])

        vwap_fark_yuzde = ((son_fiyat - vwap) / max(vwap, 1e-8)) * 100.0
        gun_yuksek = float(df_bugun["high"].max())
        gun_dusuk = float(df_bugun["low"].min())
        gun_acilis = float(df_bugun["open"].iloc[0])
        zirveye_uzaklik_yuzde = ((gun_yuksek - son_fiyat) / max(son_fiyat, 1e-8)) * 100.0

        # RSI(14): 1dk, 15dk, 1g
        rsi_1m_arr = wilder_rsi_hesapla(df["close"].to_numpy(dtype=float), 14)
        rsi_1m = round(float(rsi_1m_arr[-1]), 1) if np.isfinite(rsi_1m_arr[-1]) else 50.0

        df_15m = (
            df.set_index("dt")
            .resample("15min")
            .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
            .dropna(subset=["close"])
        )
        rsi_15m_arr = wilder_rsi_hesapla(df_15m["close"].to_numpy(dtype=float), 14)
        rsi_15m = round(float(rsi_15m_arr[-1]), 1) if len(rsi_15m_arr) and np.isfinite(rsi_15m_arr[-1]) else rsi_1m
        rsi_1d = gunluk_baglam.get("rsi_1d")

        # Hacim İvmesi & Üst Fitil Analizi
        dolu_hacim = df_bugun[df_bugun["volume"] > 0]["volume"]
        if len(dolu_hacim) >= 12:
            son_5dk_hacim = float(dolu_hacim.iloc[-5:].mean())
            onceki_25dk_hacim = float(dolu_hacim.iloc[-30:-5].mean()) if len(dolu_hacim) >= 30 else float(dolu_hacim.iloc[:-5].mean())
            acilis_30dk_hacim = float(dolu_hacim.iloc[:min(30, len(dolu_hacim))].mean())
        elif len(dolu_hacim) >= 3:
            son_5dk_hacim = float(dolu_hacim.iloc[-3:].mean())
            onceki_25dk_hacim = float(dolu_hacim.mean())
            acilis_30dk_hacim = onceki_25dk_hacim
        else:
            son_5dk_hacim = onceki_25dk_hacim = acilis_30dk_hacim = 0.0

        hacim_ivmesi = round(son_5dk_hacim / max(onceki_25dk_hacim, 1.0), 2) if onceki_25dk_hacim > 0 else 1.0
        acilis_orani = round(son_5dk_hacim / max(acilis_30dk_hacim, 1.0), 2) if acilis_30dk_hacim > 0 else 1.0

        fiyat_5dk_once = float(df_bugun["close"].iloc[-min(6, len(df_bugun))])
        degisim_5dk_yuzde = ((son_fiyat - fiyat_5dk_once) / max(fiyat_5dk_once, 1e-8)) * 100.0

        son3 = df_bugun.tail(4)
        ust_fitil_orani = 0.0
        toplam_menzil = float((son3["high"] - son3["low"]).sum())
        if toplam_menzil > 1e-8:
            ust_fitiller = (son3["high"] - np.maximum(son3["open"], son3["close"])).sum()
            ust_fitil_orani = round(float(ust_fitiller / toplam_menzil), 2)

        rets_all = df.groupby("gun")["close"].pct_change().dropna().to_numpy()
        rets_today = df_bugun["close"].pct_change().dropna().to_numpy()
        sig_all = float(np.std(rets_all)) if len(rets_all) >= 20 else 0.002
        sig_today = float(np.std(rets_today[-60:])) if len(rets_today) >= 15 else sig_all
        sigma_1m = 0.65 * sig_today + 0.35 * sig_all

        kalan_dk, seans_acik, seans_etiket = _kalan_seans_dakikasi(piyasa)

        # Ham Mikro-Yapı Sınıflandırması + Son 30dk Kopuş Hafızası (Retest vs Tuzak)
        zirvede_mi = zirveye_uzaklik_yuzde <= 0.18 and son_fiyat > gun_acilis
        yukari_hareket = degisim_5dk_yuzde >= 0.12 or son_fiyat > vwap * 1.002

        # Son 30dk içinde önceki seans zirvesini yüksek hacimle kırıp kırmadığını kontrol et
        yakin_kopus_var = False
        eski_zirve = gun_yuksek
        kopus_saati_str = ""
        if len(df_bugun) >= 40:
            pencere_son = min(28, len(df_bugun) // 2)
            df_onceki = df_bugun.iloc[:-pencere_son]
            df_yakin = df_bugun.iloc[-pencere_son:]
            eski_zirve = float(df_onceki["high"].max())
            ort_baz_hacim = float(df_onceki[df_onceki["volume"] > 0]["volume"].tail(35).mean() or 0.0)
            kiran_barlar = df_yakin[
                (df_yakin["high"] > eski_zirve * 1.0005)
                & (df_yakin["volume"] >= max(ort_baz_hacim * 1.65, 1.0))
            ]
            if not kiran_barlar.empty and ort_baz_hacim > 0:
                yakin_kopus_var = True
                ilk_kiran = kiran_barlar.iloc[0]
                kopus_saati_str = pd.Timestamp(ilk_kiran["dt"]).tz_convert(TR_TZ).strftime("%H:%M")

        if zirvede_mi and hacim_ivmesi >= 1.45 and ust_fitil_orani <= 0.38:
            kopus_tipi = "GERÇEK HACİMLİ KOPUŞ"
            kopus_renk = "danger"
            kopus_ozet = (
                f"Gün içi zirve ({gun_yuksek:.2f}) hacim patlamasıyla ({hacim_ivmesi:.2f}x) kırılıyor! "
                f"Alıcı momentumu çok güçlü."
            )
        elif yakin_kopus_var and son_fiyat >= eski_zirve * 0.9985:
            kopus_tipi = "KOPUŞ SONRASI TUTUNMA (RETEST)"
            kopus_renk = "accent"
            kopus_ozet = (
                f"Saat {kopus_saati_str} TSİ'de önceki zirve ({eski_zirve:.2f}) yüksek hacimle kırıldı! "
                f"Şu an düşük hacimle ({hacim_ivmesi:.2f}x) kırılan direnç üstünde dinleniyor (Retest). "
                f"{eski_zirve * 0.997:.2f} altına inmediği sürece kopuş geçerlidir."
            )
        elif yakin_kopus_var and son_fiyat < eski_zirve * 0.9965:
            kopus_tipi = "BAŞARISIZ KOPUŞ (BOĞA TUZAĞI)"
            kopus_renk = "warn"
            kopus_ozet = (
                f"Saat {kopus_saati_str} TSİ'deki {eski_zirve:.2f} kırılımı kalıcı olamadı ve fiyat tekrar direncin altına sarktı! "
                f"VWAP ({vwap:.2f}) yönüne geri çekilme potansiyeli arttı."
            )
        elif (zirveye_uzaklik_yuzde <= 0.45 or yukari_hareket) and (hacim_ivmesi < 1.08 or rsi_15m >= 68.5 or ust_fitil_orani >= 0.45):
            kopus_tipi = "SAHTE YÜKSELİŞ / HACİMSİZ SÜZÜLME"
            kopus_renk = "warn"
            nedenler = []
            if hacim_ivmesi < 1.08:
                nedenler.append(f"hacim zayıf ({hacim_ivmesi:.2f}x)")
            if rsi_15m >= 68.5:
                nedenler.append(f"15dk RSI şişkin ({rsi_15m})")
            if ust_fitil_orani >= 0.45:
                nedenler.append(f"üstten satış fitili var (%{int(ust_fitil_orani*100)})")
            kopus_ozet = (
                f"Fiyat yukarıda görünse de {', '.join(nedenler)}. "
                f"VWAP ({vwap:.2f}) yönüne soluklanma olasılığı yüksek."
            )
        elif degisim_5dk_yuzde <= -0.25 and hacim_ivmesi >= 2.1:
            kopus_tipi = "SERT SATIŞ BASKISI (DÜŞEN BIÇAK)"
            kopus_renk = "danger"
            kopus_ozet = (
                f"Son 5 dakikada yüksek hacimli ({hacim_ivmesi:.2f}x) sert satış var! "
                f"Destek tutunması görülmeden acele edilmemeli."
            )
        elif son_fiyat <= vwap * 1.001 and rsi_15m <= 52.0:
            kopus_tipi = "VWAP / DESTEK ALIM BÖLGESİNDE"
            kopus_renk = "success"
            kopus_ozet = (
                f"Fiyat seans ortalaması VWAP ({vwap:.2f}) civarında sakinleşti (15dk RSI: {rsi_15m}). "
                f"Şişkinlik yok, sağlıklı bölge."
            )
        else:
            kopus_tipi = "DENGELİ KONSOLİDASYON"
            kopus_renk = "neutral"
            kopus_ozet = (
                f"Fiyat VWAP ({vwap:.2f}) ile gün zirvesi ({gun_yuksek:.2f}) arasında dengeli dalgalanıyor "
                f"(5dk Hacim: {hacim_ivmesi:.2f}x, 15dk RSI: {rsi_15m})."
            )

        drift_dk = (0.0025 / 390.0) if degisim_yuzde > 0.8 else 0.0
        iptal_tetik = round(gun_yuksek * 1.0018, 4)

        olasilik_30dk = None
        olasilik_60dk = None
        olasilik_seans = None
        emir_uzaklik_yuzde = None
        pnl_yuzde = None
        tp1_uzaklik_yuzde = None
        tp2_uzaklik_yuzde = None
        tp1_olasilik_seans = None
        tp2_olasilik_seans = None

        aksiyon_baslik = kopus_tipi
        aksiyon_renk = kopus_renk
        aksiyon_detay = kopus_ozet
        alarm_kodu = "YOK"

        # -------------------------------------------------------------------
        # MOD 1: ALIM EMRİ BEKLİYOR ("ALIM")
        # -------------------------------------------------------------------
        if mod == "ALIM":
            if emir_fiyati is not None:
                emir_uzaklik_yuzde = round(((son_fiyat - emir_fiyati) / son_fiyat) * 100.0, 2)
                olasilik_30dk = alt_bariyer_olasiligi(son_fiyat, emir_fiyati, sigma_1m, min(30, kalan_dk), drift_dk)
                olasilik_60dk = alt_bariyer_olasiligi(son_fiyat, emir_fiyati, sigma_1m, min(60, kalan_dk), drift_dk)
                olasilik_seans = alt_bariyer_olasiligi(son_fiyat, emir_fiyati, sigma_1m, kalan_dk, drift_dk)

                if son_fiyat <= emir_fiyati:
                    if kopus_tipi == "SERT SATIŞ BASKISI (DÜŞEN BIÇAK)":
                        aksiyon_baslik = f"EMİR FİYATINA GELDİ ({emir_fiyati}) AMA SERT SATIŞ VAR!"
                        aksiyon_renk = "danger"
                        alarm_kodu = "DUSEN_BICAK"
                    else:
                        aksiyon_baslik = f"HEDEF ALIM FİYATINDA ({emir_fiyati}) · EŞLEŞTİ!"
                        aksiyon_renk = "success"
                        alarm_kodu = "EMIR_ESLESTI"
                elif kopus_tipi == "SERT SATIŞ BASKISI (DÜŞEN BIÇAK)":
                    aksiyon_baslik = f"DÜŞEN BIÇAK UYARISI · HACİMLİ SATIŞ ({hacim_ivmesi}x)"
                    aksiyon_renk = "danger"
                    alarm_kodu = "DUSEN_BICAK"
                elif kopus_tipi == "GERÇEK HACİMLİ KOPUŞ" and olasilik_seans < 55.0:
                    aksiyon_baslik = f"HACİMLİ KOPUŞ BAŞLADI · EMRİ ({emir_fiyati}) GÖZDEN GEÇİR!"
                    aksiyon_renk = "danger"
                    alarm_kodu = "HACIMLI_KOPUS"
                elif kopus_tipi == "KOPUŞ SONRASI TUTUNMA (RETEST)":
                    aksiyon_baslik = f"KOPUŞ ÜSTÜNDE TUTUNUYOR ({eski_zirve:.2f} Üstü) · ALT EMİR ({emir_fiyati}) ZORLAŞTI (%{olasilik_seans})"
                    aksiyon_renk = "accent"
                elif kopus_tipi == "BAŞARISIZ KOPUŞ (BOĞA TUZAĞI)":
                    aksiyon_baslik = f"KOPUŞ TUZAK KALDI · EMRİ ({emir_fiyati}) BEKLET (Olasılık %{olasilik_seans})"
                    aksiyon_renk = "warn"
                elif kopus_tipi == "SAHTE YÜKSELİŞ / HACİMSİZ SÜZÜLME":
                    aksiyon_baslik = f"EMRİ ({emir_fiyati}) KORU · KOVALAMA (Olasılık %{olasilik_seans})"
                    aksiyon_renk = "warn"
                elif olasilik_seans >= 60.0:
                    aksiyon_baslik = f"EMRİ ({emir_fiyati}) BEKLET · EŞLEŞME OLASILIĞI YÜKSEK (%{olasilik_seans})"
                    aksiyon_renk = "accent"
                else:
                    aksiyon_baslik = f"EMİR UZAKLAŞTI (%{olasilik_seans}) · VWAP ({vwap:.2f}) İZLENEBİLİR"
                    aksiyon_renk = "neutral"

        # -------------------------------------------------------------------
        # MOD 2: ELİMDE VAR — POZİSYON / TP1 / TP2 / STOP TAKİBİ ("POZISYON")
        # -------------------------------------------------------------------
        else:
            if emir_fiyati is not None:
                pnl_yuzde = round(((son_fiyat - emir_fiyati) / emir_fiyati) * 100.0, 2)
            if tp1_fiyati is not None:
                tp1_uzaklik_yuzde = round(((tp1_fiyati - son_fiyat) / son_fiyat) * 100.0, 2)
                tp1_olasilik_seans = ust_bariyer_olasiligi(son_fiyat, tp1_fiyati, sigma_1m, kalan_dk, drift_dk)
            if tp2_fiyati is not None:
                tp2_uzaklik_yuzde = round(((tp2_fiyati - son_fiyat) / son_fiyat) * 100.0, 2)
                tp2_olasilik_seans = ust_bariyer_olasiligi(son_fiyat, tp2_fiyati, sigma_1m, kalan_dk, drift_dk)

            # Pozisyon kartındaki ana olasılık göstergesini aktif hedefe bağla
            aktif_hedef = tp2_fiyati if (tp1_fiyati and son_fiyat >= tp1_fiyati and tp2_fiyati) else (tp1_fiyati or tp2_fiyati)
            if aktif_hedef:
                olasilik_30dk = ust_bariyer_olasiligi(son_fiyat, aktif_hedef, sigma_1m, min(30, kalan_dk), drift_dk)
                olasilik_60dk = ust_bariyer_olasiligi(son_fiyat, aktif_hedef, sigma_1m, min(60, kalan_dk), drift_dk)
                olasilik_seans = ust_bariyer_olasiligi(son_fiyat, aktif_hedef, sigma_1m, kalan_dk, drift_dk)

            # 1) STOP KONTROLÜ
            if stop_fiyati is not None and son_fiyat <= stop_fiyati:
                aksiyon_baslik = f"🛑 STOP SEVİYESİ KIRILDI ({stop_fiyati})!"
                aksiyon_renk = "danger"
                aksiyon_detay = (
                    f"Fiyat ({son_fiyat:.2f}) belirlediğiniz Stop ({stop_fiyati:.2f}) altına indi "
                    f"(5dk Hacim: {hacim_ivmesi}x). Risk yönetimi planınızı uygulayın."
                )
                alarm_kodu = "STOP_KIRILDI"
            elif stop_fiyati is not None and ((son_fiyat - stop_fiyati) / son_fiyat) <= 0.008:
                aksiyon_baslik = f"⚠️ STOP SINIRINA ÇOK YAKIN ({stop_fiyati})!"
                aksiyon_renk = "warn"
                aksiyon_detay = f"Fiyat stop seviyesinin %0.8 yakınına indi. Hacim ivmesi: {hacim_ivmesi}x."
                alarm_kodu = "STOP_YAKIN"

            # 2) TP2 ANA HEDEF KONTROLÜ
            elif tp2_fiyati is not None and son_fiyat >= tp2_fiyati * 0.998:
                if hacim_ivmesi >= 1.50 and ust_fitil_orani <= 0.35:
                    aksiyon_baslik = f"🚀 ANA HEDEF TP2 ({tp2_fiyati}) HACİMLİ KIRILIYOR!"
                    aksiyon_detay = (
                        f"TP2 ana hedefine ulaşıldı ve hacim çok güçlü ({hacim_ivmesi}x)! "
                        f"Büyük kısmı realize edip kalanına yakın iz süren stop koyabilirsiniz."
                    )
                else:
                    aksiyon_baslik = f"🏆 ANA HEDEF TP2 ({tp2_fiyati}) GELDİ · KÂR AL!"
                    aksiyon_detay = (
                        f"Formasyonun ana hedefi TP2 ({tp2_fiyati}) tamamlandı "
                        f"(Hacim: {hacim_ivmesi}x, 15dk RSI: {rsi_15m}). Kâr realizasyonu için ideal bölge."
                    )
                aksiyon_renk = "success"
                alarm_kodu = "TP2_ULASILDI"

            # 3) TP1 (1. HEDEF) BÖLGESİ KARAR MOTORU: TUTUP TP2'YE Mİ SÜRELİM YOKSA SATALIM MI?
            elif tp1_fiyati is not None and son_fiyat >= tp1_fiyati * 0.996:
                if hacim_ivmesi >= 1.40 and ust_fitil_orani <= 0.40 and rsi_15m < 78.0:
                    aksiyon_baslik = f"💰 TP1 ({tp1_fiyati}) HACİMLİ GEÇİLİYOR · %50 SAT + STOPU MALİYETE ÇEK -> TP2 SÜR!"
                    aksiyon_renk = "success"
                    aksiyon_detay = (
                        f"TP1 ulaşıldı ve alıcı hacmi güçlü ({hacim_ivmesi}x)! Yarısını realize edip "
                        f"kalan yarının stopunu maliyetinize ({emir_fiyati or 'giriş'}) çekerek sıfır riskle TP2 ({tp2_fiyati or 'üst hedef'}) bekleyin."
                    )
                    alarm_kodu = "TP1_GUCLU_KIRILIM"
                else:
                    aksiyon_baslik = f"⚠️ TP1 ({tp1_fiyati}) BÖLGESİNDE YORULMA · KÂR AL (TP2 RİSKLİ)!"
                    aksiyon_renk = "warn"
                    aksiyon_detay = (
                        f"TP1 hedefinde hacim zayıfladı ({hacim_ivmesi}x) / satış fitili (%{int(ust_fitil_orani*100)}) veya "
                        f"15dk RSI şişkin ({rsi_15m}). Pozisyonun büyük kısmında kâr almak güvenli."
                    )
                    alarm_kodu = "TP1_YORULMA_KAR_AL"

            # 4) NORMAL POZİSYON TAKİBİ (Maliyet - TP1 arası)
            else:
                kar_str = f"Kâr/Zarar: {'+' if (pnl_yuzde or 0) >= 0 else ''}{pnl_yuzde}%" if pnl_yuzde is not None else "Pozisyon Aktif"
                hedef_str = f" · TP1 ({tp1_fiyati}) Kalan: +%{tp1_uzaklik_yuzde}" if tp1_uzaklik_yuzde is not None else ""
                tp2_str = f" · TP2 ({tp2_fiyati}): +%{tp2_uzaklik_yuzde}" if tp2_uzaklik_yuzde is not None else ""
                aksiyon_baslik = f"💼 POZİSYON TAKİPTE ({kar_str}) · {kopus_tipi}"
                aksiyon_renk = "success" if (pnl_yuzde or 0) >= 0 else "neutral"
                aksiyon_detay = f"{kopus_ozet}{hedef_str}{tp2_str}"

        # Grafik serileri
        df_bugun["vwap"] = vwap_serisi
        df_grafik = df_bugun.tail(240)

        mumlar = []
        hacim_barlari = []
        vwap_cizgisi = []
        for _, r in df_grafik.iterrows():
            t_sec = int(r["ts"])
            o_v, h_v, l_v, c_v = (
                round(float(r["open"]), 4),
                round(float(r["high"]), 4),
                round(float(r["low"]), 4),
                round(float(r["close"]), 4),
            )
            mumlar.append({"time": t_sec, "open": o_v, "high": h_v, "low": l_v, "close": c_v})
            hacim_barlari.append({
                "time": t_sec,
                "value": round(float(r["volume"]), 0),
                "color": "rgba(38,166,154,0.55)" if c_v >= o_v else "rgba(239,83,80,0.55)",
            })
            vwap_cizgisi.append({"time": t_sec, "value": round(float(r["vwap"]), 4)})

        simdi_saat = datetime.now(TR_TZ).strftime("%H:%M:%S")
        gecmis_anahtar = f"{piyasa}:{hisse}"
        with _KILIT:
            gecmis = _OLAY_GECMISI.setdefault(gecmis_anahtar, [])
            if not gecmis or gecmis[0]["durum"] != kopus_tipi:
                gecmis.insert(0, {
                    "saat": simdi_saat,
                    "fiyat": round(son_fiyat, 4),
                    "durum": kopus_tipi,
                    "hacim": f"{hacim_ivmesi}x",
                })
                del gecmis[8:]
            olay_kopyasi = list(gecmis)

        gecikme_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        return {
            "durum": "basarili",
            "hisse": hisse,
            "ticker": ticker,
            "piyasa": piyasa,
            "mod": mod,
            "guncelleme_saati": simdi_saat,
            "olay_gecmisi": olay_kopyasi,
            "gecikme_ms": gecikme_ms,
            "seans_acik": seans_acik,
            "seans_etiket": seans_etiket,
            "kalan_dakika": kalan_dk,
            "son_fiyat": round(son_fiyat, 4),
            "degisim_yuzde": round(degisim_yuzde, 2),
            "degisim_5dk_yuzde": round(degisim_5dk_yuzde, 2),
            "vwap": round(vwap, 4),
            "vwap_fark_yuzde": round(vwap_fark_yuzde, 2),
            "gun_acilis": round(gun_acilis, 4),
            "gun_yuksek": round(gun_yuksek, 4),
            "gun_dusuk": round(gun_dusuk, 4),
            "zirveye_uzaklik_yuzde": round(zirveye_uzaklik_yuzde, 2),
            "iptal_tetik_fiyati": iptal_tetik,
            "sma50": gunluk_baglam.get("sma50"),
            "sma200": gunluk_baglam.get("sma200"),
            "rsi_1m": rsi_1m,
            "rsi_15m": rsi_15m,
            "rsi_1d": rsi_1d,
            "son_5dk_ort_hacim": round(son_5dk_hacim, 0),
            "onceki_25dk_ort_hacim": round(onceki_25dk_hacim, 0),
            "hacim_ivmesi": hacim_ivmesi,
            "acilis_hacim_orani": acilis_orani,
            "ust_fitil_orani": ust_fitil_orani,
            "sigma_1m_yuzde": round(sigma_1m * 100.0, 3),
            "kopus_tipi": kopus_tipi,
            "kopus_renk": kopus_renk,
            "kopus_ozet": kopus_ozet,
            "emir_fiyati": emir_fiyati,
            "stop_fiyati": stop_fiyati,
            "tp1_fiyati": tp1_fiyati,
            "tp2_fiyati": tp2_fiyati,
            "hedef_fiyati": tp1_fiyati,  # geriye dönük uyumluluk
            "emir_uzaklik_yuzde": emir_uzaklik_yuzde,
            "pnl_yuzde": pnl_yuzde,
            "tp1_uzaklik_yuzde": tp1_uzaklik_yuzde,
            "tp2_uzaklik_yuzde": tp2_uzaklik_yuzde,
            "tp1_olasilik_seans": tp1_olasilik_seans,
            "tp2_olasilik_seans": tp2_olasilik_seans,
            "olasilik_30dk": olasilik_30dk,
            "olasilik_60dk": olasilik_60dk,
            "olasilik_seans": olasilik_seans,
            "aksiyon_baslik": aksiyon_baslik,
            "aksiyon_renk": aksiyon_renk,
            "aksiyon_detay": aksiyon_detay,
            "alarm_kodu": alarm_kodu,
            "mumlar": mumlar,
            "hacim_barlari": hacim_barlari,
            "vwap_cizgisi": vwap_cizgisi,
        }
    except Exception as exc:
        return {
            "durum": "hata",
            "hisse": hisse,
            "piyasa": piyasa,
            "mod": mod,
            "emir_fiyati": emir_fiyati,
            "mesaj": str(exc),
        }


def coklu_canli_analiz(izleme_listesi: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not izleme_listesi:
        return []
    sonuclar: list[dict[str, Any]] = [{}] * len(izleme_listesi)
    with ThreadPoolExecutor(max_workers=min(8, len(izleme_listesi))) as havuz:
        gelecekler = {
            havuz.submit(tek_hisse_canli_analiz, kayit): idx
            for idx, kayit in enumerate(izleme_listesi)
        }
        for gelecek in as_completed(gelecekler):
            idx = gelecekler[gelecek]
            try:
                sonuclar[idx] = gelecek.result()
            except Exception as exc:
                sonuclar[idx] = {
                    "durum": "hata",
                    "hisse": izleme_listesi[idx].get("hisse", "?"),
                    "mesaj": str(exc),
                }
    return sonuclar
