import os
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

import json

from app.client import speedtest as sp
from app.client.connection import Connection
from app.client.kv import get_setting
from app.client.hostapi import HostClient, HostError
from app.config import Settings
from app.db import connect
from app.host import api as host_api
from app.host import clients as cl
from app.host import shares as sh
from app.main import create_app
from tests.conftest import PASSWORD
from tests.socks import Socks5Proxy

MIB = 1024 * 1024


# --- Messung (reine Rechnung mit künstlicher Uhr) ---------------------------------------------

class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def stream(clock, items):
    """items: (Größe, Wartezeit davor). Die Uhr läuft, bevor das Stück „ankommt“."""
    for size, delay in items:
        clock.now += delay
        yield b"x" * size


def test_rate_ab_dem_ersten_byte():
    clock = Clock()
    m = sp.measure("t", stream(clock, [(MIB, 2.0), (MIB, 1.0), (MIB, 1.0), (MIB, 1.0)]), clock=clock)
    assert m.bytes == 4 * MIB and m.first_byte == 2.0
    assert m.seconds == 5.0  # gesamt, inklusive Wartezeit
    assert m.mb_per_s == pytest.approx(1.0)  # 3 MB in 3 s nach dem ersten Stück
    assert m.name == "t"


def test_stopp_nach_der_zeit():
    clock = Clock()
    items = [(MIB, 0.5)] + [(MIB, 1.0)] * 100
    m = sp.measure("t", stream(clock, items), max_seconds=5.0, clock=clock)
    assert m.seconds <= 5.5 and m.bytes < 10 * MIB  # nicht alles gelesen


def test_ein_einziges_stueck_und_leere_antwort():
    clock = Clock()
    one = sp.measure("t", stream(clock, [(2 * MIB, 1.0)]), clock=clock)
    assert one.bytes == 2 * MIB and one.mb_per_s == pytest.approx(2.0)  # Fallback: ab dem Start gerechnet
    clock2 = Clock()
    clock2.now = 3.0
    none = sp.measure("t", iter([]), clock=clock2, started=1.0)
    assert none.bytes == 0 and none.first_byte is None and none.mb_per_s == 0.0


def test_erklaerungen():
    def m(rate):
        return sp.Measurement("x", 10 * MIB, 10 * MIB / (rate * MIB), 0.1, rate_mb_s=rate)

    assert any("Festplatte" in h and "deutlich langsamer" in h for h in sp.interpret(m(6.0), m(2.0)))
    assert any("bremst nicht" in h for h in sp.interpret(m(2.2), m(2.0)))
    # Sehr schnelle Festplatte: auch wenn sie „langsamer als der Weg“ ist, bremst sie keine Leitung.
    assert any("bremst nicht" in h for h in sp.interpret(m(1500.0), m(400.0)))
    assert not any("deutlich langsamer" in h for h in sp.interpret(m(1500.0), m(400.0)))
    text = " ".join(sp.interpret(m(2.2), None))
    assert "2,2 MB/s" in text and "18 Mbit" in text and "Tailscale" in text
    assert sp.interpret(None, None) == []


# --- Host-Schnittstelle -------------------------------------------------------------------

@pytest.fixture
def host(make_client, data_dir: Path):
    big = data_dir / "Animes" / "gross.mkv"
    big.write_bytes(os.urandom(6 * MIB))
    os.utime(big, (time.time() - 3600,) * 2)
    admin = make_client("host")
    admin.post("/login", data={"password": PASSWORD})
    admin.post("/shares", data={"name": "Animes", "path": "Animes"})
    admin.app.state.indexer.run_once()
    conn = connect(admin.app.state.settings.config_dir)
    client, token = cl.create_client(conn, "Papa", [sh.list_shares(conn)[0].id])
    api = TestClient(admin.app, follow_redirects=False)
    api.headers.update({"Authorization": f"Bearer {token}"})
    return type("H", (), dict(admin=admin, api=api, token=token, conn=conn, client=client))


def test_speedtest_liefert_die_angeforderte_menge(host):
    r = host.api.get("/api/speedtest", params={"size": 300_000})
    assert r.status_code == 200 and len(r.content) == 300_000
    assert r.headers["content-length"] == "300000" and r.headers["cache-control"] == "no-store"
    assert r.headers["content-type"] == "application/octet-stream"
    assert len(host.api.get("/api/speedtest").content) == host_api.SPEEDTEST_DEFAULT


def test_speedtest_ist_begrenzt(host, monkeypatch):
    monkeypatch.setattr(host_api, "SPEEDTEST_MAX", 1_000_000)
    assert len(host.api.get("/api/speedtest", params={"size": 999_999_999}).content) == 1_000_000
    assert len(host.api.get("/api/speedtest", params={"size": 0}).content) == 1
    assert len(host.api.get("/api/speedtest", params={"size": -5}).content) == 1


def test_speedtest_daten_sind_nicht_nur_nullen(host):
    data = host.api.get("/api/speedtest", params={"size": 4096}).content
    assert len(set(data)) > 100


def test_speedtest_braucht_gueltigen_token(host):
    anon = TestClient(host.admin.app, follow_redirects=False)
    assert anon.get("/api/speedtest").status_code == 401
    assert anon.get("/api/speedtest", headers={"Authorization": "Bearer tms_falsch"}).status_code == 401
    cl.revoke_token(host.conn, host.client.id)
    assert host.api.get("/api/speedtest").status_code == 401


def test_client_rolle_hat_keinen_speedtest(make_client):
    assert make_client("client").get("/api/speedtest").status_code == 404


# --- Client gegen einen laufenden Host ------------------------------------------------------

@pytest.fixture
def live_host(tmp_path: Path):
    data = tmp_path / "hdata"
    files = {"Serien/gross.mkv": os.urandom(8 * MIB), "Serien/klein.nfo": b"klein"}
    for rel, content in files.items():
        f = data / "Animes" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(content)
        os.utime(f, (time.time() - 3600,) * 2)
    settings = Settings(role="host", config_dir=tmp_path / "hcfg", data_dir=data, admin_password="x",
                        watch_changes=False, scan_interval_hours=0)
    app = create_app(settings)
    conn = connect(settings.config_dir)
    share = sh.add_share(conn, data, "Animes", "Animes")
    client, token = cl.create_client(conn, "Papa", [share.id])
    app.state.indexer.run_once()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield type("Live", (), dict(url=f"http://127.0.0.1:{port}", port=port, token=token, share_id=share.id, data=data, app=app, files=files))
    server.should_exit = True
    thread.join(10)


@pytest.fixture
def web(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    return c


def test_seite_braucht_login_und_host(make_client):
    c = make_client("client")
    assert c.post("/settings/speedtest").headers["location"] == "/login"
    c.post("/login", data={"password": PASSWORD})
    c.post("/settings/speedtest")
    assert "noch kein Host eingetragen" in c.get("/settings").text


def test_speedtest_ueber_die_oberflaeche(web, live_host):
    web.post("/settings/connection", data={"url": live_host.url, "token": live_host.token})
    r = web.post("/settings/speedtest")
    assert r.status_code == 303 and r.headers["location"] == "/settings#speedtest"
    page = web.get("/settings").text
    assert "Geschwindigkeitstest fertig" in page
    assert "Weg:" in page and "MB/s" in page and "Datei:" in page and "Serien/gross.mkv" in page
    assert "erste Antwort nach" in page and "Gemessen am" in page and "Mbit/s" in page
    assert "Geschwindigkeitstest fertig" not in web.get("/settings").text  # Hinweis nur einmal; Ergebnis bleibt
    assert "Weg:" in web.get("/settings").text


def test_speedtest_ueber_den_proxy(web, live_host):
    proxy = Socks5Proxy({"media-sync-host:8088": ("127.0.0.1", live_host.port)})
    try:
        web.post("/settings/connection", data={"url": "http://media-sync-host:8088", "token": live_host.token, "proxy": proxy.url})
        before = len(proxy.requests)
        web.post("/settings/speedtest")
        assert len(proxy.requests) > before and all(r[1] == "media-sync-host" for r in proxy.requests)
        assert "Weg:" in web.get("/settings").text
    finally:
        proxy.stop()


def test_datei_test_nutzt_zufaellige_stellen(web, live_host, monkeypatch):
    monkeypatch.setattr(sp, "TEST_BYTES", 2 * MIB)  # kleiner als die Datei (8 MB), sonst gibt es nur eine Stelle
    web.post("/settings/connection", data={"url": live_host.url, "token": live_host.token})
    seen = []
    real = HostClient.open_file

    def spy(self, share_id, path, headers=None):
        seen.append(headers["Range"])
        return real(self, share_id, path, headers)

    HostClient.open_file = spy
    try:
        for _ in range(6):
            web.post("/settings/speedtest")
    finally:
        HostClient.open_file = real
    assert len(set(seen)) > 1  # nicht immer vom Anfang der Datei (Zwischenspeicher würde das Ergebnis verfälschen)
    for rng in seen:
        start, end = (int(x) for x in rng.removeprefix("bytes=").split("-"))
        assert 0 <= start < end < 8 * MIB and end - start + 1 == 2 * MIB


def test_ohne_grosse_datei(web, live_host):
    (live_host.data / "Animes" / "Serien" / "gross.mkv").unlink()
    live_host.app.state.indexer.run_once()
    web.post("/settings/connection", data={"url": live_host.url, "token": live_host.token})
    web.post("/settings/speedtest")
    page = web.get("/settings").text
    assert "Weg:" in page and "mindestens 4 MB" in page and "Datei:" not in page


def test_alter_host_ohne_speedtest(web):
    def respond(request):
        if request.url.path == "/api/speedtest":
            return httpx.Response(404, json={"detail": "Not Found"})
        if request.url.path == "/api/health":
            return httpx.Response(200, json={"status": "ok", "role": "host", "version": "0.0.5"})
        if request.url.path == "/api/me":
            return httpx.Response(200, json={"client": "x", "shares": []})
        return httpx.Response(200, json={"shares": [], "scanning": False})

    web.app.state.http_transport = httpx.MockTransport(respond)
    web.post("/settings/connection", data={"url": "host:8088", "token": "tms_x"})
    web.post("/settings/speedtest")
    page = web.get("/settings").text
    assert "noch nicht" in page and "aktualisieren" in page


def test_falscher_token_beim_speedtest(web, live_host):
    web.post("/settings/connection", data={"url": live_host.url, "token": live_host.token})
    web.app.state.http_transport = httpx.MockTransport(lambda r: httpx.Response(401, json={"detail": "x"}))
    web.post("/settings/speedtest")
    assert "lehnt den Token ab" in web.get("/settings").text


def test_verbindungsfehler_beim_speedtest(web, live_host):
    web.post("/settings/connection", data={"url": live_host.url, "token": live_host.token})

    def boom(request):
        raise httpx.ConnectError("[Errno 111] Connection refused")

    web.app.state.http_transport = httpx.MockTransport(boom)
    web.post("/settings/speedtest")
    assert "abgelehnt" in web.get("/settings").text


def test_ergebnis_wird_nicht_ohne_host_angezeigt(web):
    assert "Geschwindigkeitstest" not in web.get("/settings").text  # erst mit eingetragenem Host


# --- Mehrere gleichzeitige Verbindungen -----------------------------------------------------

def mk(rate):
    return sp.Measurement("x", 10 * MIB, 10 * MIB / (rate * MIB), 0.1, rate_mb_s=rate)


def test_erklaerung_parallel_lohnt_sich():
    hints = sp.interpret(mk(3.0), None, mk(9.0))
    assert any("Mehrere Verbindungen gleichzeitig sind deutlich schneller (9,0 statt 3,0 MB/s)" in h for h in hints)
    assert any("gleichzeitige Downloads" in h for h in hints)


def test_erklaerung_parallel_bringt_nichts():
    hints = sp.interpret(mk(3.0), None, mk(3.4))
    assert any("kaum mehr (3,4 statt 3,0 MB/s)" in h and "ausgelastet" in h for h in hints)
    assert not any("deutlich schneller" in h for h in hints)


def test_erklaerung_ohne_parallelmessung_wie_vorher():
    assert not any("Verbindungen" in h for h in sp.interpret(mk(3.0), mk(2.9)))


def fake_speedhost(on_request=None, fail_after=None):
    sent = {"count": 0}

    def respond(request):
        sent["count"] += 1
        if on_request:
            on_request()
        if request.url.path != "/api/speedtest":
            return httpx.Response(404, json={"detail": "x"})
        size = int(request.url.params["size"])
        return httpx.Response(200, content=b"x" * size)

    return httpx.MockTransport(respond), sent


CONN = Connection(1, "http://h:8088", "tms_x", "", None, None, None)


def test_die_verbindungen_laufen_wirklich_gleichzeitig():
    barrier = threading.Barrier(4, timeout=5)  # jede Anfrage wartet, bis alle vier da sind
    transport, sent = fake_speedhost(on_request=barrier.wait)
    with HostClient(CONN, transport) as host:
        m = sp.measure_parallel(host, streams=4, size=1 * MIB)
    assert sent["count"] == 4 and m.bytes == 4 * MIB
    assert m.name == "4 Verbindungen" and m.mb_per_s > 0


def test_parallel_addiert_die_mengen():
    transport, _ = fake_speedhost()
    with HostClient(CONN, transport) as host:
        m = sp.measure_parallel(host, streams=3, size=2 * MIB)
    assert m.bytes == 6 * MIB


def test_parallel_teilweise_fehler_zaehlt_nur_erfolge():
    calls = {"n": 0}

    def respond(request):
        calls["n"] += 1
        if calls["n"] % 2 == 0:
            raise httpx.ConnectError("[Errno 111] Connection refused")
        return httpx.Response(200, content=b"x" * MIB)

    with HostClient(CONN, httpx.MockTransport(respond)) as host:
        m = sp.measure_parallel(host, streams=4, size=MIB)
    assert m.bytes == 2 * MIB


def test_parallel_alle_fehlgeschlagen():
    def boom(request):
        raise httpx.ConnectError("[Errno 111] Connection refused")

    with HostClient(CONN, httpx.MockTransport(boom)) as host, pytest.raises(HostError, match="abgelehnt"):
        sp.measure_parallel(host, streams=3, size=MIB)


def test_oberflaeche_zeigt_die_parallelmessung(web, live_host):
    web.post("/settings/connection", data={"url": live_host.url, "token": live_host.token})
    web.post("/settings/speedtest")
    page = web.get("/settings").text
    assert "Weg mit 4 Verbindungen:" in page and "alle zusammen" in page
    assert ("Mehrere Verbindungen" in page)  # eine der beiden Erklärungen


def test_ergebnis_enthaelt_die_anzahl_der_verbindungen(web, live_host):
    web.post("/settings/connection", data={"url": live_host.url, "token": live_host.token})
    web.post("/settings/speedtest")
    stored = json.loads(get_setting(connect(web.app.state.settings.config_dir), "speedtest_last"))
    assert stored["streams"] == 4 and stored["parallel"]["bytes"] > 0
