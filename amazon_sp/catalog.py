#!/usr/bin/env python3
"""
amazon_sp  catalog.py  v1.7.0
================================
EAN / ASIN -> Produktdaten via Amazon CatalogItems API v2022-04-01.

Merges beider bisheriger Implementierungen:
  EAN2JTL:     AmazonClient.fetch_by_ean/fetch_by_asin
               (Bilder, Abmessungen, Bullet-Points, MPN, Klassifikation)
  amz-einkauf: ean_lookup.lookup_ean
               (GTIN-14/UPC-Fallback, Bewertung/Review-Count, BSR-Ranks)

Suchreihenfolge bei EAN-Suche: EAN-13 -> GTIN-14 (EAN + fuehrende '0') -> UPC.
Amazon indiziert Bundles/Multipacks je nach Produkt nur unter einem dieser Typen.

CHANGELOG
---------
v1.7.0  (2026-12-07)
  - CatalogResult.product_type (includedData 'productTypes') + sicherheit (dict):
    Gefahrgut (supplier_declared_dg_hz_regulation, hazmat-UN-Nummer), Batterien
    (batteries_required/included, lithium_battery mit Wh), Fluessigkeit. Grundlage
    fuer die Hinweise Gefahrgut/Akku/schmelzbar in product-catalog detail().

v1.6.0  (2026-12-04)
  - search_by_eans(not_found=set): fuellt die EANs, die nach EAN/GTIN/UPC
    sicher NICHT im Katalog sind (alle Abfragen ohne Fehler). Aufrufer koennen
    den Einzel-Fallback fuer diese EANs sparen (Massenlaeufe: ~60 % der
    Beauty-EANs fehlen bei Amazon DE).

v1.5.0  (2026-11-28)
  - search_by_asin(): EAN aus den identifiers uebernehmen statt immer ''. Artikel, die
    nur per ASIN geholt wurden, standen ohne EAN in der DB -> kein Lieferantenabgleich.
  - _ean_from_identifiers(): GTIN-14 mit fuehrender 0 -> 13-stellige EAN (wie
    _match_ean_in_chunk), EAN vor GTIN vor UPC.

v1.4.0  (2026-06-01)
  - search_catalog(keywords=, brand=): generische Stichwort-/Marken-Suche.
    keywords ODER brand Pflicht; brandNames nur als Filter wenn brand gesetzt.
    search_by_brand() ist jetzt ein duenner Wrapper darum (rueckwaertskompatibel).

v1.3.0  (2026-06-01)
  - search_by_brand(): Marken-Suche via searchCatalogItems(brandNames=[..]),
    paginiert ueber pageToken bis max_pages. Liefert list[CatalogResult]
    (Stammdaten, keine Preise). EAN aus identifiers via _ean_from_identifiers().

v1.2.0  (2026-05-30)
  - credentials-Parameter optional (Default None): Auto-Load via _credentials.py.
    Reihenfolge: explizit -> configure() -> AMZ_EINKAUF_CONFIG -> Auto-Discovery.
    Rueckwaertskompatibel: bestehende Aufrufe mit credentials-Argument unveraendert.

v1.1.0  (2026-05-29)
  - Variations: includedData 'relationships' + CatalogResult.parent_asins/
    child_asins + has_variations-Property (_parse_relationships).

v1.0.0  (2026-05-25)
  - Initiales Release
  - CatalogResult: vereinheitlichtes Datenmodell mit allen Feldern beider Tools
  - search_by_ean(): EAN-Suche mit GTIN-14/UPC-Fallback, @_retry
  - search_by_asin(): ASIN-Direktsuche, @_retry
  - _parse_item(): gemeinsamer Parser fuer EAN- und ASIN-Suche
  - BSR-Semantik: bsr/bsr_category = primaer (displayGroup first, class fallback)
                  bsr_display/bsr_display_category = immer displayGroupRank
                  bsr_class_ranks = alle classificationRanks (EAN2JTL-Kompatibilitaet)
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

from sp_api.api import CatalogItemsV20220401

from ._rate import _retry, catalog_limiter
from ._credentials import get_credentials
from ._helpers import (
    get_marketplace, get_marketplace_id,
    collect_amazon_images, _to_cm, _to_kg,
)

__version__ = "1.7.0"

# Attribute-Labels fuer Features (SP-API-Key -> Deutsch)
_ATTR_LABELS: dict[str, str] = {
    'color':           'Farbe',
    'size':            'Groesse',
    'material':        'Material',
    'wattage':         'Leistung',
    'voltage':         'Spannung',
    'number_of_items': 'Anzahl Einheiten',
}

# includedData fuer vollstaendige Produktdaten (Superset beider Tools)
_INCLUDED_ALL = [
    'summaries', 'images', 'attributes',
    'classifications', 'identifiers', 'dimensions', 'salesRanks',
    'relationships', 'productTypes',
]


# ══════════════════════════════════════════════════════════════════════════════
# Datenmodell
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class CatalogResult:
    """
    Vereinheitlichtes Ergebnis-Modell fuer Amazon SP-API Catalog-Abfragen.

    Felder haben sinnvolle Defaults (leerer String / 0 / leere Liste) —
    kein None-Check noetig ausser fuer optionale numerische Felder.
    Nur 'error' signalisiert ob ein Fehler aufgetreten ist (None = kein Fehler).

    BSR-Semantik:
      bsr / bsr_category       = primaerer BSR fuer Scoring:
                                  displayGroupRank zuerst, classificationRank als Fallback.
      bsr_display / ..category = immer der displayGroupRank (Hauptkategorie wie auf PDP).
      bsr_display_ranks        = alle displayGroupRanks [{rank, title}, ...]
      bsr_class_ranks          = alle classificationRanks [{rank, title}, ...]
                                  -> EAN2JTL nutzt diese fuer den spezifischen Kategorie-BSR.

    title / name: identisch — title fuer amz-einkauf, name-Property fuer EAN2JTL.
    """
    # ── Identifikatoren ──────────────────────────────────────────────────────
    ean:  str = ''
    asin: str = ''

    # ── Basisdaten ───────────────────────────────────────────────────────────
    title:  str = ''
    brand:  str = ''
    mpn:    str = ''

    # ── Content ──────────────────────────────────────────────────────────────
    category:      str = ''
    short_desc:    str = ''
    long_desc:     str = ''
    bullet_points: list[str]  = field(default_factory=list)
    features:      list[dict] = field(default_factory=list)  # [{name, value}]

    # ── Medien ───────────────────────────────────────────────────────────────
    main_image: str       = ''
    all_images: list[str] = field(default_factory=list)

    # ── Abmessungen & Gewicht ─────────────────────────────────────────────────
    weight_kg: float = 0.0
    ship_kg:   float = 0.0   # Versandgewicht (aus Paketabmessungen)
    width_cm:  float = 0.0
    height_cm: float = 0.0
    length_cm: float = 0.0

    # ── BSR ──────────────────────────────────────────────────────────────────
    bsr:                  Optional[int] = None
    bsr_category:         str = ''
    bsr_display:          Optional[int] = None
    bsr_display_category: str = ''
    bsr_display_ranks:    list[dict] = field(default_factory=list)
    bsr_class_ranks:      list[dict] = field(default_factory=list)

    # ── Bewertung ────────────────────────────────────────────────────────────
    rating:       Optional[float] = None
    review_count: int = 0

    # ── Variations (Parent/Child-ASINs) ───────────────────────────────────────
    parent_asins: list[str] = field(default_factory=list)
    child_asins:  list[str] = field(default_factory=list)

    # ── Produkttyp + Sicherheit (v1.7.0) ─────────────────────────────────────
    product_type: str = ''
    sicherheit:   dict = field(default_factory=dict)

    # ── Fehler ───────────────────────────────────────────────────────────────
    error: Optional[str] = None

    @property
    def has_variations(self) -> bool:
        """True wenn die ASIN Teil einer Variationsfamilie ist (Parent oder Childs)."""
        return bool(self.parent_asins or self.child_asins)

    @property
    def name(self) -> str:
        """Alias fuer EAN2JTL-Kompatibilitaet (EAN2JTL nutzt 'name', amz-einkauf 'title')."""
        return self.title

    def ok(self) -> bool:
        """True wenn kein Fehler und ASIN vorhanden."""
        return self.error is None and bool(self.asin)


# ══════════════════════════════════════════════════════════════════════════════
# Oeffentliche API
# ══════════════════════════════════════════════════════════════════════════════

@_retry
def search_by_ean(
    ean: str,
    credentials: Optional[dict] = None,
    marketplace: str = 'DE',
) -> CatalogResult:
    """
    EAN -> CatalogResult via Amazon CatalogItems API v2022-04-01.

    Suchreihenfolge: EAN-13 -> GTIN-14 (EAN + fuehrende '0') -> UPC.
    HTTP 429 wird propagiert fuer @_retry. Andere Fehler -> error-Feld.

    credentials: SP-API-Creds dict oder None (dann Auto-Load via _credentials.py).
    """
    credentials = get_credentials(credentials)
    mktpl    = get_marketplace(marketplace)
    mktpl_id = mktpl.marketplace_id

    try:
        catalog = CatalogItemsV20220401(credentials=credentials, marketplace=mktpl)
    except Exception as e:
        return CatalogResult(ean=ean, error=f'SP-API-Client-Fehler: {e}')

    gtin14   = ('0' + ean) if len(ean) == 13 else ean
    searches = [('EAN', ean), ('GTIN', gtin14), ('UPC', ean)]

    items      = []
    last_error = None
    for id_type, id_val in searches:
        try:
            catalog_limiter.wait()
            resp  = catalog.search_catalog_items(
                identifiers=[id_val],
                identifiersType=id_type,
                includedData=_INCLUDED_ALL,
                marketplaceIds=[mktpl_id],
            )
            items = (resp.payload or {}).get('items', [])
            if items:
                break
        except Exception as e:
            if '429' in str(e) or 'throttl' in str(e).lower():
                raise                       # @_retry uebernimmt
            last_error = e
            continue                        # anderer Fehler -> naechsten Typ

    if not items:
        msg = f'EAN-Lookup fehlgeschlagen: {last_error}' if last_error else 'Kein Produkt gefunden'
        return CatalogResult(ean=ean, error=msg)

    return _parse_item(items[0], ean=ean, mktpl_id=mktpl_id)


def _match_ean_in_chunk(item: dict, mktpl_id: str, chunk_set: set) -> Optional[str]:
    """Findet heraus, welche angefragte EAN aus dem Batch dieses Item bedient.
    Prueft alle EAN/GTIN/UPC-Identifier des Items gegen die Chunk-Menge; behandelt
    auch die GTIN-14-Form (fuehrende '0') -> Rueckgabe der 13-stelligen EAN."""
    for ident_set in item.get('identifiers') or []:
        mid = ident_set.get('marketplaceId')
        if mid and mid != mktpl_id:
            continue
        for ident in ident_set.get('identifiers', []) or []:
            if ident.get('identifierType') in ('EAN', 'GTIN', 'UPC'):
                v = str(ident.get('identifier', '')).strip()
                if v in chunk_set:
                    return v
                if v.startswith('0') and v[1:] in chunk_set:
                    return v[1:]
    return None


def search_by_eans(
    eans: list,
    credentials: Optional[dict] = None,
    marketplace: str = 'DE',
    batch_size: int = 20,
    not_found: Optional[set] = None,
) -> dict:
    """
    Batch-Variante von search_by_ean: bis zu 20 EANs (SP-API-Limit) pro
    searchCatalogItems-Call. Gibt {ean: CatalogResult} fuer GEFUNDENE EANs zurueck
    (nicht gefundene fehlen im Dict). identifiersType=EAN (kein GTIN/UPC-Fallback wie
    im Einzelpfad) — fuer Massen-Refresh ausreichend. Pro Chunk ein kurzer Retry bei 429.

    ~20x weniger Catalog-Calls als search_by_ean je Produkt einzeln.

    not_found (optional): wird um die EANs ergaenzt, die in ALLEN drei Abfragen
    (EAN/GTIN/UPC) ohne Fehler nicht gefunden wurden. Scheitert eine Abfrage
    (Fehler/429), landet ihr Chunk NICHT darin — dort bleibt der Einzel-Fallback.
    """
    credentials = get_credentials(credentials)
    mktpl    = get_marketplace(marketplace)
    mktpl_id = mktpl.marketplace_id
    catalog  = CatalogItemsV20220401(credentials=credentials, marketplace=mktpl)

    bs    = max(1, min(int(batch_size), 20))
    clean = [str(e).strip() for e in eans if str(e).strip()]
    out: dict = {}

    def _query(id_string: str, id_type: str) -> list:
        for attempt in range(3):
            try:
                catalog_limiter.wait()
                resp = catalog.search_catalog_items(
                    # WICHTIG: identifiers als KOMMA-STRING, nicht als Liste — die
                    # SP-API/Library honoriert sonst nur den ersten Identifier
                    # (numberOfResults=1). Mit Komma-String kommen alle Treffer.
                    identifiers=id_string,
                    identifiersType=id_type,
                    includedData=_INCLUDED_ALL,
                    marketplaceIds=[mktpl_id],
                )
                return (resp.payload or {}).get('items', [])
            except Exception as exc:                       # noqa: BLE001
                if ('429' in str(exc) or 'throttl' in str(exc).lower()) and attempt < 2:
                    time.sleep(2 ** attempt * 2)
                    continue
                return None                                # Fehler != "nicht gefunden"
        return None

    for start in range(0, len(clean), bs):
        remaining = set(clean[start:start + bs])
        query_failed = False
        # EAN -> GTIN-14 (fuehrende '0') -> UPC, jeweils nur fuer noch offene EANs
        # (gleiche Fallback-Kette wie der Einzelpfad, aber gebuendelt).
        for id_type in ('EAN', 'GTIN', 'UPC'):
            if not remaining:
                break
            chunk_set = set(remaining)
            if id_type == 'GTIN':
                qvals = [('0' + e if len(e) == 13 else e) for e in remaining]
            else:
                qvals = list(remaining)
            items = _query(','.join(qvals), id_type)
            if items is None:
                query_failed = True
                items = []
            for item in items:
                matched = _match_ean_in_chunk(item, mktpl_id, chunk_set)
                if matched and matched in remaining:
                    out[matched] = _parse_item(item, ean=matched, mktpl_id=mktpl_id)
                    remaining.discard(matched)
        if not_found is not None and not query_failed:
            not_found.update(remaining)
    return out


@_retry
def search_by_asin(
    asin: str,
    credentials: Optional[dict] = None,
    marketplace: str = 'DE',
) -> CatalogResult:
    """
    ASIN -> CatalogResult via getCatalogItem (Direktsuche ohne EAN-Fallback).
    HTTP 429 wird propagiert fuer @_retry. Andere Fehler -> error-Feld.

    credentials: SP-API-Creds dict oder None (dann Auto-Load via _credentials.py).
    """
    credentials = get_credentials(credentials)
    if not asin:
        return CatalogResult(asin=asin, error='Leere ASIN')

    mktpl    = get_marketplace(marketplace)
    mktpl_id = mktpl.marketplace_id

    result = None
    for attempt in range(3):
        try:
            catalog_limiter.wait()
            cat    = CatalogItemsV20220401(credentials=credentials, marketplace=mktpl)
            result = cat.get_catalog_item(
                asin=asin,
                marketplaceIds=[mktpl_id],
                includedData=_INCLUDED_ALL,
            )
            break
        except Exception as exc:
            if '429' in str(exc) or 'throttl' in str(exc).lower():
                if attempt < 2:
                    time.sleep(2 ** attempt * 2)
                    continue
            break

    if result is None:
        return CatalogResult(asin=asin, error='Keine API-Antwort')

    item = result.payload or {}
    if not item:
        return CatalogResult(asin=asin, error='Leere API-Antwort')

    return _parse_item(item, ean=_ean_from_identifiers(item, mktpl_id), mktpl_id=mktpl_id)


@_retry
def search_catalog(
    keywords: Optional[str] = None,
    brand: Optional[str] = None,
    credentials: Optional[dict] = None,
    marketplace: str = 'DE',
    max_pages: int = 5,
    page_size: int = 20,
) -> list[CatalogResult]:
    """
    Stichwort- und/oder Marken-Suche via searchCatalogItems.

    - keywords: Freitext-Suchbegriff (z.B. "Star Wars Helm").
    - brand:    optionaler Marken-Filter (brandNames). Wenn keine keywords
                angegeben sind, wird der Markenname selbst als Suchbegriff genutzt.
    Mindestens eines von keywords/brand ist Pflicht (SP-API verlangt
    'keywords' ODER 'identifiers'; brandNames allein reicht NICHT als Suchkriterium).

    Paginiert ueber pagination.nextToken bis max_pages erreicht oder kein
    weiterer Token. Liefert Stammdaten (asin, ean, brand, title, Bilder, Masse) —
    KEINE Preise/Fees. EAN wird aus identifiers extrahiert (kann '' sein).

    HINWEIS: Amazon liefert NICHT garantiert *alle* Treffer, sondern nur was der
    Katalog-Suchindex je Marketplace zurueckgibt (paginiert). Obergrenze ist
    max_pages * page_size gedeckelt (Default 5*20 = 100).

    HTTP 429 wird propagiert fuer @_retry.

    credentials: SP-API-Creds dict oder None (dann Auto-Load via _credentials.py).
    """
    keywords = (keywords or '').strip()
    brand    = (brand or '').strip()
    # SP-API: keywords ODER identifiers Pflicht. Ohne keywords den Markennamen nutzen.
    effective_keywords = keywords or brand
    if not effective_keywords:
        return [CatalogResult(error='Stichwort oder Marke erforderlich')]

    credentials = get_credentials(credentials)
    mktpl    = get_marketplace(marketplace)
    mktpl_id = mktpl.marketplace_id

    try:
        catalog = CatalogItemsV20220401(credentials=credentials, marketplace=mktpl)
    except Exception as e:
        return [CatalogResult(error=f'SP-API-Client-Fehler: {e}')]

    page_size = max(1, min(int(page_size), 20))   # SP-API erlaubt max 20
    results: list[CatalogResult] = []
    seen_asins: set[str] = set()
    page_token: Optional[str] = None

    for _page in range(max(1, int(max_pages))):
        params = dict(
            keywords=effective_keywords,
            brandNames=[brand] if brand else None,   # nur filtern wenn Marke gesetzt
            includedData=_INCLUDED_ALL,
            marketplaceIds=[mktpl_id],
            pageSize=page_size,
        )
        if page_token:
            params['pageToken'] = page_token
        params = {k: v for k, v in params.items() if v is not None}

        try:
            catalog_limiter.wait()
            resp = catalog.search_catalog_items(**params)
        except Exception as e:
            if '429' in str(e) or 'throttl' in str(e).lower():
                raise                           # @_retry uebernimmt
            results.append(CatalogResult(error=f'Katalog-Suche fehlgeschlagen: {e}'))
            break

        payload = resp.payload or {}
        items   = payload.get('items', []) or []
        for it in items:
            asin = it.get('asin', '')
            if asin and asin in seen_asins:
                continue
            seen_asins.add(asin)
            ean = _ean_from_identifiers(it, mktpl_id)
            results.append(_parse_item(it, ean=ean, mktpl_id=mktpl_id))

        page_token = ((payload.get('pagination') or {}).get('nextToken'))
        if not page_token:
            break

    return results


def search_by_brand(
    brand: str,
    keywords: Optional[str] = None,
    credentials: Optional[dict] = None,
    marketplace: str = 'DE',
    max_pages: int = 5,
    page_size: int = 20,
) -> list[CatalogResult]:
    """Marken-Suche — duenner Wrapper um search_catalog (brand ist Pflicht).

    Rueckwaertskompatibel. Fuer reine Stichwort-Suche search_catalog(keywords=..) nutzen.
    """
    brand = (brand or '').strip()
    if not brand:
        return [CatalogResult(error='Leere Marke')]
    return search_catalog(
        keywords=keywords, brand=brand, credentials=credentials,
        marketplace=marketplace, max_pages=max_pages, page_size=page_size,
    )


def _ean_from_identifiers(item: dict, mktpl_id: str) -> str:
    """Extrahiert eine EAN/GTIN/UPC aus den CatalogItem-identifiers (oder '').

    Vorrang EAN > GTIN > UPC; GTIN-14 mit fuehrender 0 wird zur 13-stelligen EAN.
    """
    gefunden: dict[str, str] = {}
    for ident_set in item.get('identifiers') or []:
        if ident_set.get('marketplaceId') and ident_set.get('marketplaceId') != mktpl_id:
            continue
        for ident in ident_set.get('identifiers', []) or []:
            typ = ident.get('identifierType')
            val = str(ident.get('identifier', '')).strip()
            if typ in ('EAN', 'GTIN', 'UPC') and val and typ not in gefunden:
                gefunden[typ] = val
    for typ in ('EAN', 'GTIN', 'UPC'):
        val = gefunden.get(typ, '')
        if val:
            return val[1:] if len(val) == 14 and val.startswith('0') else val
    return ''


# ══════════════════════════════════════════════════════════════════════════════
# Interner Parser — gemeinsam fuer search_by_ean und search_by_asin
# ══════════════════════════════════════════════════════════════════════════════

def _parse_item(item: dict, ean: str, mktpl_id: str) -> CatalogResult:
    """Vollstaendiges Parsen eines SP-API CatalogItems-Eintrags."""
    asin      = item.get('asin', '')
    summaries = item.get('summaries') or [{}]
    img_sets  = item.get('images') or []
    attrs     = item.get('attributes') or {}
    clsfs     = item.get('classifications') or []
    dims_list = item.get('dimensions') or []
    sales_rks = item.get('salesRanks') or []

    # ── Name & Brand ──────────────────────────────────────────────────────────
    title, brand = _parse_summaries(summaries, mktpl_id)

    # ── MPN: model_number -> manufacturer_part_number -> part_number ──────────
    def _attr_val(key: str) -> str:
        lst = attrs.get(key) or []
        return lst[0].get('value', '') if lst else ''

    mpn = (_attr_val('model_number') or
           _attr_val('manufacturer_part_number') or
           _attr_val('part_number'))

    # ── Kategorie aus Klassifikations-Hierarchie ──────────────────────────────
    # SP-API liefert `classifications` MARKTPLATZ-GRUPPIERT mit geschachtelter
    # innerer classifications-Liste (gleiche Struktur wie salesRanks). Frueher wurde
    # faelschlich clsfs[-1].displayName gelesen (das ist die Marktplatz-Gruppe ohne
    # displayName) -> Kategorie war IMMER leer. Jetzt: passenden Marktplatz waehlen,
    # in die innere Liste absteigen (erster Eintrag = spezifischste Klassifikation),
    # flache Alt-Struktur defensiv weiterhin unterstuetzen.
    category = ''
    _cls_grp = next((c for c in clsfs
                     if isinstance(c, dict) and c.get('marketplaceId') == mktpl_id), None)
    if _cls_grp is None and clsfs and isinstance(clsfs[0], dict):
        _cls_grp = clsfs[0]
    if isinstance(_cls_grp, dict):
        _nested = _cls_grp.get('classifications') or []
        _leaf = _nested[0] if (_nested and isinstance(_nested[0], dict)) else _cls_grp
        category = _leaf.get('displayName') or _leaf.get('classificationId', '') or ''

    # ── Bullet-Points, Short-Desc, Long-Desc ─────────────────────────────────
    bullet_list   = [b.get('value', '') for b in attrs.get('bullet_point', [])   if b.get('value')]
    special_feats = [f.get('value', '') for f in attrs.get('special_features', []) if f.get('value')]
    short_desc    = bullet_list[0][:255] if bullet_list else ''

    if bullet_list:
        long_desc = '\n'.join(f'• {b}' for b in bullet_list)
        sf_extra  = [f for f in special_feats if f not in bullet_list]
        if sf_extra:
            long_desc += '\n\n' + '\n'.join(f'• {f}' for f in sf_extra)
    elif special_feats:
        long_desc = '\n'.join(f'• {f}' for f in special_feats)
    else:
        long_desc = _attr_val('item_description') or _attr_val('product_description')

    # ── Merkmale: Farbe, Groesse, Material … ─────────────────────────────────
    features = [
        {'name': lbl, 'value': _attr_val(k)}
        for k, lbl in _ATTR_LABELS.items()
        if _attr_val(k)
    ]

    # ── Abmessungen & Gewicht ─────────────────────────────────────────────────
    dim_entry = dims_list[0] if dims_list else {}
    item_dim  = dim_entry.get('item') or {}
    pkg_dim   = dim_entry.get('package') or {}

    def _dim_val(d: dict, key: str) -> tuple:
        node = d.get(key) or {}
        return node.get('value', 0), node.get('unit', '')

    w_v,  w_u  = _dim_val(item_dim, 'weight')
    h_v,  h_u  = _dim_val(item_dim, 'height')
    l_v,  l_u  = _dim_val(item_dim, 'length')
    wi_v, wi_u = _dim_val(item_dim, 'width')
    pw_v, pw_u = _dim_val(pkg_dim,  'weight')

    weight_kg = _to_kg(w_v,  w_u)  if w_v  else 0.0
    height_cm = _to_cm(h_v,  h_u)  if h_v  else 0.0
    length_cm = _to_cm(l_v,  l_u)  if l_v  else 0.0
    width_cm  = _to_cm(wi_v, wi_u) if wi_v else 0.0
    ship_kg   = _to_kg(pw_v, pw_u) if pw_v else weight_kg

    # ── Bilder (dedupliziert, hoechste Aufloesung) ────────────────────────────
    all_images = collect_amazon_images(img_sets)

    # ── BSR ───────────────────────────────────────────────────────────────────
    bsr, bsr_cat, bsr_disp, bsr_disp_cat, disp_ranks, class_ranks = (
        _parse_sales_ranks(sales_rks, mktpl_id)
    )

    # ── Kategorie-Fallback ueber den BSR-Titel ────────────────────────────────
    # Lieferte die Klassifikation keine Kategorie, den PDP-Hauptkategorie-Titel aus
    # dem displayGroupRank nutzen (sehr zuverlaessig, gleiche Quelle wie der BSR),
    # sonst den classificationRank-Titel. Damit ist die Kategorie-getriebene Logik
    # (Retourenquote/BSR-Tabelle/Referral-Fallback) auch ohne classifications nutzbar.
    if not category:
        category = bsr_disp_cat or bsr_cat or ''

    # ── Bewertung ────────────────────────────────────────────────────────────
    rating, review_count = _parse_rating(attrs)

    # ── Variations (Parent/Child) ─────────────────────────────────────────────
    parent_asins, child_asins = _parse_relationships(item.get('relationships') or [], mktpl_id)

    # ── Produkttyp + Sicherheit ──────────────────────────────────────────────
    pts = item.get('productTypes') or []
    pt = next((x for x in pts if isinstance(x, dict) and x.get('marketplaceId') == mktpl_id), None)         or (pts[0] if pts and isinstance(pts[0], dict) else {})
    product_type = str(pt.get('productType') or '')

    return CatalogResult(
        ean=ean,
        asin=asin,
        title=title,
        brand=brand,
        mpn=mpn,
        category=category,
        short_desc=short_desc,
        long_desc=long_desc,
        bullet_points=bullet_list,
        features=features,
        main_image=all_images[0] if all_images else '',
        all_images=all_images,
        weight_kg=weight_kg,
        ship_kg=ship_kg,
        width_cm=width_cm,
        height_cm=height_cm,
        length_cm=length_cm,
        bsr=bsr,
        bsr_category=bsr_cat,
        bsr_display=bsr_disp,
        bsr_display_category=bsr_disp_cat,
        bsr_display_ranks=disp_ranks,
        bsr_class_ranks=class_ranks,
        rating=rating,
        review_count=review_count,
        parent_asins=parent_asins,
        child_asins=child_asins,
        product_type=product_type,
        sicherheit=_parse_sicherheit(attrs),
        error=None,
    )


def _parse_sicherheit(attrs: dict) -> dict:
    """Gefahrgut-/Batterie-Angaben aus den Katalog-Attributen. Nur was Amazon liefert,
    fehlende Angaben bleiben None (unbekannt, nicht 'nein').
    dg_hz: supplier_declared_dg_hz_regulation ('not_applicable' = kein Gefahrgut;
    ghs/storage/transportation/waste/other = Gefahrgut-Pruefung bei FBA).
    un: UN-Nummer aus hazmat (UN9998 = Amazon-Kennung fuer nicht reguliert)."""
    def erster(key: str):
        lst = attrs.get(key) or []
        return lst[0].get('value') if lst and isinstance(lst[0], dict) else None

    dg = [str(x.get('value')) for x in attrs.get('supplier_declared_dg_hz_regulation') or []
          if isinstance(x, dict) and x.get('value')]
    un = name = None
    for x in attrs.get('hazmat') or []:
        if not isinstance(x, dict):
            continue
        if x.get('aspect') == 'united_nations_regulatory_id':
            un = str(x.get('value') or '') or None
        elif x.get('aspect') == 'proper_shipping_name':
            name = str(x.get('value') or '') or None
    lith = None
    for x in attrs.get('lithium_battery') or []:
        if isinstance(x, dict):
            wh = (x.get('energy_content') or [{}])[0].get('value')
            pack = (x.get('packaging') or [{}])[0].get('value')
            lith = {'wh': wh, 'verpackung': pack}
            break

    def janein(key: str):
        v = erster(key)
        return v if isinstance(v, bool) else None

    return {'dg_hz': dg or None, 'un': un, 'versandname': name,
            'batterien_noetig': janein('batteries_required'),
            'batterien_dabei': janein('batteries_included'),
            'akku_dabei': janein('includes_rechargable_battery'),
            'lithium': lith,
            'fluessig': janein('contains_liquid_contents')}


def _parse_summaries(summaries: list, mktpl_id: str) -> tuple[str, str]:
    """Titel und Brand aus dem marktplatz-spezifischen Summary; Fallback: erster Eintrag."""
    for s in summaries:
        if s.get('marketplaceId') == mktpl_id:
            return (
                s.get('itemName') or s.get('item_name') or '',
                s.get('brandName') or s.get('brand') or '',
            )
    if summaries:
        s = summaries[0]
        return (
            s.get('itemName') or s.get('item_name') or '',
            s.get('brandName') or s.get('brand') or '',
        )
    return '', ''


def _parse_sales_ranks(
    sales_ranks: list, mktpl_id: str
) -> tuple[Optional[int], str, Optional[int], str, list, list]:
    """
    BSR aus salesRanks extrahieren.

    Gibt zurueck:
      (bsr, bsr_cat, bsr_display, bsr_display_cat, disp_ranks, class_ranks)

    bsr:         primaerer BSR fuer Scoring — displayGroupRank zuerst, classificationRank als Fallback.
    bsr_display: displayGroupRank (Hauptkategorie wie auf Produktdetailseite).
    class_ranks: alle classificationRanks [{rank, title}] — EAN2JTL-Kompatibilitaet.
    disp_ranks:  alle displayGroupRanks  [{rank, title}].

    Sucht zuerst marktplatz-spezifischen Eintrag; Fallback: erster verfuegbarer.
    """
    disp_ranks:  list = []
    class_ranks: list = []

    # Marktplatz-spezifisch suchen, dann Fallback auf ersten Eintrag
    target = None
    for sr in sales_ranks:
        if sr.get('marketplaceId') == mktpl_id:
            target = sr
            break
    if target is None and sales_ranks:
        target = sales_ranks[0]

    if target:
        disp_ranks = [
            {'rank': e['rank'], 'title': e.get('title', '')}
            for e in target.get('displayGroupRanks', [])
            if e.get('rank') is not None
        ]
        class_ranks = [
            {'rank': e['rank'], 'title': e.get('title', '')}
            for e in target.get('classificationRanks', [])
            if e.get('rank') is not None
        ]

    bsr_display     = disp_ranks[0]['rank']  if disp_ranks  else None
    bsr_display_cat = disp_ranks[0]['title'] if disp_ranks  else ''
    bsr_class       = class_ranks[0]['rank'] if class_ranks else None
    bsr_class_cat   = class_ranks[0]['title'] if class_ranks else ''

    # primaerer BSR: displayGroup (Hauptseite) zuerst, Klassifikation als Fallback
    if bsr_display is not None:
        return bsr_display, bsr_display_cat, bsr_display, bsr_display_cat, disp_ranks, class_ranks
    if bsr_class is not None:
        return bsr_class, bsr_class_cat, None, '', disp_ranks, class_ranks
    return None, '', None, '', [], []


def _parse_relationships(relationships: list, mktpl_id: str) -> tuple[list[str], list[str]]:
    """
    Parent-/Child-ASINs aus dem relationships-Block extrahieren.
    Sucht zuerst den marktplatz-spezifischen Eintrag, Fallback: erster verfuegbarer.
    """
    target = None
    for r in relationships:
        if r.get('marketplaceId') == mktpl_id:
            target = r
            break
    if target is None and relationships:
        target = relationships[0]

    parents: list[str] = []
    children: list[str] = []
    if target:
        for rel in target.get('relationships', []):
            parents.extend(rel.get('parentAsins') or [])
            children.extend(rel.get('childAsins') or [])
    # Duplikate entfernen, Reihenfolge erhalten
    return list(dict.fromkeys(parents)), list(dict.fromkeys(children))


def _parse_rating(attributes: dict) -> tuple[Optional[float], int]:
    """
    Best-Effort: Sternebewertung + Review-Count aus Attributen.
    Attribut-Keys variieren je Kategorie und Marktplatz -> mehrere Fallbacks.
    None fuer rating ist normaler Zustand (API liefert es nicht garantiert).
    """
    rating = None
    for key in ('average_customer_reviews', 'average_customer_review',
                'customerAverageReview', 'customer_reviews'):
        val = attributes.get(key)
        if isinstance(val, list) and val:
            try:
                rating = float(str(val[0].get('value', '')).replace(',', '.'))
                break
            except (ValueError, AttributeError):
                pass

    review_count = 0
    for key in ('number_of_customer_reviews', 'customer_review_count', 'customerReviewCount'):
        val = attributes.get(key)
        if isinstance(val, list) and val:
            try:
                review_count = int(val[0].get('value', 0))
                break
            except (ValueError, AttributeError):
                pass

    return rating, review_count
