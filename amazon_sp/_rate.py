#!/usr/bin/env python3
"""
amazon_sp  _rate.py  v1.2.0
=============================
Rate-Limiter und Retry-Decorator fuer Amazon SP-API-Aufrufe.
Intern — nicht direkt importieren; oeffentliche Exporte via amazon_sp/__init__.py.

Rate-Limits Amazon SP-API (konservative Werte fuer DE):
  CatalogItems:                   2 req/s, Burst 2  -> 0,6 s Mindestabstand
  ProductsV0 / Fees:             ~0,5 req/s         -> 2,2 s Mindestabstand
  ListingsRestrictions:           5 req/s, Burst 10 -> 0,25 s Mindestabstand

CHANGELOG
---------
v1.2.0  (2026-12-05)
  - competitive_limiter (getCompetitivePricing) + fees_batch_limiter
    (getMyFeesEstimates): eigene Limiter je Operation. Amazon fuehrt je Operation
    ein eigenes Kontingent (je 0,5 req/s); ueber den gemeinsamen 2,2-s-Pricing-
    Limiter blockierten sich Preis- und Gebuehren-Sammelabrufe gegenseitig.
v1.1.0  (2026-12-04)
  - restrictions_limiter: eigener Limiter fuer getListingsRestrictions (5 req/s),
    vorher teilte die Pruefung den 2,2-s-Pricing-Limiter (Engpass in Massenlaeufen).
v1.0.0
  - Initiales Release.
"""
import functools
import threading
import time

__version__ = "1.1.0"


class RateLimiter:
    """
    Thread-sicherer Mindestabstand zwischen aufeinanderfolgenden API-Aufrufen.
    Erster Aufruf ist sofort; Folgeaufrufe warten nur wenn noetig.
    """
    def __init__(self, min_interval_s: float = 0.5):
        self.min_interval = min_interval_s
        self._last        = 0.0
        self._lock        = threading.Lock()

    def wait(self):
        with self._lock:
            elapsed = time.monotonic() - self._last
            if elapsed < self.min_interval:
                time.sleep(self.min_interval - elapsed)
            self._last = time.monotonic()


def _retry(func):
    """
    Decorator: Exponential Backoff bei HTTP 429 / Throttling.
    3 Versuche; Wartezeiten: 2 s -> 4 s. Alle anderen Fehler sofort weiterwerfen.
    """
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        for attempt in range(3):
            try:
                return func(*args, **kwargs)
            except Exception as e:
                if '429' in str(e) or 'throttl' in str(e).lower():
                    if attempt < 2:
                        time.sleep(2 ** attempt * 2)
                        continue
                raise
    return wrapper


# Modul-weite Instanzen — von catalog.py, pricing.py, fees.py, restrictions.py genutzt
catalog_limiter = RateLimiter(min_interval_s=0.6)
pricing_limiter = RateLimiter(min_interval_s=2.2)
# getListingsRestrictions: 5 req/s, Burst 10 (eigenes Kontingent, nicht Pricing).
restrictions_limiter = RateLimiter(min_interval_s=0.25)
# getItemOffersBatch hat ein STRENGERES Limit als der Einzel-Call: 0,1 Req/s
# (Burst 1) -> 1 Batch-Call/10 s. Pro Call aber bis 20 ASINs => ~2 ASIN/s
# (4x Durchsatz + ~20x weniger HTTP-Calls vs. Einzel-getItemOffers).
pricing_batch_limiter = RateLimiter(min_interval_s=10.0)
# getCompetitivePricing (20 ASINs/Call) und getMyFeesEstimates (20/Call): je 0,5 req/s,
# Burst 1, je eigenes Kontingent -> eigene Limiter, damit sie parallel laufen koennen.
competitive_limiter   = RateLimiter(min_interval_s=2.1)
fees_batch_limiter    = RateLimiter(min_interval_s=2.1)
