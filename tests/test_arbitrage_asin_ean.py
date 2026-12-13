#!/usr/bin/env python3
"""Aufruf nur mit ASIN: die EAN aus dem Katalog muss im Ergebnis landen.

Regressionstest zu pipelines.arbitrage v0.12.1 — vorher blieb res.ean leer, obwohl
search_by_asin() die EAN aus den identifiers liefert (MarginPilot-Erweiterung auf einer
Amazon-Seite zeigte „EAN –“, Lieferanten-/idealo-Abgleich lief ins Leere). Kein Netzwerk.
"""
import pytest

# pipelines.arbitrage braucht reseller_profitability (Schwester-Repo, privat, nicht in der CI)
pytest.importorskip("reseller_profitability", reason="reseller_profitability nicht installiert (Schwester-Repo)")

import pipelines.arbitrage as arb  # noqa: E402
from amazon_sp.catalog import CatalogResult  # noqa: E402


def _ohne_markt(monkeypatch, katalog):
    monkeypatch.setattr(arb, "search_by_asin", lambda asin, **kw: katalog)
    monkeypatch.setattr(arb, "search_by_ean", lambda ean, **kw: katalog)

    def _kein_netz(*a, **kw):
        raise RuntimeError("kein Netz im Test")

    for name in ("get_offers", "get_fees_breakdown", "estimate_fba_fees", "check_restrictions"):
        monkeypatch.setattr(arb, name, _kein_netz)


def test_nur_asin_uebernimmt_katalog_ean(monkeypatch):
    _ohne_markt(monkeypatch, CatalogResult(asin="B0H5VXJ9Z4", ean="4711377460880",
                                           title="MSI GeForce RTX 5060 8G Ventus 2X OC V1"))
    res = arb.evaluate_arbitrage(ek_netto=0.0, asin="B0H5VXJ9Z4", include_ebay=False)
    assert res.asin == "B0H5VXJ9Z4"
    assert res.ean == "4711377460880"


def test_uebergebene_ean_bleibt(monkeypatch):
    _ohne_markt(monkeypatch, CatalogResult(asin="B0H5VXJ9Z4", ean="4711377460880"))
    res = arb.evaluate_arbitrage(ek_netto=0.0, ean="4711377460873", include_ebay=False)
    assert res.ean == "4711377460873"


def test_katalog_ohne_ean_bleibt_leer(monkeypatch):
    _ohne_markt(monkeypatch, CatalogResult(asin="B0H5VXJ9Z4", ean=""))
    res = arb.evaluate_arbitrage(ek_netto=0.0, asin="B0H5VXJ9Z4", include_ebay=False)
    assert not res.ean
