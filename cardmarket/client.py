#!/usr/bin/env python3
"""
cardmarket  client.py  v1.8.0
===============================
MKM-API-Client: OAuth1.0a (HMAC-SHA1, Dedicated-App), urllib, kein SDK.

CHANGELOG:
  1.8.0  Wartungssperre: antwortet Cardmarket mit HTTP 503, merkt sich der Client
         das prozessuebergreifend (Datei im Temp-Ordner) und schickt eine Weile KEINE Anfrage mehr:
         {"reason": "Maintenance is active, try again later"} → WARTUNG_PAUSE_S (30 min), jedes andere 503
         (Cloudflare „No server is available to handle this request“) → AUSFALL_PAUSE_S (2 min). Statt dessen
         wirft der Client sofort CardmarketWartung (Unterklasse von RuntimeError). Danach geht genau
         eine Probeanfrage raus; ist die Wartung noch aktiv, beginnt die naechste Pause. Vorher haemmerten
         Versand-Meldung, Preisbot & Co. waehrend der Wartung im Takt gegen die API (12.12.).
  1.7.1  stock_file_raw: HTTP 5xx (z. B. 524 = Cloudflare-Zeitueberschreitung, Schattennacht 27.11.
         abgebrochen) → bis zu 2 Wiederholungen nach 60/180 s. Reiner Lesezugriff, daher sicher.
  1.7.0  GET /stock/file prozessuebergreifend nur EIN Abruf zugleich (Dateisperre im Temp-Ordner):
         Cardmarket antwortet sonst mit HTTP 429, wenn zwei Programme gleichzeitig den Bestand
         holen (Inventar + Preisbot + Nachtlauf). HTTP 429 → bis zu 3 Wiederholungen (10/30/60 s),
         ausser das Tageslimit ist voll. Neu: stock_file_raw(id_game, sealed) = rohe CSV (auch
         Sealed, isSealed=true) und stock_articles(ids, massen_ab=50) = mehrere eigene Artikel in
         der Form von GET /stock/article, ab massen_ab per EINEM /stock/file statt GET je Artikel.
  1.6.0  remove_stock(articles): Exemplare aus dem eigenen Bestand nehmen (DELETE /stock,
         [{idArticle, count}], 100er-Pakete) – z. B. wenn Karten in ein Paket wandern.
  1.5.0  fetch_stock(): ganzer eigener Bestand in einem Request (GET /stock/file). Price Guide
         zusätzlich mit avg1 und den Foil-Werten (foil_trend, foil_avg1/7/30, foil_low).
  1.4.0  API-Tageslimit: jede Antwort liefert X-Request-Limit-Count/-Max; der zuletzt
         gesehene Stand liegt in LIMIT (limit_stand()), auch bei HTTP 429.
  1.3.0  Orders schreiben: send_order(id) bestaetigt den Versand (PUT /order/{id},
         action=send, paid -> sent), set_tracking(id, nr) traegt die
         Sendungsnummer nach (PUT /order/{id}/tracking, nur im Status sent).
  1.2.0  Bestand schreiben: add_stock(articles) per POST /stock und
         change_stock(articles) per PUT /stock (XML-Body, 100er-Pakete, Ergebnis
         je Artikel); get_stock_article(idArticle) liest einen eigenen Artikel.
         get_cheapest_offer: neue optionale Filter is_foil, exclude_seller,
         plain_only, Rueckgabe zusaetzlich id_article; sortiert selbst nach Preis.
         max_results > 100 blaettert seitenweise (MKM erlaubt max. 100 je Abruf). Dazu lesend get_expansions(idGame),
         get_singles(idExpansion) (24-h-Cache) und get_product(id) fuer die
         Zuordnung Name/Edition/Sammlernummer -> idProduct (cardmarket-orders
         cm_stock.py). _send() fuer alle HTTP-Methoden, _get() nutzt es.
  1.1.0  Orders (Verkaufsseite): get_order(id) mit Produktblock je Artikel,
         get_orders(actor, state, start) als eine Seite (max 100, HTTP 206 =
         weitere Seiten) und iter_orders(...) ueber alle Seiten. Fuer den
         Auftragsimport nach JTL (cardmarket-orders). Nur lesend.
  1.0.1  API-Host auf apiv2.cardmarket.com umgestellt — der alte Host
         api.cardmarket.com liefert seit der Cardmarket-API-Migration
         nur noch HTTP 410 (verifiziert 2026-09-16, OAuth1-Creds
         funktionieren am neuen Host unveraendert)
  1.0.0  Initial: /account, /productlist, /priceguide, /products, /articles

Endpoints:
  /account                       Auth-Check
  /productlist                   Bulk: alle Produkte (gzip+base64 CSV)
  /priceguide                    Bulk: Preis-Guide aller aktiven Produkte (CSV)
  /products/{id}                 Einzel-Detail (priceGuide)
  /articles/{id}                 LIVE: aktuelle Angebote (preis-sortiert)
  /order/{id}                    Einzel-Order inkl. Produktblock je Artikel
  /orders/{actor}/{state}/{start} Order-Liste je Status, 100 je Seite (206)
  PUT /order/{id}                Order-Status setzen, hier action=send (SCHREIBT)
  PUT /order/{id}/tracking       Sendungsnummer setzen (SCHREIBT)
  /games/{idGame}/expansions     Editionen eines Spiels (gecacht)
  /expansions/{id}/singles       Einzelkarten einer Edition inkl. number (gecacht)
  /stock/article/{idArticle}     ein eigener Bestandsartikel
  POST /stock                    Artikel in den eigenen Bestand einstellen (SCHREIBT)
  PUT /stock                     eigene Artikel aendern, je idArticle (SCHREIBT)
  DELETE /stock                  Exemplare aus dem eigenen Bestand nehmen (SCHREIBT)

Die beiden Bulk-Dateien werden nur 1x/Tag serverseitig aktualisiert → fuer das
breite Screening gecacht (Default 24 h). Die Kaufentscheidung nutzt /articles
(Echtzeit).
"""
from __future__ import annotations

import base64
import csv
import gzip
import hashlib
import hmac
import io
import json
import contextlib
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

__version__ = "1.8.0"

_BASE = "https://apiv2.cardmarket.com/ws/v2.0/output.json"
_REQUIRED = ("app_token", "app_secret", "access_token", "access_secret")


# MKM-Order-Status (Pfadsegment von /orders/{actor}/{state})
ORDER_STATES = ("bought", "paid", "sent", "received", "lost", "cancelled")
ORDER_ACTORS = ("seller", "buyer")
ORDERS_PAGE = 100
ARTICLES_PAGE = 100                                        # MKM: max. 100 Angebote je /articles-Abruf

# Bestand (POST /stock)
# GET /stock/file: Cardmarket erlaubt je Konto nur einen Abruf zugleich (sonst HTTP 429). Die Sperre gilt fuer alle
# Prozesse auf diesem Rechner (cardmarket-orders, tnt-tcg-tool, CLI-Laeufe), nicht nur fuer Threads eines Programms.
STOCK_FILE_SPERRE = Path(tempfile.gettempdir()) / "techndev_cardmarket_stock_file.lock"
STOCK_FILE_WARTEN_S = 900                                  # so lange auf einen laufenden Abruf warten
STOCK_FILE_429_PAUSEN = (10, 30, 60)                       # Wiederholungen nach HTTP 429 (Sekunden)
STOCK_FILE_5XX_PAUSEN = (60, 180)                          # Wiederholungen nach HTTP 5xx (nur lesend, daher sicher)
# Wartung/Ausfall (HTTP 503): fuer alle Prozesse auf diesem Rechner Anfragen aussetzen.
WARTUNG_DATEI = Path(tempfile.gettempdir()) / "techndev_cardmarket_wartung.json"
WARTUNG_PAUSE_S = 1800                                     # 503 {"reason": "Maintenance is active, try again later"}
AUSFALL_PAUSE_S = 120                                      # anderes 503, z. B. Cloudflare „No server is available“
MASSEN_AB = 50                                             # stock_articles: ab so vielen IDs ein /stock/file

STOCK_CHUNK = 100                                          # MKM: max. 100 Artikel je Request
CONDITIONS = ("MT", "NM", "EX", "GD", "LP", "PL", "PO")
STOCK_FIELDS = ("idArticle", "idProduct", "idLanguage", "comments", "count", "price",
                "condition", "isFoil", "isSigned", "isPlayset")


# ── Config ────────────────────────────────────────────────────────────────────

def load_config(path: str | Path | None = None) -> dict:
    """
    Laedt MKM-Credentials. Reihenfolge:
      1. expliziter path
      2. Env CARDMARKET_CONFIG
      3. ./cardmarket_config.json (CWD — i.d.R. product-catalog)
      4. Aufwaerts-Suche ab dieser Datei (bis 5 Ebenen)
      5. Sibling product-catalog/cardmarket_config.json
    Akzeptiert {"cardmarket": {...}} oder direkte Felder.
    """
    candidates: list[Path] = []
    if path:
        candidates.append(Path(path))
    env = os.environ.get("CARDMARKET_CONFIG", "").strip()
    if env:
        candidates.append(Path(env))
    candidates.append(Path.cwd() / "cardmarket_config.json")
    here = Path(__file__).resolve()
    for up in here.parents[:5]:
        candidates.append(up / "cardmarket_config.json")
        candidates.append(up / "product-catalog" / "cardmarket_config.json")
    for c in candidates:
        try:
            if c.is_file():
                data = json.loads(c.read_text(encoding="utf-8"))
                sec = data.get("cardmarket", data)
                if all(sec.get(k) for k in _REQUIRED):
                    return {k: sec[k] for k in _REQUIRED}
        except Exception:                                  # noqa: BLE001
            continue
    raise RuntimeError(
        "cardmarket_config.json nicht gefunden/unvollstaendig "
        f"(brauche {_REQUIRED}). Gesucht u.a. in CWD + product-catalog/.")


def _enc(s) -> str:
    return urllib.parse.quote(str(s), safe="~")


# ── Client ────────────────────────────────────────────────────────────────────

class CardmarketWartung(RuntimeError):
    """Cardmarket ist in Wartung; die Anfrage wurde nicht (mehr) gesendet."""


def ist_wartung(text: str) -> bool:
    """Cardmarkets eigene Wartungsantwort: {"reason": "Maintenance is active, try again later"}."""
    try:
        grund = str((json.loads(text) or {}).get("reason") or "")
    except (ValueError, AttributeError):
        grund = text
    return "maintenance is active" in grund.lower()


def _wartung_stand() -> dict | None:
    try:
        d = json.loads(WARTUNG_DATEI.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and float(d.get("bis") or 0) > time.time() else None


def wartung_stand() -> dict | None:
    """Laufende Sperre fuer Anzeigen: {bis (epoch), art ("wartung"|"ausfall"), grund}, sonst None."""
    d = _wartung_stand()
    return {"bis": float(d["bis"]), "art": d.get("art") or "wartung", "grund": d.get("grund") or ""} if d else None


def wartung_bis() -> float | None:
    """Epoch-Zeit, bis zu der wegen Wartung/Ausfall nichts gesendet wird, sonst None."""
    d = _wartung_stand()
    return float(d["bis"]) if d else None


def _wartung_merken(wartung: bool, grund: str) -> float:
    bis = time.time() + (WARTUNG_PAUSE_S if wartung else AUSFALL_PAUSE_S)
    try:
        WARTUNG_DATEI.write_text(json.dumps({"bis": bis, "art": "wartung" if wartung else "ausfall",
                                             "grund": grund[:160]}), encoding="utf-8")
    except OSError:
        pass
    return bis


def _wartung_fehler(method: str, path: str, bis: float, wartung: bool) -> CardmarketWartung:
    was = "Cardmarket-Wartung (Maintenance is active)" if wartung else "Cardmarket nicht erreichbar (HTTP 503)"
    return CardmarketWartung(f"MKM {method} {path} -> {was}, naechster Versuch ab "
                             f"{time.strftime('%H:%M', time.localtime(bis))} Uhr")


# ── API-Tageslimit ──────────────────────────────────────────────────────────
# Cardmarket zählt alle Requests der App je Kalendertag (Reset Mitternacht MEZ) und meldet den
# Stand in jeder Antwort. Gilt für das ganze Konto, also auch für Requests anderer Programme.
LIMIT: dict = {"count": None, "max": None, "zeit": None, "erschoepft": False}


def _limit_merken(headers, erschoepft: bool = False) -> None:
    try:
        n, m = headers.get("X-Request-Limit-Count"), headers.get("X-Request-Limit-Max")
    except Exception:                                       # noqa: BLE001
        return
    if n is None and not erschoepft:
        return
    LIMIT.update(count=int(n) if n is not None else LIMIT["count"],
                 max=int(m) if m is not None else LIMIT["max"],
                 zeit=time.time(), erschoepft=erschoepft)


def _tageslimit_voll() -> bool:
    n, m = LIMIT.get("count"), LIMIT.get("max")
    return bool(n is not None and m and n >= m)


@contextlib.contextmanager
def stock_file_sperre(warten_s: float = STOCK_FILE_WARTEN_S, pfad: Path | None = None):
    """Prozessuebergreifende Sperre um GET /stock/file (Windows: msvcrt, sonst fcntl). Wartet bis warten_s,
    dann TimeoutError. Jeder Aufruf oeffnet die Datei neu → schuetzt auch Threads im selben Prozess."""
    pfad = Path(pfad or STOCK_FILE_SPERRE)
    pfad.parent.mkdir(parents=True, exist_ok=True)
    f = open(pfad, "a+b")
    ende = time.monotonic() + warten_s
    gesperrt = False
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                gesperrt = True
                break
            except OSError:
                if time.monotonic() >= ende:
                    raise TimeoutError(f"/stock/file: seit {warten_s:.0f} s laeuft ein anderer Abruf ({pfad})")
                time.sleep(0.5)
        yield
    finally:
        if gesperrt:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        f.close()


def stock_zeile_als_artikel(a: dict) -> dict:
    """Zeile aus fetch_stock() in der Form von GET /stock/article. isPlayset fehlt in /stock/file → Schluessel
    fehlt hier; `_aus_datei` markiert die Herkunft (beim PUT isPlayset weglassen statt „false“ senden)."""
    return {"idArticle": int(a["idArticle"]), "idProduct": int(a.get("idProduct") or 0),
            "language": {"idLanguage": int(a.get("idLanguage") or 1)}, "comments": a.get("comment") or "",
            "count": int(a.get("amount") or 0), "price": a.get("price"), "condition": a.get("condition"),
            "isFoil": bool(a.get("foil")), "isSigned": bool(a.get("signed")), "isAltered": bool(a.get("altered")),
            "_aus_datei": True}


def limit_stand() -> dict:
    """Zuletzt gesehener Stand des Tageslimits: {count, max, zeit (epoch), erschoepft}."""
    return dict(LIMIT)


class CardmarketClient:
    def __init__(self, creds: dict, *, cache_dir: str | Path | None = None,
                 cache_ttl_s: int = 24 * 3600):
        self.creds = creds
        self.cache_dir = Path(cache_dir or (Path.home() / ".cache" / "techndev" / "cardmarket"))
        self.cache_ttl_s = cache_ttl_s

    # ── OAuth1 ──────────────────────────────────────────────────────────────
    def _auth_header(self, method: str, url: str) -> str:
        oauth = {
            "oauth_consumer_key":     self.creds["app_token"],
            "oauth_token":            self.creds["access_token"],
            "oauth_nonce":            os.urandom(8).hex(),
            "oauth_timestamp":        str(int(time.time())),
            "oauth_signature_method": "HMAC-SHA1",
            "oauth_version":          "1.0",
        }
        p = urllib.parse.urlsplit(url)
        base_url = f"{p.scheme}://{p.netloc}{p.path}"
        allp = dict(urllib.parse.parse_qsl(p.query))
        allp.update(oauth)
        pstr = "&".join(f"{_enc(k)}={_enc(allp[k])}" for k in sorted(allp))
        base = f"{method}&{_enc(base_url)}&{_enc(pstr)}"
        key = f"{_enc(self.creds['app_secret'])}&{_enc(self.creds['access_secret'])}"
        oauth["oauth_signature"] = base64.b64encode(
            hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
        parts = [f'realm="{base_url}"'] + [f'{k}="{_enc(v)}"' for k, v in oauth.items()]
        return "OAuth " + ", ".join(parts)

    def _send(self, method: str, path: str, body: str | None = None, timeout: int = 180):
        stand = _wartung_stand()
        if stand:                                          # Wartung/Ausfall: gar nicht erst senden
            raise _wartung_fehler(method, path, float(stand["bis"]), stand.get("art") != "ausfall")
        url = _BASE + path
        headers = {"Authorization": self._auth_header(method, url)}
        data = None
        if body is not None:                               # XML-Body geht NICHT in die Signatur
            data = body.encode("utf-8")
            headers["Content-Type"] = "application/xml; charset=utf-8"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                _limit_merken(r.headers)
                raw = r.read()                             # 204 (nichts da) = leerer Body
                return r.status, (json.loads(raw.decode()) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            # 206 (Partial Content, paginierte Artikel) ist OK
            _limit_merken(e.headers, erschoepft=e.code == 429)
            text = e.read().decode("utf-8", "replace")
            if e.code == 206:
                try:
                    return 206, json.loads(text)
                except Exception:                          # noqa: BLE001
                    pass
            if e.code == 503:                              # Wartung oder „No server is available“
                w = ist_wartung(text)
                raise _wartung_fehler(method, path, _wartung_merken(w, text), w) from e
            raise RuntimeError(f"MKM {method} {path} -> HTTP {e.code}: {text[:160]}") from e

    def _get(self, path: str, timeout: int = 180):
        return self._send("GET", path, timeout=timeout)

    # ── Auth-Check ──────────────────────────────────────────────────────────
    def account(self) -> dict:
        return (self._get("/account")[1] or {}).get("account", {})

    # ── Bulk-Dateien (gecacht) ──────────────────────────────────────────────
    def _cached_csv(self, path: str, file_key: str, force: bool,
                    cache_key: str | None = None) -> str:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cache = self.cache_dir / f"{cache_key or file_key}.csv"
        if not force and cache.is_file() and (time.time() - cache.stat().st_mtime) < self.cache_ttl_s:
            return cache.read_text(encoding="utf-8")
        payload = self._get(path)[1] or {}
        raw = payload.get(file_key)
        if not raw:
            raise RuntimeError(f"MKM {path}: kein '{file_key}' in der Antwort")
        text = gzip.decompress(base64.b64decode(raw)).decode("utf-8", "replace")
        cache.write_text(text, encoding="utf-8")
        return text

    def fetch_product_list(self, force: bool = False) -> list[dict]:
        """Alle Produkte (alle Spiele): [{idProduct, Name, Category ID, Category,
        Expansion ID, Metacard ID, Date Added}]."""
        return list(csv.DictReader(io.StringIO(self._cached_csv(
            "/productlist", "productsfile", force))))

    def fetch_price_guide(self, id_game: int | None = None, force: bool = False) -> dict[str, dict]:
        """Preis-Guide je idProduct: {low, low_ex, trend, sell, de_pro_low, uvp,
        avg7, avg30}. Der Bulk ist SPIELSPEZIFISCH — ohne id_game = Magic (Default).
        Fuer andere Spiele id_game setzen (Pokémon=6, One Piece=18, Lorcana=19)."""
        path = "/priceguide" + (f"?idGame={id_game}" if id_game else "")
        ck = "priceguidefile" if not id_game else f"priceguide_{id_game}"
        out: dict[str, dict] = {}
        for r in csv.DictReader(io.StringIO(self._cached_csv(
                path, "priceguidefile", force, cache_key=ck))):
            pid = r.get("idProduct")
            if not pid:
                continue
            out[pid] = {
                "low":        _f(r.get("Low Price")),
                "low_ex":     _f(r.get("Low Price Ex+")),
                "trend":      _f(r.get("Trend Price")),
                "sell":       _f(r.get("Avg. Sell Price")),
                "de_pro_low": _f(r.get("German Pro Low")),
                "uvp":        _f(r.get("Suggested Price")),
                "avg7":       _f(r.get("AVG7")),
                "avg30":      _f(r.get("AVG30")),
                "avg1":       _f(r.get("AVG1")),
                "foil_low":   _f(r.get("Foil Low")),
                "foil_trend": _f(r.get("Foil Trend")),
                "foil_avg1":  _f(r.get("Foil AVG1")),
                "foil_avg7":  _f(r.get("Foil AVG7")),
                "foil_avg30": _f(r.get("Foil AVG30")),
            }
        return out

    # ── eigener Bestand (lesen) ─────────────────────────────────────────────
    def stock_file_raw(self, id_game: int = 1, sealed: bool = False,
                       warten_s: float = STOCK_FILE_WARTEN_S) -> bytes:
        """Ganzer eigener Bestand eines Spiels als rohe, entpackte CSV (';', alle Spalten) in EINEM Request.
        sealed=True → nur Sealed (isSealed=true; ohne liefert Cardmarket nur Singles). Prozessuebergreifend nur
        ein Abruf zugleich (stock_file_sperre); HTTP 429 → Wiederholung nach STOCK_FILE_429_PAUSEN, ausser das
        Tageslimit ist voll. Leerer Bestand → b''."""
        path = f"/stock/file?idGame={int(id_game)}" + ("&isSealed=true" if sealed else "")
        with stock_file_sperre(warten_s):
            p429, p5xx = list(STOCK_FILE_429_PAUSEN), list(STOCK_FILE_5XX_PAUSEN)
            while True:
                try:
                    payload = self._get(path)[1] or {}
                    break
                except CardmarketWartung:
                    raise
                except RuntimeError as e:
                    m = re.search(r"HTTP (\d{3})", str(e))
                    code = int(m.group(1)) if m else 0
                    if code == 429 and p429 and not _tageslimit_voll():
                        time.sleep(p429.pop(0))
                    elif 500 <= code < 600 and p5xx:          # z. B. 524 = Cloudflare-Zeitueberschreitung (27.11.)
                        time.sleep(p5xx.pop(0))
                    else:
                        raise
        raw = payload.get("stock")
        return gzip.decompress(base64.b64decode(raw)) if raw else b""

    def fetch_stock(self, id_game: int = 1) -> list[dict]:
        """Ganzer eigener Bestand eines Spiels in EINEM Request (GET /stock/file, gzip-CSV, ';').
        Je Artikel: idArticle, idProduct, name, expansion, price, idLanguage, condition, foil, signed,
        altered, comment (= Lagerplatz), amount. Nicht gecacht – immer der aktuelle Stand.
        Sperre + 429-Wiederholung wie stock_file_raw()."""
        roh = self.stock_file_raw(id_game)
        if not roh:
            return []
        text = roh.decode("utf-8", "replace")
        out = []
        for r in csv.DictReader(io.StringIO(text), delimiter=";"):
            try:
                out.append({
                    "idArticle": int(r["idArticle"]), "idProduct": int(r["idProduct"]),
                    "name": r.get("English Name") or "", "expansion": r.get("Exp.") or "",
                    "price": _f(r.get("Price")), "idLanguage": int(r.get("Language") or 1),
                    "condition": r.get("Condition") or "", "foil": bool(r.get("Foil?")),
                    "signed": bool(r.get("Signed?")), "altered": bool(r.get("Altered?")),
                    "comment": r.get("Comments") or "", "amount": int(r.get("Amount") or 0),
                })
            except (KeyError, ValueError):
                continue
        return out

    def _cached_json(self, path: str, cache_key: str, force: bool) -> dict:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cache = self.cache_dir / f"{cache_key}.json"
        if not force and cache.is_file() and (time.time() - cache.stat().st_mtime) < self.cache_ttl_s:
            return json.loads(cache.read_text(encoding="utf-8"))
        data = self._get(path)[1] or {}
        cache.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return data

    def get_expansions(self, id_game: int = 1, force: bool = False) -> list[dict]:
        """Editionen eines Spiels: [{idExpansion, enName, abbreviation, ...}]."""
        return self._cached_json(f"/games/{int(id_game)}/expansions",
                                 f"expansions_{int(id_game)}", force).get("expansion") or []

    def get_singles(self, id_expansion: int, force: bool = False) -> list[dict]:
        """Einzelkarten einer Edition: [{idProduct, enName, localization, number,
        rarity, expansionName, website, ...}]. Varianten heissen „Name (V.2)“."""
        return self._cached_json(f"/expansions/{int(id_expansion)}/singles",
                                 f"singles_{int(id_expansion)}", force).get("single") or []

    # ── Einzel-Detail / LIVE ────────────────────────────────────────────────
    def get_product(self, id_product) -> dict:
        """Produkt inkl. enName, number, expansion, website, priceGuide."""
        return (self._get(f"/products/{int(id_product)}")[1] or {}).get("product", {}) or {}

    def get_price_guide(self, id_product) -> dict:
        pr = (self._get(f"/products/{id_product}")[1] or {}).get("product", {})
        return pr.get("priceGuide", {}) or {}

    def get_cheapest_offer(self, id_product, *, commercial_only: bool = False,
                           country: str | None = None, min_count: int = 1,
                           condition: str = "MT", id_language: int | None = None,
                           max_results: int = 20, is_foil: bool | None = None,
                           exclude_seller: str | None = None,
                           plain_only: bool = False) -> dict | None:
        """
        LIVE guenstigstes passendes Angebot via /articles (preis-sortiert).
        Filter: optional gewerblich + Land + Mindestmenge + Sprache (id_language —
        Cardmarket fuehrt ein Produkt je Set, die Sprache wird per Filter
        unterschieden; muss zur Sprache des Quell-EAN passen). Fuer Singles:
        is_foil (True/False, None = egal), exclude_seller (eigener Username, damit
        man sich nicht selbst unterbietet), plain_only (ohne signiert/altered/
        Playset). max_results > 100 blaettert in 100er-Seiten (MKM-Maximum je
        Abruf), bis ein passendes Angebot gefunden ist — noetig fuer country, das
        die API nicht serverseitig filtert. Rueckgabe: {price, shipping, count,
        is_commercial, country, vat, seller, condition, id_article} oder None.
        """
        page = min(max_results, ARTICLES_PAGE)
        for start in range(0, max_results, page):
            path = (f"/articles/{id_product}?minCondition={condition}"
                    f"&start={start}&maxResults={page}"
                    + (f"&idLanguage={id_language}" if id_language else "")
                    + (f"&isFoil={'true' if is_foil else 'false'}" if is_foil is not None else ""))
            arts = (self._get(path, timeout=60)[1] or {}).get("article", []) or []
            hit = self._first_offer(arts, commercial_only, country, min_count, is_foil,
                                    exclude_seller, plain_only)
            if hit or len(arts) < page:
                return hit
        return None

    @staticmethod
    def _first_offer(arts, commercial_only, country, min_count, is_foil, exclude_seller, plain_only):
        for a in sorted(arts, key=lambda x: _f(x.get("price")) or float("inf")):
            s = a.get("seller", {}) or {}
            addr = s.get("address", {}) or {}
            if commercial_only and not s.get("isCommercial"):
                continue
            if country and addr.get("country") != country:
                continue
            if (a.get("count") or 0) < min_count:
                continue
            if is_foil is not None and bool(a.get("isFoil")) != is_foil:
                continue
            if exclude_seller and (s.get("username") or "").casefold() == exclude_seller.casefold():
                continue
            if plain_only and (a.get("isSigned") or a.get("isAltered") or a.get("isPlayset")):
                continue
            return {
                "id_article":    a.get("idArticle"),
                "price":         _f(a.get("price")),
                "shipping":      _f(a.get("shippingCost")) or 0.0,
                "count":         a.get("count"),
                "is_commercial": bool(s.get("isCommercial")),
                "country":       addr.get("country"),
                "vat":           s.get("vat") or None,
                "seller":        s.get("username"),
                "condition":     a.get("condition"),
            }
        return None

    # ── Orders (nur lesend) ─────────────────────────────────────────────────
    def get_order(self, id_order) -> dict:
        """Eine Order inkl. Produktblock je Artikel (enName, expansion, rarity,
        idGame, nr). Die Listen-Endpoints liefern diesen Block NICHT."""
        return (self._get(f"/order/{int(id_order)}")[1] or {}).get("order", {}) or {}

    def get_orders(self, actor: str = "seller", state: str = "paid",
                   start: int = 1) -> tuple[list[dict], bool]:
        """
        Eine Seite Orders: (orders, more). `start` ist 1-basiert. MKM antwortet
        mit 206, wenn weitere Seiten folgen, 204/leer wenn nichts da ist.
        Artikel kommen OHNE Produktblock — fuer Namen get_order() nutzen.
        """
        if actor not in ORDER_ACTORS:
            raise ValueError(f"actor muss {ORDER_ACTORS} sein, nicht {actor!r}")
        if state not in ORDER_STATES:
            raise ValueError(f"state muss {ORDER_STATES} sein, nicht {state!r}")
        status, data = self._get(f"/orders/{actor}/{state}/{int(start)}", timeout=60)
        orders = (data or {}).get("order") or []
        if isinstance(orders, dict):                       # MKM: Einzelobjekt statt Liste
            orders = [orders]
        return orders, status == 206 and len(orders) >= ORDERS_PAGE

    def iter_orders(self, actor: str = "seller", state: str = "paid",
                    max_pages: int = 50):
        """Alle Orders eines Status, seitenweise (Schutz: max_pages)."""
        start = 1
        for _ in range(max_pages):
            orders, more = self.get_orders(actor, state, start)
            yield from orders
            if not more:
                return
            start += ORDERS_PAGE


    # ── Orders schreiben ────────────────────────────────────────────────────
    def send_order(self, id_order) -> dict:
        """Bestaetigt den Versand (PUT /order/{id}, action=send, SCHREIBT LIVE):
        paid -> sent, der Kaeufer wird benachrichtigt. Rueckgabe: die Order danach."""
        body = '<?xml version="1.0" encoding="UTF-8" ?><request><action>send</action></request>'
        return (self._send("PUT", f"/order/{int(id_order)}", body, timeout=60)[1] or {}).get("order", {}) or {}

    def set_tracking(self, id_order, tracking_number: str) -> dict:
        """Setzt die Sendungsnummer (PUT /order/{id}/tracking, SCHREIBT LIVE).
        MKM nimmt sie nur fuer Orders im Status sent an. Rueckgabe: die Order danach."""
        nr = str(tracking_number).strip()
        if not nr:
            raise ValueError("tracking_number ist leer")
        body = ('<?xml version="1.0" encoding="UTF-8" ?><request>'
                f"<trackingNumber>{escape(nr)}</trackingNumber></request>")
        return (self._send("PUT", f"/order/{int(id_order)}/tracking", body, timeout=60)[1] or {}).get("order", {}) or {}

    # ── Bestand schreiben ───────────────────────────────────────────────────
    def add_stock(self, articles: list[dict]) -> list[dict]:
        """
        Stellt Artikel in den eigenen Bestand ein (POST /stock, SCHREIBT LIVE).
        articles: [{idProduct, count, price, condition, idLanguage, isFoil,
        isSigned, isPlayset, comments}], gesendet in 100er-Paketen.
        Rueckgabe in Eingangsreihenfolge, je Artikel MKMs Eintrag aus `inserted`:
        {success: True, idArticle: {...}} oder {success: False, tried, error}.
        """
        out: list[dict] = []
        for i in range(0, len(articles), STOCK_CHUNK):
            chunk = articles[i:i + STOCK_CHUNK]
            _, data = self._send("POST", "/stock", _stock_xml(chunk), timeout=120)
            ins = (data or {}).get("inserted") or []
            if isinstance(ins, dict):                      # MKM: Einzelobjekt statt Liste
                ins = [ins]
            out.extend(ins)
            out.extend({"success": False, "error": "keine Rueckmeldung von MKM"}
                       for _ in range(len(chunk) - len(ins)))
        return out

    def get_stock_article(self, id_article) -> dict:
        """Eigener Bestandsartikel: {idArticle, idProduct, language{idLanguage},
        comments, price, count, condition, isFoil, isSigned, ...}; {} wenn weg."""
        return (self._get(f"/stock/article/{int(id_article)}", timeout=60)[1] or {}).get("article", {}) or {}

    def stock_articles(self, ids, id_game: int = 1, massen_ab: int = MASSEN_AB) -> dict[int, dict]:
        """Mehrere eigene Artikel live lesen → {idArticle: Artikel wie GET /stock/article}; verkaufte/weg fehlen.
        Ab massen_ab IDs EIN /stock/file (Artikel dann ohne isPlayset, mit `_aus_datei`), darunter GET je Artikel."""
        ids = sorted({int(i) for i in ids if i})
        if not ids:
            return {}
        if len(ids) >= massen_ab:
            gesucht = set(ids)
            return {int(a["idArticle"]): stock_zeile_als_artikel(a) for a in self.fetch_stock(id_game)
                    if int(a["idArticle"]) in gesucht}
        out = {}
        for i in ids:
            art = self.get_stock_article(i)
            if art:
                out[i] = art
        return out

    def change_stock(self, articles: list[dict]) -> list[dict]:
        """
        Aendert eigene Artikel (PUT /stock, SCHREIBT LIVE). Je Artikel idArticle
        plus die Felder wie bei add_stock — sicherheitshalber alle aktuellen Werte
        mitschicken, nicht nur das geaenderte Feld.
        Rueckgabe in Eingangsreihenfolge: {success: True, article} oder
        {success: False, error}.
        """
        out: list[dict] = []
        for i in range(0, len(articles), STOCK_CHUNK):
            chunk = articles[i:i + STOCK_CHUNK]
            _, data = self._send("PUT", "/stock", _stock_xml(chunk), timeout=120)
            data = data or {}
            ok = data.get("updatedArticles") or []
            bad = data.get("notUpdatedArticles") or []
            ok = [ok] if isinstance(ok, dict) else ok
            bad = [bad] if isinstance(bad, dict) else bad
            by_id = {int(x["idArticle"]): {"success": True, "article": x} for x in ok if x.get("idArticle")}
            for x in bad:
                tid = (x.get("tried") or {}).get("idArticle")
                if tid:
                    by_id[int(tid)] = {"success": False, "error": x.get("error") or "abgelehnt"}
            out.extend(by_id.get(int(a["idArticle"]), {"success": False, "error": "keine Rueckmeldung von MKM"})
                       for a in chunk)
        return out

    def remove_stock(self, articles: list[dict]) -> list[dict]:
        """
        Nimmt Exemplare aus dem eigenen Bestand (DELETE /stock, SCHREIBT LIVE).
        articles: [{idArticle, count}] – count = so viele Exemplare dieses Artikels
        entfernen (nicht: neue Menge). Gesendet in 100er-Paketen.
        Rueckgabe in Eingangsreihenfolge: {success: True|False, idArticle, count, error?}.
        """
        out: list[dict] = []
        for i in range(0, len(articles), STOCK_CHUNK):
            chunk = articles[i:i + STOCK_CHUNK]
            body = ['<?xml version="1.0" encoding="UTF-8" ?>', "<request>"]
            for a in chunk:
                body.append(f"<article><idArticle>{int(a['idArticle'])}</idArticle>"
                            f"<count>{int(a.get('count') or 1)}</count></article>")
            body.append("</request>")
            _, data = self._send("DELETE", "/stock", "".join(body), timeout=120)
            res = (data or {}).get("deleted") or []
            res = [res] if isinstance(res, dict) else res
            by_id = {}
            for x in res:
                aid = x.get("idArticle")
                aid = aid.get("idArticle") if isinstance(aid, dict) else aid
                if aid:
                    by_id[int(aid)] = {"success": bool(x.get("success", True)), "idArticle": int(aid),
                                       "count": x.get("count"), "error": x.get("message") or x.get("error")}
            out.extend(by_id.get(int(a["idArticle"]), {"success": False, "idArticle": int(a["idArticle"]),
                                                       "error": "keine Rueckmeldung von MKM"})
                       for a in chunk)
        return out


def _stock_xml(articles: list[dict]) -> str:
    parts = ['<?xml version="1.0" encoding="UTF-8" ?>', "<request>"]
    for a in articles:
        if a.get("condition") not in CONDITIONS:
            raise ValueError(f"condition muss {CONDITIONS} sein, nicht {a.get('condition')!r}")
        parts.append("<article>")
        for k in STOCK_FIELDS:
            v = a.get(k)
            if v is None:
                continue
            if isinstance(v, bool):
                v = "true" if v else "false"
            elif k == "price":
                v = f"{float(v):.2f}"
            parts.append(f"<{k}>{escape(str(v))}</{k}>")
        parts.append("</article>")
    parts.append("</request>")
    return "".join(parts)


def _f(v):
    try:
        f = float(v)
        return f if f != 0 else None
    except (TypeError, ValueError):
        return None
