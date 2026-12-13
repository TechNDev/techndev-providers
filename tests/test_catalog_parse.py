#!/usr/bin/env python3
"""Parser-Tests fuer amazon_sp.catalog._parse_item — Kategorie-Extraktion.
Regression fuer den Bug "Kategorie immer leer" (classifications marktplatz-gruppiert
mit geschachtelter innerer Liste)."""
from amazon_sp.catalog import _parse_item, _match_ean_in_chunk

DE = "A1PA6795UKMFR9"


def _ident_item(ean, idtype="EAN", mkt=DE):
    return {"identifiers": [{"marketplaceId": mkt,
                             "identifiers": [{"identifierType": idtype, "identifier": ean}]}]}


def test_match_ean_direct():
    assert _match_ean_in_chunk(_ident_item("5702016914320"), DE, {"5702016914320"}) == "5702016914320"


def test_match_ean_gtin14_leading_zero():
    # Item meldet GTIN-14 (fuehrende 0) -> auf 13-stellige EAN aus dem Chunk mappen
    assert _match_ean_in_chunk(_ident_item("05702016914320", "GTIN"), DE, {"5702016914320"}) == "5702016914320"


def test_match_ean_ignores_other_marketplace():
    assert _match_ean_in_chunk(_ident_item("5702016914320", mkt="OTHER"), DE, {"5702016914320"}) is None


def test_match_ean_no_match():
    assert _match_ean_in_chunk(_ident_item("9999999999999"), DE, {"5702016914320"}) is None


def _item(classifications=None, sales_ranks=None):
    return {
        "asin": "B0TEST123",
        "summaries": [{"marketplaceId": DE, "itemName": "Test LEGO Set", "brand": "LEGO"}],
        "classifications": classifications or [],
        "salesRanks": sales_ranks or [],
    }


def test_category_from_nested_classifications():
    # echte SP-API-Struktur: marktplatz-gruppiert -> innere classifications-Liste
    item = _item(classifications=[
        {"marketplaceId": DE,
         "classifications": [{"classificationId": "123", "displayName": "Konstruktionsspielzeug"}]},
    ])
    res = _parse_item(item, "4000000000000", DE)
    assert res.category == "Konstruktionsspielzeug"


def test_category_falls_back_to_bsr_display_title():
    # keine classifications -> PDP-Hauptkategorie aus displayGroupRank-Titel
    item = _item(sales_ranks=[
        {"marketplaceId": DE,
         "displayGroupRanks": [{"rank": 410923, "title": "Spielzeug"}],
         "classificationRanks": [{"rank": 5000, "title": "Baukloetze"}]},
    ])
    res = _parse_item(item, "4000000000000", DE)
    assert res.category == "Spielzeug"
    assert res.bsr == 410923


def test_category_falls_back_to_classification_rank_title():
    # nur classificationRanks -> dessen Titel
    item = _item(sales_ranks=[
        {"marketplaceId": DE, "classificationRanks": [{"rank": 5000, "title": "Modellbau"}]},
    ])
    res = _parse_item(item, "4000000000000", DE)
    assert res.category == "Modellbau"


def test_category_empty_when_no_data():
    res = _parse_item(_item(), "4000000000000", DE)
    assert res.category == ""


def test_classifications_prefers_matching_marketplace():
    item = _item(classifications=[
        {"marketplaceId": "OTHER", "classifications": [{"displayName": "Wrong"}]},
        {"marketplaceId": DE,      "classifications": [{"displayName": "Spielzeug & Spiele"}]},
    ])
    res = _parse_item(item, "4000000000000", DE)
    assert res.category == "Spielzeug & Spiele"


# ── EAN bei ASIN-Suche (v1.5.0) ─────────────────────────────────────────────

def test_ean_from_identifiers_prefers_ean_and_strips_gtin14():
    from amazon_sp.catalog import _ean_from_identifiers
    item = {"identifiers": [{"marketplaceId": DE, "identifiers": [
        {"identifierType": "UPC", "identifier": "012345678905"},
        {"identifierType": "EAN", "identifier": "5702016913767"}]}]}
    assert _ean_from_identifiers(item, DE) == "5702016913767"
    assert _ean_from_identifiers(_ident_item("05702016913767", "GTIN"), DE) == "5702016913767"
    assert _ean_from_identifiers(_ident_item("5702016913767", mkt="OTHER"), DE) == ""


def test_search_by_asin_keeps_ean(monkeypatch):
    import amazon_sp.catalog as cat

    class _Resp:
        payload = {"asin": "B08G4KJGG3",
                   "summaries": [{"marketplaceId": DE, "itemName": "Blumenstrauss", "brand": "LEGO"}],
                   **_ident_item("5702016913767")}

    class _Api:
        def __init__(self, **kw): pass
        def get_catalog_item(self, **kw): return _Resp()

    monkeypatch.setattr(cat, "CatalogItemsV20220401", _Api)
    monkeypatch.setattr(cat, "get_credentials", lambda c: {})
    monkeypatch.setattr(cat.catalog_limiter, "wait", lambda: None)
    r = cat.search_by_asin("B08G4KJGG3")
    assert r.asin == "B08G4KJGG3" and r.ean == "5702016913767"


def test_sicherheit_und_produkttyp():
    from amazon_sp.catalog import _parse_item
    mk = 'A1PA6795UKMFR9'
    item = {'asin': 'B00X', 'productTypes': [{'marketplaceId': mk, 'productType': 'RADIO'}],
            'attributes': {
                'supplier_declared_dg_hz_regulation': [{'value': 'not_applicable'}],
                'hazmat': [{'aspect': 'united_nations_regulatory_id', 'value': 'UN9998'},
                           {'aspect': 'proper_shipping_name', 'value': 'Batteries, dry'}],
                'batteries_required': [{'value': True}],
                'lithium_battery': [{'energy_content': [{'unit': 'watt_hours', 'value': 3.9}],
                                     'packaging': [{'value': 'batteries_contained_in_equipment'}]}]}}
    r = _parse_item(item, '', mk)
    assert r.product_type == 'RADIO'
    s = r.sicherheit
    assert s['dg_hz'] == ['not_applicable'] and s['un'] == 'UN9998'
    assert s['batterien_noetig'] is True and s['batterien_dabei'] is None
    assert s['lithium'] == {'wh': 3.9, 'verpackung': 'batteries_contained_in_equipment'}
