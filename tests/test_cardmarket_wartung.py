"""Wartungssperre (client v1.8.0): nach HTTP 503 keine weiteren Anfragen bis Pausenende."""
import io
import sys
import time
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cardmarket import client as c  # noqa: E402

CREDS = {k: "x" for k in c._REQUIRED}


@pytest.fixture
def umgebung(tmp_path, monkeypatch):
    monkeypatch.setattr(c, "WARTUNG_DATEI", tmp_path / "wartung.json")
    aufrufe = []

    def urlopen(req, timeout=0):
        aufrufe.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 503, "x", {},
                                     io.BytesIO(b'{"reason": "Maintenance is active, try again later"}'))
    monkeypatch.setattr(c.urllib.request, "urlopen", urlopen)
    return aufrufe


def test_503_sperrt_weitere_anfragen(umgebung):
    cm = c.CardmarketClient(CREDS)
    with pytest.raises(c.CardmarketWartung):
        cm._get("/order/1")
    assert c.wartung_bis() > time.time()
    for _ in range(5):
        with pytest.raises(c.CardmarketWartung, match="Maintenance is active"):
            cm._get("/order/2")
    assert len(umgebung) == 1                       # nur die erste Anfrage ging raus


def test_nach_pause_wieder_probe(umgebung, monkeypatch):
    cm = c.CardmarketClient(CREDS)
    with pytest.raises(c.CardmarketWartung):
        cm._get("/order/1")
    monkeypatch.setattr(c.time, "time", lambda: time.monotonic() + 1e10)
    with pytest.raises(c.CardmarketWartung):
        cm._get("/order/1")
    assert len(umgebung) == 2


def test_stock_file_wiederholt_nicht(umgebung, monkeypatch):
    monkeypatch.setattr(c, "STOCK_FILE_SPERRE", c.WARTUNG_DATEI.with_suffix(".lock"))
    monkeypatch.setattr(c.time, "sleep", lambda s: pytest.fail("darf nicht warten"))
    with pytest.raises(c.CardmarketWartung):
        c.CardmarketClient(CREDS).stock_file_raw(1)
    assert len(umgebung) == 1


def test_anderes_503_kurze_pause(tmp_path, monkeypatch):
    monkeypatch.setattr(c, "WARTUNG_DATEI", tmp_path / "wartung.json")

    def urlopen(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 503, "x", {},
                                     io.BytesIO(b"<html><body><h1>503 Service Unavailable</h1>No server"))
    monkeypatch.setattr(c.urllib.request, "urlopen", urlopen)
    cm = c.CardmarketClient(CREDS)
    with pytest.raises(c.CardmarketWartung, match="nicht erreichbar"):
        cm._get("/orders/seller/paid/1")
    assert c.wartung_bis() - time.time() <= c.AUSFALL_PAUSE_S + 1
    with pytest.raises(c.CardmarketWartung, match="nicht erreichbar"):
        cm._get("/orders/seller/paid/1")
