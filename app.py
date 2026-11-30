# -*- coding: utf-8 -*-
"""
CANLI KOPUŞ, VWAP, TP1/TP2 VE TELEGRAM RADARI (PORT 7005 v2) — FLASK SUNUCUSU
==============================================================================
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

from flask import Flask, jsonify, render_template, request, send_from_directory

import radar_motoru
from telegram_servisi import TelegramServisi

PROJE_DIZINI = os.path.dirname(os.path.abspath(__file__))
LISTE_DOSYASI = os.path.join(PROJE_DIZINI, "izleme_listesi.json")
GENEL_AYAR_DOSYASI = os.path.join(PROJE_DIZINI, "radar_ayarlar.json")
DEFAULT_PORT = 7005

app = Flask(__name__)
app.json.ensure_ascii = False
app.config["TEMPLATES_AUTO_RELOAD"] = True

VARSAYILAN_LISTE: list[dict[str, Any]] = [
    {"hisse": "HPE", "piyasa": "ABD", "mod": "ALIM", "emir_fiyati": 44.52, "stop_fiyati": 41.45, "tp1_fiyati": 59.06, "tp2_fiyati": 73.56},
    {"hisse": "MPC", "piyasa": "ABD", "mod": "ALIM", "emir_fiyati": 367.50, "stop_fiyati": 337.50, "tp1_fiyati": 416.20, "tp2_fiyati": 525.68},
    {"hisse": "CTSH", "piyasa": "ABD", "mod": "ALIM", "emir_fiyati": 62.77, "stop_fiyati": 57.90, "tp1_fiyati": 73.92, "tp2_fiyati": 81.26},
]

_VARSAYILAN_TP_HARITASI = {
    "HPE": (59.06, 73.56),
    "MPC": (416.20, 525.68),
    "CTSH": (73.92, 81.26),
    "MNST": (45.68, 51.80),
}

def _aralik_yukle() -> float:
    if os.path.exists(GENEL_AYAR_DOSYASI):
        try:
            with open(GENEL_AYAR_DOSYASI, "r", encoding="utf-8") as f:
                v = float((json.load(f) or {}).get("aralik_sn", 5))
            return max(2.0, min(300.0, v))
        except Exception:
            pass
    return 5.0


def _aralik_kaydet(sn: float) -> float:
    deger = round(max(2.0, min(300.0, float(sn))), 1)
    try:
        with open(GENEL_AYAR_DOSYASI, "w", encoding="utf-8") as f:
            json.dump({"aralik_sn": deger}, f, indent=2)
    except OSError:
        pass
    return deger


_DURUM_KILIT = threading.Lock()
_SON_VERILER: list[dict[str, Any]] = []
_SON_GUNCELLEME_TS: float = 0.0
_SON_ISTEK_TS: float = time.time()
_YENILEME_ARALIGI_SN: float = _aralik_yukle()


def _kayit_normalize(k: dict[str, Any]) -> dict[str, Any]:
    h = str(k.get("hisse") or "").strip().upper()
    _, p = radar_motoru.sembol_coz(h, str(k.get("piyasa") or "ABD"))
    mod = str(k.get("mod") or "ALIM").strip().upper()
    if mod not in ("ALIM", "POZISYON"):
        mod = "ALIM"

    tp1 = _sayi_coz(k.get("tp1_fiyati") if "tp1_fiyati" in k else k.get("hedef_fiyati"))
    tp2 = _sayi_coz(k.get("tp2_fiyati"))
    if h in _VARSAYILAN_TP_HARITASI and tp2 is None:
        v_tp1, v_tp2 = _VARSAYILAN_TP_HARITASI[h]
        if tp1 is None or abs(tp1 - v_tp2) < 0.05:
            tp1 = v_tp1
        tp2 = v_tp2

    return {
        "hisse": h,
        "piyasa": p,
        "mod": mod,
        "emir_fiyati": _sayi_coz(k.get("emir_fiyati")),
        "stop_fiyati": _sayi_coz(k.get("stop_fiyati")),
        "tp1_fiyati": tp1,
        "tp2_fiyati": tp2,
    }


def _sayi_coz(deger: Any) -> float | None:
    if deger in (None, "", "null"):
        return None
    try:
        v = float(str(deger).replace(",", ".").strip())
        return round(v, 4) if v > 0 else None
    except (TypeError, ValueError):
        return None


def _listeyi_oku() -> list[dict[str, Any]]:
    if not os.path.exists(LISTE_DOSYASI):
        _listeyi_yaz(VARSAYILAN_LISTE)
        return list(VARSAYILAN_LISTE)
    try:
        with open(LISTE_DOSYASI, "r", encoding="utf-8") as f:
            veri = json.load(f)
        if isinstance(veri, list) and veri:
            norm = [_kayit_normalize(x) for x in veri if isinstance(x, dict) and x.get("hisse")]
            return norm or list(VARSAYILAN_LISTE)
    except Exception:
        pass
    return list(VARSAYILAN_LISTE)


def _listeyi_yaz(liste: list[dict[str, Any]]) -> None:
    try:
        gecici = LISTE_DOSYASI + ".tmp"
        with open(gecici, "w", encoding="utf-8") as f:
            json.dump(liste, f, ensure_ascii=False, indent=2)
        os.replace(gecici, LISTE_DOSYASI)
    except OSError:
        pass


def _dahili_kaydet_ve_tara(ham_kayit: dict[str, Any]) -> list[dict[str, Any]]:
    yeni_kayit = _kayit_normalize(ham_kayit)
    liste = _listeyi_oku()
    guncellendi = False
    for idx, k in enumerate(liste):
        if k["hisse"] == yeni_kayit["hisse"] and k["piyasa"] == yeni_kayit["piyasa"]:
            # Yeni kayıtta boş bırakılan stop/tp1/tp2 varsa ve sadece mod/emir değişiyorsa koruma desteği
            if ham_kayit.get("_koru_eksikler"):
                for alan in ("stop_fiyati", "tp1_fiyati", "tp2_fiyati", "emir_fiyati"):
                    if yeni_kayit.get(alan) is None and k.get(alan) is not None:
                        yeni_kayit[alan] = k[alan]
            liste[idx] = yeni_kayit
            guncellendi = True
            break
    if not guncellendi:
        if len(liste) >= 12:
            liste.pop(0)
        liste.append(yeni_kayit)
    _listeyi_yaz(liste)
    return _simdi_tara()


def _dahili_sil_ve_tara(hisse: str, piyasa: str = "") -> tuple[bool, str]:
    h = hisse.strip().upper()
    p = piyasa.strip().upper()
    liste = _listeyi_oku()
    yeni = [
        k for k in liste
        if not (k["hisse"] == h and (not p or k["piyasa"] == p))
    ]
    if len(yeni) == len(liste):
        return False, f"{h} izleme listesinde bulunamadı."
    if not yeni:
        return False, "İzleme listesinde en az 1 hisse kalmalıdır."
    _listeyi_yaz(yeni)
    _simdi_tara()
    return True, f"{h} listeden kaldırıldı."


def _canli_getir(zorla: bool = False) -> list[dict[str, Any]]:
    with _DURUM_KILIT:
        yas = time.time() - _SON_GUNCELLEME_TS
        veriler = list(_SON_VERILER)
        aralik = _YENILEME_ARALIGI_SN
    if zorla or not veriler or yas > max(aralik + 1.5, 4.0):
        return _simdi_tara()
    return veriler


tg_servis = TelegramServisi(
    liste_oku_fn=_listeyi_oku,
    kaydet_fn=_dahili_kaydet_ve_tara,
    sil_fn=_dahili_sil_ve_tara,
    canli_getir_fn=_canli_getir,
)


def _simdi_tara() -> list[dict[str, Any]]:
    global _SON_VERILER, _SON_GUNCELLEME_TS
    liste = _listeyi_oku()
    sonuclar = radar_motoru.coklu_canli_analiz(liste)
    with _DURUM_KILIT:
        _SON_VERILER = sonuclar
        _SON_GUNCELLEME_TS = time.time()
    try:
        tg_servis.otomatik_bildirim_kontrol(sonuclar)
    except Exception:
        pass
    return sonuclar


def _arka_plan_dongusu() -> None:
    """Tarayıcı açıksa VEYA Telegram otomatik bildirimi kuruluysa 5 saniyede bir kesintisiz tarar."""
    while True:
        try:
            tg_bilgi = tg_servis.durum_bilgisi()
            tg_aktif = bool(tg_bilgi.get("token_var") and tg_bilgi.get("aktif"))
            tarayici_aktif = (time.time() - _SON_ISTEK_TS) < 180.0
            if tg_aktif or tarayici_aktif:
                _simdi_tara()
        except Exception:
            pass
        time.sleep(_YENILEME_ARALIGI_SN)


_ARKA_PLAN_BASLADI = False


def arka_plani_baslat() -> None:
    global _ARKA_PLAN_BASLADI
    if not _ARKA_PLAN_BASLADI:
        _ARKA_PLAN_BASLADI = True
        tg_servis.baslat()
        threading.Thread(target=_arka_plan_dongusu, name="radar-5sn-loop", daemon=True).start()


@app.route("/")
def ana_sayfa():
    global _SON_ISTEK_TS
    _SON_ISTEK_TS = time.time()
    arka_plani_baslat()
    if os.path.exists(os.path.join(PROJE_DIZINI, "templates", "index.html")):
        return render_template("index.html")
    return send_from_directory(PROJE_DIZINI, "index.html")


@app.route("/manifest.json")
def pwa_manifest():
    klasor = os.path.join(PROJE_DIZINI, "static") if os.path.exists(os.path.join(PROJE_DIZINI, "static", "manifest.json")) else PROJE_DIZINI
    return send_from_directory(klasor, "manifest.json", mimetype="application/manifest+json")


@app.route("/sw.js")
def pwa_sw():
    klasor = os.path.join(PROJE_DIZINI, "static") if os.path.exists(os.path.join(PROJE_DIZINI, "static", "sw.js")) else PROJE_DIZINI
    return send_from_directory(klasor, "sw.js", mimetype="application/javascript")


@app.route("/static/<path:dosya>")
def pwa_statik_yedek(dosya: str):
    klasor = os.path.join(PROJE_DIZINI, "static") if os.path.exists(os.path.join(PROJE_DIZINI, "static", dosya)) else PROJE_DIZINI
    return send_from_directory(klasor, dosya)


@app.route("/api/saglik")
def saglik():
    return jsonify({
        "durum": "ok",
        "port": DEFAULT_PORT,
        "izlenen_adet": len(_listeyi_oku()),
        "telegram": tg_servis.durum_bilgisi(),
        "son_guncelleme_sn_once": round(time.time() - _SON_GUNCELLEME_TS, 1) if _SON_GUNCELLEME_TS else None,
    })


@app.route("/api/canli-durum", methods=["GET"])
def canli_durum():
    global _SON_ISTEK_TS
    _SON_ISTEK_TS = time.time()
    arka_plani_baslat()

    zorla = str(request.args.get("yenile", "0")).lower() in ("1", "true")
    veriler = _canli_getir(zorla=zorla)
    with _DURUM_KILIT:
        yas = time.time() - _SON_GUNCELLEME_TS

    return jsonify({
        "durum": "basarili",
        "aralik_sn": _YENILEME_ARALIGI_SN,
        "yas_sn": round(max(0.0, yas), 1),
        "izleme_listesi": _listeyi_oku(),
        "telegram": tg_servis.durum_bilgisi(),
        "sonuclar": veriler,
    })


@app.route("/api/liste/ekle-guncelle", methods=["POST"])
def liste_ekle_guncelle():
    global _SON_ISTEK_TS
    _SON_ISTEK_TS = time.time()
    data = request.get_json(silent=True) or {}
    hisse = str(data.get("hisse") or "").strip().upper()
    if not hisse:
        return jsonify({"durum": "hata", "mesaj": "Hisse kodu boş olamaz."}), 400

    liste = _listeyi_oku()
    mevcut_mu = any(k["hisse"] == hisse for k in liste)
    if not mevcut_mu and len(liste) >= 12:
        return jsonify({"durum": "hata", "mesaj": "5 saniyelik canlı radarda en fazla 12 sembol izlenebilir."}), 400

    veriler = _dahili_kaydet_ve_tara(data)
    return jsonify({"durum": "basarili", "izleme_listesi": _listeyi_oku(), "sonuclar": veriler})


@app.route("/api/liste/sil", methods=["POST"])
def liste_sil():
    data = request.get_json(silent=True) or {}
    ok, msg = _dahili_sil_ve_tara(str(data.get("hisse") or ""), str(data.get("piyasa") or ""))
    if not ok:
        return jsonify({"durum": "hata", "mesaj": msg}), 400
    return jsonify({"durum": "basarili", "izleme_listesi": _listeyi_oku(), "sonuclar": _canli_getir(False)})


@app.route("/api/liste/basa-al", methods=["POST"])
def liste_basa_al():
    data = request.get_json(silent=True) or {}
    h = str(data.get("hisse") or "").strip().upper()
    p = str(data.get("piyasa") or "").strip().upper()
    liste = _listeyi_oku()
    secilen = [k for k in liste if k["hisse"] == h and (not p or k["piyasa"] == p)]
    diger = [k for k in liste if not (k["hisse"] == h and (not p or k["piyasa"] == p))]
    if not secilen:
        return jsonify({"durum": "hata", "mesaj": "Hisse bulunamadı."}), 404
    yeni = secilen + diger
    _listeyi_yaz(yeni)
    veriler = _simdi_tara()
    return jsonify({"durum": "basarili", "izleme_listesi": yeni, "sonuclar": veriler})


@app.route("/api/ayar/aralik", methods=["POST"])
def ayar_aralik():
    global _YENILEME_ARALIGI_SN
    data = request.get_json(silent=True) or {}
    try:
        ham = float(str(data.get("aralik_sn", 5)).replace(",", "."))
    except (TypeError, ValueError):
        return jsonify({"durum": "hata", "mesaj": "Geçersiz saniye değeri."}), 400
    yeni = _aralik_kaydet(ham)
    with _DURUM_KILIT:
        _YENILEME_ARALIGI_SN = yeni
    return jsonify({"durum": "basarili", "aralik_sn": yeni})


@app.route("/api/telegram/durum", methods=["GET"])
def telegram_durum():
    return jsonify({"durum": "basarili", "telegram": tg_servis.durum_bilgisi()})


@app.route("/api/telegram/kaydet", methods=["POST"])
def telegram_kaydet():
    arka_plani_baslat()
    data = request.get_json(silent=True) or {}
    ok, mesaj = tg_servis.ayarlari_guncelle(
        bot_token=data.get("bot_token"),
        chat_id=data.get("chat_id"),
        aktif=data.get("aktif"),
        soguma_dakika=data.get("soguma_dakika"),
    )
    return jsonify({
        "durum": "basarili" if ok else "hata",
        "mesaj": mesaj,
        "telegram": tg_servis.durum_bilgisi(),
    }), (200 if ok else 400)


@app.route("/api/telegram/test", methods=["POST"])
def telegram_test():
    sonuclar = _canli_getir(False)
    ozet, butonlar = tg_servis._toplu_durum_mesaji(sonuclar)
    ok, mesaj = tg_servis.mesaj_gonder(
        "🔔 <b>Port 7005 Canlı Radar Test Bildirimi Başarılı!</b>\n\n" + ozet,
        butonlar=butonlar,
    )
    return jsonify({"durum": "basarili" if ok else "hata", "mesaj": mesaj}), (200 if ok else 400)


if __name__ == "__main__":
    # Bulut ortamında env üzerinden Telegram bilgisi verilmişse otomatik yükle
    env_tok = os.environ.get("RADAR_TELEGRAM_TOKEN", "").strip()
    env_chat = os.environ.get("RADAR_TELEGRAM_CHAT_ID", "").strip()
    if env_tok:
        tg_servis.ayarlari_guncelle(bot_token=env_tok, chat_id=env_chat or None, aktif=True)

    arka_plani_baslat()
    port = int(os.environ.get("PORT") or os.environ.get("RADAR_PORT") or str(DEFAULT_PORT))
    host = os.environ.get("RADAR_HOST", "0.0.0.0")
    try:
        from waitress import serve
        print(f"Canlı Kopuş, TP1/TP2 & Telegram Radarı başlatılıyor: http://{host}:{port}", flush=True)
        serve(app, host=host, port=port, threads=8)
    except ImportError:
        app.run(host=host, port=port, debug=False, threaded=True)
