#!/usr/bin/env python3
"""
amazon_sp  restrictions.py  v1.2.0
=====================================
Verkaufserlaubnis via Listings Restrictions API.
Extrahiert aus amz-einkauf data_collector._add_restrictions.

CHANGELOG
---------
v1.2.0  (2026-12-04)
  - Eigener restrictions_limiter (0,25 s statt 2,2-s-Pricing-Limiter) und
    Wiederverwendung des ListingsRestrictions-Clients je Marktplatz/Zugang
    (vorher je Aufruf neuer Client + Token-Client + TLS-Verbindung, ~0,7 s).
    Gemessen (10 ASINs, DE): 0,39 s je ASIN statt >= 2,2 s; Ergebnis unveraendert.

v1.1.0  (2026-05-30)
  - credentials-Parameter optional (Default None): Auto-Load via _credentials.py.

v1.0.0  (2026-05-25)
  - Initiales Release
  - check_restrictions(): leere restrictions-Liste -> True (Verkauf erlaubt)
    conditionType='new_new' explizit — SP-API erwartet Condition fuer
    zuverlaessige Pruefung (ohne: teils leere Antwort oder 400 Bad Request)
"""
from __future__ import annotations

from typing import Optional

from sp_api.api import ListingsRestrictions

from ._rate import _retry, restrictions_limiter
from ._credentials import get_credentials
from ._helpers import get_marketplace, get_marketplace_id

__version__ = "1.2.0"

# Client je (Marktplatz, refresh_token) wiederverwenden — spart Client-/Token-/TLS-Aufbau.
_CLIENTS: dict = {}


def _client(credentials: dict, mktpl):
    key = (str(mktpl), str((credentials or {}).get("refresh_token", ""))[-12:])
    api = _CLIENTS.get(key)
    if api is None:
        api = _CLIENTS[key] = ListingsRestrictions(credentials=credentials, marketplace=mktpl)
    return api


@_retry
def check_restrictions(
    asin: str,
    seller_id: str,
    credentials: Optional[dict] = None,
    marketplace: str = 'DE',
) -> Optional[bool]:
    """
    Prueft ob der Verkauf des Produkts fuer den gegebenen Seller erlaubt ist.

    Gibt zurueck:
      True   = Verkauf erlaubt (leere restrictions-Liste)
      False  = gesperrt (restrictions vorhanden)
      None   = API-Fehler oder seller_id leer

    credentials: SP-API-Creds dict oder None (dann Auto-Load via _credentials.py).
    HTTP 429 wird propagiert fuer @_retry.
    """
    if not seller_id:
        return None

    credentials = get_credentials(credentials)
    mktpl    = get_marketplace(marketplace)
    mktpl_id = get_marketplace_id(marketplace)

    try:
        restrictions_limiter.wait()
        api  = _client(credentials, mktpl)
        resp = api.get_listings_restrictions(
            asin=asin,
            conditionType='new_new',
            sellerId=seller_id,
            marketplaceIds=[mktpl_id],
        )
        restrictions = (resp.payload or {}).get('restrictions', [])
        return len(restrictions) == 0

    except Exception as e:
        if '429' in str(e) or 'throttl' in str(e).lower():
            raise
        return None
