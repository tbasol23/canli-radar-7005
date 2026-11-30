# -*- coding: utf-8 -*-
"""
ÇİFT YÖNLÜ TELEGRAM BOTU VE AKILLI DURUM BİLDİRİM SERVİSİ (PORT 7005)
=====================================================================
- Sıfır ek kütüphane bağımlılığı (yalnızca standart `requests` kullanır).
- Web arayüzünden Bot Token girildiğinde anında bağlanır; telefondan `/start`
  yazıldığında Chat ID boşsa otomatik algılayıp kaydeder.
- Telefondan komutlar ve satır-içi (inline) butonlarla:
  * `/start`, `/panel`  -> Butonlu kontrol paneli
  * `/durum`            -> Tüm izlenen hisselerin canlı özeti
  * `HPE` veya `/kontrol HPE` -> Tek hisse detaylı analiz + tek tuş aksiyon butonları
  * `/izle HPE 44.35 41.45 59.06 73.56` -> Alım emri takibine ekler
  * `/elimde HPE 44.51 41.45 59.06 73.56` -> Elimde Var (TP1/TP2/Stop) takibine ekler
  * `/sil HPE`          -> Listeden kaldırır
- Her 5 saniyelik taramada önemli bir olay oluştuğunda (Emir Eşleşti, Gerçek
  Hacimli Kopuş, Düşen Bıçak, TP1 Hacimli Kırılım, TP1 Yorulma, TP2 Geldi,
  Stop Kırıldı) soğuma süresine (spam korumasına) uyarak anında bildirim atar.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable

import requests

PROJE_DIZINI = os.path.dirname(os.path.abspath(__file__))
AYAR_DOSYASI = os.path.join(PROJE_DIZINI, "telegram_ayarlar.json")

VARSAYILAN_AYAR = {
    "bot_token": "",
    "chat_id": "",
    "aktif": True,
    "soguma_dakika": 15,
}


class TelegramServisi:
    def __init__(
        self,
        liste_oku_fn: Callable[[], list[dict[str, Any]]],
        kaydet_fn: Callable[[dict[str, Any]], list[dict[str, Any]]],
        sil_fn: Callable[[str, str], tuple[bool, str]],
        canli_getir_fn: Callable[[bool], list[dict[str, Any]]],
    ) -> None:
        self._liste_oku = liste_oku_fn
        self._kaydet = kaydet_fn
        self._sil = sil_fn
        self._canli_getir = canli_getir_fn

        self._kilit = threading.Lock()
        self._ayarlar = self._ayarlari_yukle()
        self._son_bildirimler: dict[str, float] = {}  # "PIYASA:HISSE:ALARM" -> timestamp
        self._son_update_id: int = 0
        self._bot_kullanici_adi: str | None = None
        self._son_hata: str | None = None
        self._calisiyor = False
        self._session = requests.Session()

    # ------------------------------------------------------------------
    # Ayar Yönetimi
    # ------------------------------------------------------------------
    def _ayarlari_yukle(self) -> dict[str, Any]:
        if os.path.exists(AYAR_DOSYASI):
            try:
                with open(AYAR_DOSYASI, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    out = dict(VARSAYILAN_AYAR)
                    out.update(d)
                    return out
            except Exception:
                pass
        return dict(VARSAYILAN_AYAR)

    def _ayarlari_kaydet(self, yeni: dict[str, Any]) -> None:
        try:
            gecici = AYAR_DOSYASI + ".tmp"
            with open(gecici, "w", encoding="utf-8") as f:
                json.dump(yeni, f, ensure_ascii=False, indent=2)
            os.replace(gecici, AYAR_DOSYASI)
        except OSError:
            pass

    def durum_bilgisi(self) -> dict[str, Any]:
        with self._kilit:
            tok = str(self._ayarlar.get("bot_token") or "").strip()
            maskeli = (tok[:8] + "..." + tok[-5:]) if len(tok) > 15 else (tok if tok else "")
            return {
                "token_var": bool(tok),
                "bot_token": tok,
                "token_maskeli": maskeli,
                "chat_id": str(self._ayarlar.get("chat_id") or ""),
                "aktif": bool(self._ayarlar.get("aktif", True)),
                "soguma_dakika": int(self._ayarlar.get("soguma_dakika", 15)),
                "bot_kullanici_adi": self._bot_kullanici_adi,
                "son_hata": self._son_hata,
            }

    def ayarlari_guncelle(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
        aktif: bool | None = None,
        soguma_dakika: int | None = None,
    ) -> tuple[bool, str]:
        with self._kilit:
            eski_token = self._ayarlar.get("bot_token", "")
            if bot_token is not None:
                self._ayarlar["bot_token"] = bot_token.strip()
            if chat_id is not None:
                self._ayarlar["chat_id"] = str(chat_id).strip()
            if aktif is not None:
                self._ayarlar["aktif"] = bool(aktif)
            if soguma_dakika is not None:
                try:
                    self._ayarlar["soguma_dakika"] = max(1, min(120, int(soguma_dakika)))
                except (TypeError, ValueError):
                    pass
            yeni_token = self._ayarlar["bot_token"]
            if yeni_token != eski_token:
                self._son_update_id = 0
                self._bot_kullanici_adi = None
                self._son_hata = None
            self._ayarlari_kaydet(self._ayarlar)

        if yeni_token:
            ok, bilgi = self._get_me_kontrol(yeni_token)
            if not ok:
                return False, f"Bot Token doğrulanamadı: {bilgi}"
            return True, f"Bağlandı: @{bilgi}"
        return True, "Telegram ayarları kaydedildi (Token boş)."

    def _get_me_kontrol(self, token: str) -> tuple[bool, str]:
        try:
            r = self._session.get(f"https://api.telegram.org/bot{token}/getMe", timeout=6)
            j = r.json()
            if r.status_code == 200 and j.get("ok"):
                uname = (j.get("result") or {}).get("username") or "bot"
                with self._kilit:
                    self._bot_kullanici_adi = uname
                    self._son_hata = None
                return True, uname
            hata = j.get("description") or f"HTTP {r.status_code}"
            with self._kilit:
                self._son_hata = hata
            return False, hata
        except Exception as exc:
            with self._kilit:
                self._son_hata = str(exc)
            return False, str(exc)

    # ------------------------------------------------------------------
    # Mesaj Gönderme Yardımcıları
    # ------------------------------------------------------------------
    def mesaj_gonder(
        self,
        metin: str,
        chat_id: str | None = None,
        butonlar: list[list[dict[str, str]]] | None = None,
    ) -> tuple[bool, str]:
        with self._kilit:
            token = str(self._ayarlar.get("bot_token") or "").strip()
            hedef_chat = str(chat_id or self._ayarlar.get("chat_id") or "").strip()

        if not token:
            return False, "Bot Token girilmemiş."
        if not hedef_chat:
            return False, "Chat ID henüz yok. Lütfen bota Telegram'dan /start yazın veya Chat ID girin."

        payload: dict[str, Any] = {
            "chat_id": hedef_chat,
            "text": metin,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if butonlar:
            payload["reply_markup"] = {"inline_keyboard": butonlar}

        try:
            r = self._session.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json=payload,
                timeout=8,
            )
            j = r.json()
            if r.status_code == 200 and j.get("ok"):
                with self._kilit:
                    self._son_hata = None
                return True, "Gönderildi"
            aciklama = j.get("description") or f"HTTP {r.status_code}"
            with self._kilit:
                self._son_hata = aciklama
            return False, aciklama
        except Exception as exc:
            with self._kilit:
                self._son_hata = str(exc)
            return False, str(exc)

    def _callback_cevapla(self, token: str, callback_id: str, kisa_mesaj: str = "") -> None:
        try:
            self._session.post(
                f"https://api.telegram.org/bot{token}/answerCallbackQuery",
                json={"callback_query_id": callback_id, "text": kisa_mesaj},
                timeout=5,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Biçimlendirme & Buton Şablonları
    # ------------------------------------------------------------------
    @staticmethod
    def _para(v: Any, piyasa: str = "ABD") -> str:
        if v is None:
            return "—"
        b = "₺" if piyasa == "BIST" else "$"
        f = float(v)
        return f"{b}{f:.2f}" if f >= 1 else f"{b}{f:.4f}"

    def _ana_panel_butonlari(self) -> list[list[dict[str, str]]]:
        with self._kilit:
            oto_acik = bool(self._ayarlar.get("aktif", True))
        oto_yazi = "🔕 Oto Bildirimi Kapat" if oto_acik else "🔔 Oto Bildirimi Aç"
        return [
            [
                {"text": "📊 Canlı Durum Özeti", "callback_data": "CMD:DURUM"},
                {"text": "🔄 Şimdi Tazele", "callback_data": "CMD:TAZELE"},
            ],
            [
                {"text": oto_yazi, "callback_data": "CMD:OTOTOGGLE"},
                {"text": "❓ Komut Rehberi", "callback_data": "CMD:YARDIM"},
            ],
        ]

    def _hisse_aksiyon_butonlari(self, s: dict[str, Any]) -> list[list[dict[str, str]]]:
        h = s["hisse"]
        p = s["piyasa"]
        if s.get("mod") == "POZISYON":
            return [
                [
                    {"text": "🛡 Stopu Maliyete Çek", "callback_data": f"BE:{p}:{h}"},
                    {"text": "🎯 Alım Moduna Dön", "callback_data": f"TOALIM:{p}:{h}"},
                ],
                [
                    {"text": "🔄 Yenile", "callback_data": f"CHK:{p}:{h}"},
                    {"text": "🗑 Listeden Sil", "callback_data": f"DEL:{p}:{h}"},
                ],
            ]
        return [
            [
                {"text": "🎯 Emri VWAP'a Çek", "callback_data": f"VWAP:{p}:{h}"},
                {"text": "💼 Aldım (TP1/TP2 Geç)", "callback_data": f"TOPOZ:{p}:{h}"},
            ],
            [
                {"text": "🔄 Yenile", "callback_data": f"CHK:{p}:{h}"},
                {"text": "🗑 Listeden Sil", "callback_data": f"DEL:{p}:{h}"},
            ],
        ]

    def _tek_hisse_mesaji(self, s: dict[str, Any]) -> str:
        if s.get("durum") != "basarili":
            return f"⚠️ <b>{s.get('hisse')}</b> verisi alınamadı: {s.get('mesaj')}"
        p = s["piyasa"]
        mod_etiket = "💼 ELİMDE VAR (Pozisyon)" if s.get("mod") == "POZISYON" else "🎯 ALIM EMRİ BEKLİYOR"
        satirlar = [
            f"⚡ <b>{s['hisse']} ({p})</b> · {mod_etiket}",
            f"━━━━━━━━━━━━━━━━━━",
            f"💵 <b>Canlı Fiyat:</b> {self._para(s['son_fiyat'], p)} ({s['degisim_yuzde']:+.2f}%)",
            f"📐 <b>Seans VWAP:</b> {self._para(s['vwap'], p)} ({s['vwap_fark_yuzde']:+.2f}%)",
            f"📊 <b>5dk Hacim Hızı:</b> {s['hacim_ivmesi']}x · <b>Üst Fitil:</b> %{int(s['ust_fitil_orani']*100)}",
            f"📈 <b>RSI(14):</b> 1dk: <code>{s['rsi_1m']}</code> | 15dk: <code>{s['rsi_15m']}</code> | 1g: <code>{s.get('rsi_1d') or '—'}</code>",
        ]
        if s.get("mod") == "POZISYON":
            pnl = s.get("pnl_yuzde")
            pnl_s = f"{pnl:+.2f}%" if pnl is not None else "—"
            satirlar.append(f"💰 <b>Maliyet:</b> {self._para(s.get('emir_fiyati'), p)} (K/Z: <b>{pnl_s}</b>)")
            satirlar.append(
                f"🎯 <b>TP1:</b> {self._para(s.get('tp1_fiyati'), p)} | "
                f"<b>TP2:</b> {self._para(s.get('tp2_fiyati'), p)} | "
                f"<b>Stop:</b> {self._para(s.get('stop_fiyati'), p)}"
            )
        else:
            satirlar.append(
                f"🎯 <b>Limit Emir:</b> {self._para(s.get('emir_fiyati'), p)} · "
                f"<b>Seans Olasılığı:</b> <b>%{s.get('olasilik_seans') if s.get('olasilik_seans') is not None else '—'}</b> "
                f"(30dk: %{s.get('olasilik_30dk') or '—'})"
            )
            if s.get("tp1_fiyati") or s.get("tp2_fiyati") or s.get("stop_fiyati"):
                satirlar.append(
                    f"🧭 <b>Plan:</b> Stop {self._para(s.get('stop_fiyati'), p)} | "
                    f"TP1 {self._para(s.get('tp1_fiyati'), p)} | TP2 {self._para(s.get('tp2_fiyati'), p)}"
                )

        satirlar.append(f"\n🧠 <b>Karar:</b> {s['aksiyon_baslik']}")
        satirlar.append(f"<i>{s.get('aksiyon_detay') or s.get('kopus_ozet')}</i>")
        return "\n".join(satirlar)

    def _toplu_durum_mesaji(self, sonuclar: list[dict[str, Any]]) -> tuple[str, list[list[dict[str, str]]]]:
        if not sonuclar:
            return "📋 İzleme listesi boş.", self._ana_panel_butonlari()

        satirlar = ["📊 <b>CANLI RADAR DURUM ÖZETİ (Port 7005)</b>", "━━━━━━━━━━━━━━━━━━"]
        hisse_buton_satiri: list[dict[str, str]] = []
        butonlar: list[list[dict[str, str]]] = []

        for s in sonuclar:
            if s.get("durum") != "basarili":
                satirlar.append(f"• <b>{s.get('hisse')}</b>: Veri hatası")
                continue
            p = s["piyasa"]
            ikon = "💼" if s.get("mod") == "POZISYON" else "🎯"
            if s.get("mod") == "POZISYON":
                pnl = s.get("pnl_yuzde")
                ek = f"K/Z: {pnl:+.2f}% | TP1:{self._para(s.get('tp1_fiyati'), p)} TP2:{self._para(s.get('tp2_fiyati'), p)}" if pnl is not None else "Pozisyonda"
            else:
                ek = (
                    f"Emir: {self._para(s.get('emir_fiyati'), p)} (<b>%{s.get('olasilik_seans')}</b>)"
                    if s.get("emir_fiyati")
                    else f"VWAP: {self._para(s.get('vwap'), p)}"
                )
            satirlar.append(
                f"{ikon} <b>{s['hisse']}</b>: {self._para(s['son_fiyat'], p)} ({s['degisim_yuzde']:+.2f}%)\n"
                f"   └ {ek} · <i>{s['kopus_tipi']}</i>"
            )
            hisse_buton_satiri.append({"text": f"🔍 {s['hisse']}", "callback_data": f"CHK:{p}:{s['hisse']}"})
            if len(hisse_buton_satiri) == 3:
                butonlar.append(hisse_buton_satiri)
                hisse_buton_satiri = []

        if hisse_buton_satiri:
            butonlar.append(hisse_buton_satiri)
        butonlar.extend(self._ana_panel_butonlari())
        return "\n".join(satirlar), butonlar

    # ------------------------------------------------------------------
    # 5 Saniyelik Otomatik Bildirim Kontrolü
    # ------------------------------------------------------------------
    def otomatik_bildirim_kontrol(self, sonuclar: list[dict[str, Any]]) -> None:
        with self._kilit:
            aktif = bool(self._ayarlar.get("aktif", True))
            token = str(self._ayarlar.get("bot_token") or "").strip()
            chat_id = str(self._ayarlar.get("chat_id") or "").strip()
            soguma_sn = int(self._ayarlar.get("soguma_dakika", 15)) * 60.0

        if not (aktif and token and chat_id):
            return

        simdi = time.time()
        for s in sonuclar:
            if s.get("durum") != "basarili":
                continue
            kod = s.get("alarm_kodu") or "YOK"
            if kod == "YOK":
                continue

            anahtar = f"{s['piyasa']}:{s['hisse']}:{kod}"
            with self._kilit:
                son_ts = self._son_bildirimler.get(anahtar, 0.0)
                if (simdi - son_ts) < soguma_sn:
                    continue
                self._son_bildirimler[anahtar] = simdi

            baslik_harita = {
                "EMIR_ESLESTI": "🎯 <b>ALIM EMRİ FİYATINA GELDİ!</b>",
                "HACIMLI_KOPUS": "🔴 <b>GERÇEK HACİMLİ KOPUŞ UYARISI!</b>",
                "DUSEN_BICAK": "⚠️ <b>SERT SATIŞ / DÜŞEN BIÇAK UYARISI!</b>",
                "TP1_GUCLU_KIRILIM": "💰 <b>TP1 HACİMLİ GEÇİLİYOR -> TP2'YE SÜR!</b>",
                "TP1_YORULMA_KAR_AL": "⚠️ <b>TP1 BÖLGESİNDE YORULMA -> KÂR AL!</b>",
                "TP2_ULASILDI": "🏆 <b>ANA HEDEF TP2 GELDİ!</b>",
                "STOP_KIRILDI": "🛑 <b>STOP SEVİYESİ KIRILDI!</b>",
                "STOP_YAKIN": "⚠️ <b>STOP SINIRINA ÇOK YAKLAŞTI!</b>",
            }
            ust = baslik_harita.get(kod, "🔔 <b>RADAR UYARISI</b>")
            metin = f"{ust}\n\n" + self._tek_hisse_mesaji(s)
            self.mesaj_gonder(metin, chat_id=chat_id, butonlar=self._hisse_aksiyon_butonlari(s))

    # ------------------------------------------------------------------
    # Komut ve Buton İşleyici (Long-Polling)
    # ------------------------------------------------------------------
    def _komut_rehberi(self) -> str:
        return (
            "📖 <b>TELEGRAM KOMUT REHBERİ</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "• <code>/durum</code> — İzlenen tüm hisselerin canlı özeti\n"
            "• <code>HPE</code> — Sadece hisse kodunu yazarsanız detaylı canlı kart + butonlar gelir\n"
            "• <code>/izle HPE 44.35 41.45 59.06 73.56</code>\n"
            "  <i>(Alım Emri takibi: Hisse Emir Stop TP1 TP2)</i>\n"
            "• <code>/elimde HPE 44.50 41.45 59.06 73.56</code>\n"
            "  <i>(Elimde Var takibi: Hisse Maliyet Stop TP1 TP2)</i>\n"
            "• <code>/izle BIST THYAO 310 295 340 370</code>\n"
            "  <i>(BIST veya KRIPTO için başına piyasayı yazabilirsiniz)</i>\n"
            "• <code>/sil HPE</code> — Listeden kaldırır\n"
            "• <code>/panel</code> — Butonlu ana menüyü açar"
        )

    def _ekle_komutu_coz(self, parcalar: list[str], mod: str) -> tuple[bool, str, dict[str, Any] | None]:
        """`/izle [PIYASA] HISSE FIYAT [STOP] [TP1] [TP2]` dizisini çözer."""
        if len(parcalar) < 2:
            ornek = "/izle HPE 44.35 41.45 59.06 73.56" if mod == "ALIM" else "/elimde HPE 44.50 41.45 59.06 73.56"
            return False, f"Eksik parametre. Örnek:\n<code>{ornek}</code>", None

        kalan = [p.strip() for p in parcalar[1:] if p.strip()]
        piyasa = "ABD"
        if kalan[0].upper() in ("ABD", "BIST", "KRIPTO", "BINANCE"):
            piyasa = "KRIPTO" if kalan[0].upper() == "BINANCE" else kalan[0].upper()
            kalan = kalan[1:]

        if not kalan:
            return False, "Hisse kodu belirtilmedi.", None

        hisse = kalan[0].upper()
        sayilar: list[float | None] = []
        for s in kalan[1:5]:
            try:
                sayilar.append(round(float(s.replace(",", ".")), 4))
            except ValueError:
                sayilar.append(None)
        while len(sayilar) < 4:
            sayilar.append(None)

        kayit = {
            "hisse": hisse,
            "piyasa": piyasa,
            "mod": mod,
            "emir_fiyati": sayilar[0],
            "stop_fiyati": sayilar[1],
            "tp1_fiyati": sayilar[2],
            "tp2_fiyati": sayilar[3],
        }
        return True, "", kayit

    def _gelen_mesaj_isle(self, chat_id: str, metin: str) -> None:
        # Chat ID henüz kayıtlı değilse otomatik kaydet
        with self._kilit:
            kayitli_chat = str(self._ayarlar.get("chat_id") or "").strip()
            if not kayitli_chat:
                self._ayarlar["chat_id"] = str(chat_id)
                self._ayarlari_kaydet(self._ayarlar)
            elif kayitli_chat != str(chat_id):
                # Güvenlik: farklı bir yabancı chat_id ise yanıt verme
                return

        temiz = metin.strip()
        if not temiz:
            return
        parcalar = temiz.split()
        komut = parcalar[0].lower().split("@")[0]

        if komut in ("/start", "/panel", "/menu"):
            sonuclar = self._canli_getir(False)
            ozet, butonlar = self._toplu_durum_mesaji(sonuclar)
            hosgeldin = (
                f"✅ <b>Canlı Kopuş · VWAP · TP1/TP2 Radarı Aktif!</b>\n"
                f"Chat ID: <code>{chat_id}</code>\n\n{ozet}"
            )
            self.mesaj_gonder(hosgeldin, chat_id=chat_id, butonlar=butonlar)
        elif komut in ("/durum", "/liste"):
            sonuclar = self._canli_getir(True)
            ozet, butonlar = self._toplu_durum_mesaji(sonuclar)
            self.mesaj_gonder(ozet, chat_id=chat_id, butonlar=butonlar)
        elif komut in ("/yardim", "/help"):
            self.mesaj_gonder(self._komut_rehberi(), chat_id=chat_id, butonlar=self._ana_panel_butonlari())
        elif komut in ("/izle", "/alim", "/ekle"):
            ok, hata, kayit = self._ekle_komutu_coz(parcalar, "ALIM")
            if not ok or not kayit:
                self.mesaj_gonder(hata, chat_id=chat_id)
                return
            sonuclar = self._kaydet(kayit)
            bul = next((x for x in sonuclar if x.get("hisse") == kayit["hisse"]), None)
            if bul:
                self.mesaj_gonder(
                    "✅ <b>Alım Takibine Eklendi!</b>\n\n" + self._tek_hisse_mesaji(bul),
                    chat_id=chat_id,
                    butonlar=self._hisse_aksiyon_butonlari(bul),
                )
        elif komut in ("/elimde", "/pozisyon", "/aldim"):
            ok, hata, kayit = self._ekle_komutu_coz(parcalar, "POZISYON")
            if not ok or not kayit:
                self.mesaj_gonder(hata, chat_id=chat_id)
                return
            sonuclar = self._kaydet(kayit)
            bul = next((x for x in sonuclar if x.get("hisse") == kayit["hisse"]), None)
            if bul:
                self.mesaj_gonder(
                    "💼 <b>Elimde Var (TP1/TP2/Stop) Takibine Alındı!</b>\n\n" + self._tek_hisse_mesaji(bul),
                    chat_id=chat_id,
                    butonlar=self._hisse_aksiyon_butonlari(bul),
                )
        elif komut == "/sil" and len(parcalar) >= 2:
            hedef = parcalar[1].upper()
            ok, msg = self._sil(hedef, "")
            self.mesaj_gonder(f"{'🗑' if ok else '⚠️'} {msg}", chat_id=chat_id, butonlar=self._ana_panel_butonlari())
        elif komut == "/kontrol" and len(parcalar) >= 2:
            hedef = parcalar[1].upper()
            sonuclar = self._canli_getir(True)
            bul = next((x for x in sonuclar if x.get("hisse") == hedef), None)
            if bul:
                self.mesaj_gonder(self._tek_hisse_mesaji(bul), chat_id=chat_id, butonlar=self._hisse_aksiyon_butonlari(bul))
            else:
                self.mesaj_gonder(f"İzleme listesinde <b>{hedef}</b> bulunamadı. Eklemek için: <code>/izle {hedef} FİYAT</code>", chat_id=chat_id)
        else:
            # Doğrudan sembol adı yazıldıysa (örn: "HPE")
            aday = temiz.upper()
            sonuclar = self._canli_getir(True)
            bul = next((x for x in sonuclar if x.get("hisse") == aday), None)
            if bul:
                self.mesaj_gonder(self._tek_hisse_mesaji(bul), chat_id=chat_id, butonlar=self._hisse_aksiyon_butonlari(bul))
            else:
                self.mesaj_gonder(self._komut_rehberi(), chat_id=chat_id, butonlar=self._ana_panel_butonlari())

    def _callback_isle(self, token: str, cq: dict[str, Any]) -> None:
        cq_id = str(cq.get("id") or "")
        veri = str(cq.get("data") or "")
        msg = cq.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or "")

        with self._kilit:
            kayitli = str(self._ayarlar.get("chat_id") or "").strip()
            if kayitli and chat_id != kayitli:
                return

        if veri == "CMD:DURUM":
            self._callback_cevapla(token, cq_id, "Durum getiriliyor...")
            ozet, btn = self._toplu_durum_mesaji(self._canli_getir(False))
            self.mesaj_gonder(ozet, chat_id=chat_id, butonlar=btn)
        elif veri == "CMD:TAZELE":
            self._callback_cevapla(token, cq_id, "Canlı veriler yenileniyor...")
            ozet, btn = self._toplu_durum_mesaji(self._canli_getir(True))
            self.mesaj_gonder(ozet, chat_id=chat_id, butonlar=btn)
        elif veri == "CMD:OTOTOGGLE":
            with self._kilit:
                yeni_durum = not bool(self._ayarlar.get("aktif", True))
                self._ayarlar["aktif"] = yeni_durum
                self._ayarlari_kaydet(self._ayarlar)
            etiket = "Açıldı 🔔" if yeni_durum else "Kapatıldı 🔕"
            self._callback_cevapla(token, cq_id, f"Otomatik bildirim: {etiket}")
            self.mesaj_gonder(f"Otomatik anlık bildirimler: <b>{etiket}</b>", chat_id=chat_id, butonlar=self._ana_panel_butonlari())
        elif veri == "CMD:YARDIM":
            self._callback_cevapla(token, cq_id)
            self.mesaj_gonder(self._komut_rehberi(), chat_id=chat_id, butonlar=self._ana_panel_butonlari())
        elif ":" in veri:
            parca = veri.split(":")
            eylem = parca[0]
            piyasa = parca[1] if len(parca) > 1 else "ABD"
            hisse = parca[2] if len(parca) > 2 else ""

            mevcut_liste = self._liste_oku()
            kayit = next((dict(k) for k in mevcut_liste if k.get("hisse") == hisse and k.get("piyasa") == piyasa), None)

            if eylem == "CHK":
                self._callback_cevapla(token, cq_id, f"{hisse} yenileniyor...")
                sonuclar = self._canli_getir(True)
                bul = next((x for x in sonuclar if x.get("hisse") == hisse and x.get("piyasa") == piyasa), None)
                if bul:
                    self.mesaj_gonder(self._tek_hisse_mesaji(bul), chat_id=chat_id, butonlar=self._hisse_aksiyon_butonlari(bul))
            elif eylem == "VWAP" and kayit:
                sonuclar = self._canli_getir(False)
                bul = next((x for x in sonuclar if x.get("hisse") == hisse and x.get("piyasa") == piyasa), None)
                if bul and bul.get("vwap"):
                    kayit["emir_fiyati"] = round(float(bul["vwap"]), 2)
                    yeni_sonuclar = self._kaydet(kayit)
                    guncel = next((x for x in yeni_sonuclar if x.get("hisse") == hisse), bul)
                    self._callback_cevapla(token, cq_id, f"Emir VWAP ({kayit['emir_fiyati']}) yapıldı")
                    self.mesaj_gonder(
                        f"🎯 <b>{hisse} Emri VWAP'a ({kayit['emir_fiyati']}) Çekildi!</b>\n\n" + self._tek_hisse_mesaji(guncel),
                        chat_id=chat_id,
                        butonlar=self._hisse_aksiyon_butonlari(guncel),
                    )
            elif eylem == "TOPOZ" and kayit:
                sonuclar = self._canli_getir(False)
                bul = next((x for x in sonuclar if x.get("hisse") == hisse and x.get("piyasa") == piyasa), None)
                kayit["mod"] = "POZISYON"
                if not kayit.get("emir_fiyati") and bul:
                    kayit["emir_fiyati"] = bul.get("son_fiyat")
                yeni_sonuclar = self._kaydet(kayit)
                guncel = next((x for x in yeni_sonuclar if x.get("hisse") == hisse), bul)
                self._callback_cevapla(token, cq_id, f"{hisse} Elimde Var moduna alındı")
                if guncel:
                    self.mesaj_gonder(
                        f"💼 <b>{hisse} 'Elimde Var' (TP1/TP2/Stop) Moduna Geçti!</b>\n\n" + self._tek_hisse_mesaji(guncel),
                        chat_id=chat_id,
                        butonlar=self._hisse_aksiyon_butonlari(guncel),
                    )
            elif eylem == "TOALIM" and kayit:
                kayit["mod"] = "ALIM"
                yeni_sonuclar = self._kaydet(kayit)
                guncel = next((x for x in yeni_sonuclar if x.get("hisse") == hisse), None)
                self._callback_cevapla(token, cq_id, f"{hisse} Alım moduna döndü")
                if guncel:
                    self.mesaj_gonder(self._tek_hisse_mesaji(guncel), chat_id=chat_id, butonlar=self._hisse_aksiyon_butonlari(guncel))
            elif eylem == "BE" and kayit:
                if kayit.get("emir_fiyati"):
                    kayit["stop_fiyati"] = kayit["emir_fiyati"]
                    yeni_sonuclar = self._kaydet(kayit)
                    guncel = next((x for x in yeni_sonuclar if x.get("hisse") == hisse), None)
                    self._callback_cevapla(token, cq_id, "Stop maliyete çekildi!")
                    if guncel:
                        self.mesaj_gonder(
                            f"🛡 <b>{hisse} Stop-Loss Maliyete ({kayit['stop_fiyati']}) Çekildi (Sıfır Risk)!</b>\n\n"
                            + self._tek_hisse_mesaji(guncel),
                            chat_id=chat_id,
                            butonlar=self._hisse_aksiyon_butonlari(guncel),
                        )
            elif eylem == "DEL":
                ok, m = self._sil(hisse, piyasa)
                self._callback_cevapla(token, cq_id, m)
                self.mesaj_gonder(f"{'🗑' if ok else '⚠️'} {m}", chat_id=chat_id, butonlar=self._ana_panel_butonlari())

    def _polling_dongusu(self) -> None:
        while True:
            with self._kilit:
                token = str(self._ayarlar.get("bot_token") or "").strip()
                offset = self._son_update_id + 1 if self._son_update_id else 0

            if not token:
                time.sleep(3.0)
                continue

            try:
                resp = self._session.get(
                    f"https://api.telegram.org/bot{token}/getUpdates",
                    params={"offset": offset, "timeout": 15, "allowed_updates": json.dumps(["message", "callback_query"])},
                    timeout=22,
                )
                if resp.status_code == 409:
                    with self._kilit:
                        self._son_hata = "409 Çakışma: Bu Bot Token başka bir açık programda daha dinleniyor. Ayrı bir Bot Token kullanın."
                    time.sleep(8.0)
                    continue
                veri = resp.json()
                if not veri.get("ok"):
                    with self._kilit:
                        self._son_hata = veri.get("description") or f"HTTP {resp.status_code}"
                    time.sleep(5.0)
                    continue

                for upd in veri.get("result") or []:
                    uid = int(upd.get("update_id", 0))
                    with self._kilit:
                        if uid > self._son_update_id:
                            self._son_update_id = uid
                    if "message" in upd:
                        m = upd["message"]
                        cid = str((m.get("chat") or {}).get("id") or "")
                        txt = str(m.get("text") or "")
                        if cid and txt:
                            self._gelen_mesaj_isle(cid, txt)
                    elif "callback_query" in upd:
                        self._callback_isle(token, upd["callback_query"])
            except Exception:
                time.sleep(3.0)

    def baslat(self) -> None:
        if not self._calisiyor:
            self._calisiyor = True
            with self._kilit:
                tok = str(self._ayarlar.get("bot_token") or "").strip()
            if tok:
                self._get_me_kontrol(tok)
            threading.Thread(target=self._polling_dongusu, name="telegram-radar-poll", daemon=True).start()
