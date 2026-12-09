#!/usr/bin/env python3
"""
Kleinanzeigen Deal-Sniper v2
- Liest Suchen aus suchen.json
- Filtert nach Preis, Titel, Zubehör und Ausschlussbegriffen
- Erkennt Dubletten (gleicher Titel, Preis, Ort)
- Berechnet eine Netto-Marge nach Gebühren und Versandpuffer
- Schickt neue Treffer per Telegram (mit Vorschaubild, falls vorhanden)
- Schickt einmal pro Woche einen Statusbericht
"""

import html
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

# ════════════════════════════════════════════════════════════════════
#  GLOBALE EINSTELLUNGEN
# ════════════════════════════════════════════════════════════════════
GEBUEHR_PROZENT = 0.10       # grober Abzug für Gebühren/Zahlungsabwicklung beim Verkauf
VERSAND_PUFFER_EUR = 6.0     # Versandkosten beim Weiterverkauf
REPARATUR_PUFFER_EUR = 0.0   # fester Abzug pro Deal, z. B. für Reinigung oder Ersatzteile
VB_TOLERANZ = 0.10           # VB-Inserate bis 10 % über max_preis werden noch gemeldet
MAX_NACHRICHTEN_PRO_SUCHE = 15
SPEICHER_TAGE = 45           # wie lange gesehene IDs gespeichert bleiben
DUBLETTEN_TAGE = 14          # Dubletten-Fenster
ALARM_PAUSE_SEK = 6 * 3600   # Fehler-Alarme höchstens alle 6 h
STATUS_INTERVALL_SEK = 7 * 86400

# Überall ausgeschlossen (Gesuche, Tausch)
GLOBAL_AUSSCHLUSS = [r"^\s*suche\b", r"\bgesuch", r"\btausche?\b"]
# Zubehör statt Komplett-Deal (nur im Titel geprüft)
ZUBEHOER_TITEL = [
    r"^\s*(nur\s+)?(gehäuse|kühler|lüfter|netzteil|kabel|riser|halterung|backplate|kühlkörper|wasserkühlung)\b",
    r"\bnur\s+(gehäuse|netzteil|kühler|lüfter|kabel|bios|halterung)\b",
    r"\bleer\s*gehäuse\b",
    r"\bohne\s+pc\b",
]
# Nur als Hinweis markiert (Bastler-Deals können lohnen)
WARN_WOERTER = [r"defekt", r"bastler", r"kaputt", r"ohne funktion", r"ersatzteil", r"läuft nicht"]

# ════════════════════════════════════════════════════════════════════
BASE = "https://www.kleinanzeigen.de"
SUCHEN_DATEI = Path(__file__).with_name("suchen.json")
STATE_FILE = Path(__file__).with_name("gesehen.json")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def lade_suchen():
    data = json.loads(SUCHEN_DATEI.read_text(encoding="utf-8"))
    return [s for s in data.get("suchen", []) if s.get("aktiv", True)]


SUCHEN = lade_suchen()


# ─── State ──────────────────────────────────────────────────────────
def load_state():
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data.setdefault("ids", {})
    data.setdefault("fp", {})
    data.setdefault("meta", {})
    data.setdefault("stats", {})
    st = data["stats"]
    st.setdefault("treffer", 0)
    st.setdefault("blockiert", 0)
    st.setdefault("fehler", 0)
    st.setdefault("runs", 0)
    st.setdefault("seit", time.time())
    return data


def save_state(state):
    now = time.time()
    cutoff = now - SPEICHER_TAGE * 86400
    state["ids"] = {k: v for k, v in state["ids"].items() if v >= cutoff}
    state["fp"] = {k: v for k, v in state["fp"].items() if v >= now - DUBLETTEN_TAGE * 86400}
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")


# ─── Telegram ───────────────────────────────────────────────────────
def _tg_post(method, payload):
    token = os.environ.get("TELEGRAM_TOKEN")
    url = f"https://api.telegram.org/bot{token}/{method}"
    for _ in range(3):
        try:
            r = requests.post(url, json=payload, timeout=15)
        except requests.RequestException as e:
            log(f"Telegram-Netzwerkfehler ({method}): {type(e).__name__}")
            time.sleep(2)
            continue
        if r.status_code == 200:
            return True
        if r.status_code == 429:
            time.sleep(r.json().get("parameters", {}).get("retry_after", 3) + 1)
            continue
        log(f"Telegram {method} Fehler {r.status_code}: {r.text[:200]}")
        return False
    return False


def tg_send(text, photo=None):
    token = os.environ.get("TELEGRAM_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("— [DRY RUN, kein Telegram konfiguriert] —\n" + text + "\n")
        return True
    if photo:
        ok = _tg_post("sendPhoto", {"chat_id": chat_id, "photo": photo,
                                    "caption": text[:1000], "parse_mode": "HTML"})
        if ok:
            return True
        # Vorschaubild abgelehnt? Dann als normale Nachricht senden.
    return _tg_post("sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML"})


def alarm(state, key, text):
    """Fehler-Alarm, aber nicht öfter als ALARM_PAUSE_SEK."""
    last = state["meta"].get(f"alarm:{key}", 0)
    if time.time() - last >= ALARM_PAUSE_SEK:
        if tg_send(text):
            state["meta"][f"alarm:{key}"] = time.time()


def status_check(state):
    """Schickt einmal pro Woche eine Zusammenfassung."""
    now = time.time()
    st = state["stats"]
    if now - st["seit"] < STATUS_INTERVALL_SEK:
        return
    tg_send(
        "📊 <b>Wochenstatus Sniper</b>\n"
        f"✅ Gemeldete Treffer: {st['treffer']}\n"
        f"🔁 Abrufläufe: {st['runs']}\n"
        f"⛔ Blockaden: {st['blockiert']}\n"
        f"⚠️ Parser-Fehler: {st['fehler']}"
    )
    state["stats"] = {"treffer": 0, "blockiert": 0, "fehler": 0, "runs": 0, "seit": now}


# ─── Abruf & Parsing ────────────────────────────────────────────────
def make_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.7",
    })
    return s


def with_sorting(url):
    p = urlparse(url)
    q = parse_qs(p.query)
    if "sortingField" not in q:
        q["sortingField"] = ["SORTING_DATE"]
    return urlunparse(p._replace(query=urlencode(q, doseq=True)))


def fetch(session, url):
    """Gibt (response|None, status) zurück. Bei 403/429 kein Retry."""
    status = None
    for attempt in range(3):
        try:
            r = session.get(url, timeout=20)
        except requests.RequestException as e:
            log(f"Netzwerkfehler ({type(e).__name__}), Versuch {attempt + 1}")
            time.sleep(2 * (attempt + 1))
            continue
        status = r.status_code
        if status == 200 or status in (403, 429):
            return r, status
        time.sleep(2 * (attempt + 1))
    return None, status


def clean(t):
    return re.sub(r"\s+", " ", t or "").strip()


def parse_price(text):
    m = re.search(r"(\d{1,3}(?:\.\d{3})*|\d+)(?:,(\d{1,2}))?\s*€", text or "")
    if not m:
        return None
    return float(m.group(1).replace(".", "") + ("." + m.group(2) if m.group(2) else ""))


def parse_listings(html_text):
    soup = BeautifulSoup(html_text, "lxml")
    out = []
    for art in soup.select("article[data-adid]"):
        adid = art.get("data-adid")
        link = art.select_one("a[href*='/s-anzeige/']")
        href = art.get("data-href") or (link.get("href") if link else None)
        if not adid or not href:
            continue
        title_el = art.select_one("h2") or link
        price_el = art.select_one("[class*='price-shipping--price'], [class*='--price']")
        desc_el = art.select_one("[class*='description']")
        loc_el = art.select_one("[class*='top--left']")
        date_el = art.select_one("[class*='top--right']")
        img_el = art.select_one("img")

        price_txt = clean(price_el.get_text(" ")) if price_el else ""
        full_txt = clean(art.get_text(" ")).lower()
        price = parse_price(price_txt)
        if price is None and "verschenken" in full_txt:
            price = 0.0

        img = None
        if img_el:
            src = img_el.get("data-imgsrc") or img_el.get("src") or img_el.get("data-src")
            if src and src.startswith("http"):
                img = src

        out.append({
            "id": adid,
            "title": clean(title_el.get_text(" ")) if title_el else "(ohne Titel)",
            "price": price,
            "price_txt": price_txt or ("Zu verschenken" if price == 0.0 else "kein Preis"),
            "vb": bool(re.search(r"\bVB\b", price_txt)),
            "versand": "versand möglich" in full_txt,
            "desc": clean(desc_el.get_text(" ")) if desc_el else "",
            "loc": clean(loc_el.get_text(" ")) if loc_el else "",
            "date": clean(date_el.get_text(" ")) if date_el else "",
            "img": img,
            "url": urljoin(BASE, href),
        })
    return out


# ─── Filter, Dubletten, Marge ───────────────────────────────────────
def any_match(patterns, text):
    return any(re.search(p, text, re.I) for p in patterns)


def berechne_marge(preis, verkaufswert):
    netto = verkaufswert * (1 - GEBUEHR_PROZENT) - VERSAND_PUFFER_EUR - REPARATUR_PUFFER_EUR
    return netto - preis


def passes_filters(item, s):
    text = f"{item['title']} {item['desc']}"
    if any_match(GLOBAL_AUSSCHLUSS, item["title"]):
        return False
    if any_match(ZUBEHOER_TITEL, item["title"]):
        return False
    if s.get("ausschliessen") and any_match(s["ausschliessen"], text):
        return False
    if s.get("titel_muss") and not any_match(s["titel_muss"], text):
        return False
    p = item["price"]
    if p is not None:
        if s.get("min_preis") is not None and p < s["min_preis"]:
            return False
        obergrenze = s.get("max_preis")
        if obergrenze is not None:
            # VB heißt Verhandlungsbasis: der Endpreis liegt oft darunter
            limit = obergrenze * (1 + VB_TOLERANZ) if item["vb"] else obergrenze
            if p > limit:
                return False
    return True


def dup_key(item):
    titel = re.sub(r"[^a-z0-9äöüß]", "", item["title"].lower())
    return f"{titel}|{item['price']}|{item['loc'].lower()}"


def is_duplicate(item, state, now):
    seen = state["fp"].get(dup_key(item))
    return seen is not None and now - seen < DUBLETTEN_TAGE * 86400


def format_message(item, s):
    e = html.escape
    lines = [f"🔥 <b>{e(s['name'])}</b>", e(item["title"])]

    preis = f"💶 <b>{e(item['price_txt'])}</b>"
    if item["vb"]:
        preis += " (VB)"
    if item["price"] is not None and s.get("verkaufswert"):
        m = berechne_marge(item["price"], s["verkaufswert"])
        preis += f"  →  Netto-Marge ≈ <b>{m:+.0f} €</b>"
    lines.append(preis)

    meta = [x for x in (item["loc"], item["date"]) if x]
    if item["versand"]:
        meta.append("📦 Versand möglich")
    if meta:
        lines.append("📍 " + e(" · ".join(meta)))

    if any_match(WARN_WOERTER, f"{item['title']} {item['desc']}"):
        lines.append("⚠️ Hinweis auf Defekt/Bastler im Text")
    lines.append(f"🔗 {item['url']}")
    return "\n".join(lines)


# ─── Hauptlogik ─────────────────────────────────────────────────────
def scan_search(session, s, state):
    """Gibt False zurück, wenn wir blockiert wurden (Runde abbrechen)."""
    url = with_sorting(s["url"])
    resp, status = fetch(session, url)

    if resp is None or status != 200:
        log(f"[{s['name']}] Abruf fehlgeschlagen (HTTP {status})")
        if status in (403, 429):
            state["stats"]["blockiert"] += 1
            alarm(state, "block",
                  f"⛔ <b>Kleinanzeigen blockiert den Abruf</b> (HTTP {status}).\n"
                  "Vermutlich IP-Sperre für GitHub-Server. Sniper pausiert diese Runde.")
            return False
        return True

    items = parse_listings(resp.text)
    low = resp.text.lower()
    if not items:
        if any(k in low for k in ("captcha", "access denied", "pardon our interruption")):
            state["stats"]["blockiert"] += 1
            alarm(state, "block", "⛔ <b>Kleinanzeigen zeigt eine Bot-Prüfung/Captcha.</b>")
            return False
        if "keine ergebnisse" not in low and "keine anzeigen" not in low:
            state["stats"]["fehler"] += 1
            alarm(state, f"parser:{s['name']}",
                  f"🛠 <b>{html.escape(s['name'])}</b>: keine Inserate erkannt. "
                  "Evtl. hat Kleinanzeigen das HTML geändert oder die URL stimmt nicht.")
        else:
            log(f"[{s['name']}] 0 Ergebnisse")
        return True

    now = time.time()
    init_key = f"init:{s['name']}"
    baseline = init_key not in state["meta"]
    new_items = [i for i in items if i["id"] not in state["ids"]]
    log(f"[{s['name']}] {len(items)} Inserate, {len(new_items)} neu"
        + (" (Baseline, keine Nachricht)" if baseline else ""))

    if baseline:
        for i in items:
            state["ids"][i["id"]] = now
            state["fp"][dup_key(i)] = now
        state["meta"][init_key] = now
        tg_send(f"✅ Sniper-Baseline für <b>{html.escape(s['name'])}</b> gesetzt "
                f"({len(items)} bestehende Inserate ignoriert).")
        return True

    sent = 0
    for item in reversed(new_items):  # älteste zuerst
        if not passes_filters(item, s) or is_duplicate(item, state, now):
            state["ids"][item["id"]] = now
            continue
        if sent >= MAX_NACHRICHTEN_PRO_SUCHE:
            break  # Rest bleibt "neu" und kommt nächste Runde
        if tg_send(format_message(item, s), photo=item["img"]):
            state["ids"][item["id"]] = now
            state["fp"][dup_key(item)] = now
            state["stats"]["treffer"] += 1
            sent += 1
            time.sleep(0.5)
    return True


def run_round(session, state):
    state["stats"]["runs"] += 1
    for idx, s in enumerate(SUCHEN):
        if idx:
            time.sleep(random.uniform(2, 5))
        if not scan_search(session, s, state):
            return False
    return True


def main():
    loop_seconds = int(os.environ.get("LOOP_SECONDS", "0"))
    interval = int(os.environ.get("INTERVAL_SECONDS", "60"))
    if not SUCHEN:
        log("Keine aktiven Suchen in suchen.json.")
        return 0

    state = load_state()
    status_check(state)
    session = make_session()
    end = time.monotonic() + loop_seconds
    try:
        while True:
            ok = run_round(session, state)
            save_state(state)
            if not ok or time.monotonic() + interval > end:
                break
            time.sleep(interval + random.uniform(-5, 10))
    finally:
        save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())