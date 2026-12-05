import os
import re
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from app.client import connection as cm
from app.client import selection as sel_mod
from app.client import sync as sy
from app.client import syncstore as store
from app.config import Settings
from app.db import connect
from app.host import clients as cl
from app.host import shares as sh
from app.main import create_app
from tests.conftest import PASSWORD
from tests.fakehost import TOKEN, FakeHost, xxh

MTIME = 1_700_000_000_000_000_000


@pytest.fixture
def web(make_client, tmp_path):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    host = FakeHost()
    host.add("Serien/A/e01.mkv", b"x" * 3000, MTIME)
    host.add("Serien/A/e02.mkv", b"y" * 1000, MTIME)
    c.app.state.http_transport = host.transport()
    c.host = host
    c.db = connect(c.app.state.settings.config_dir)
    c.engine = c.app.state.sync_engine
    c.engine.retry_delays = (0, 0, 0)
    c.engine.min_free_bytes = 0
    return c


def connect_and_select(web):
    web.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    web.post("/browse/toggle", data={"share_id": 1, "share_name": "Animes", "path": "Serien", "back": "/browse"})


# --- Zugang -------------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("post", "/sync/start"), ("post", "/sync/cancel"), ("get", "/sync/progress"),
    ("get", "/activity"), ("post", "/settings/sync"),
])
def test_seiten_brauchen_login(make_client, method, path):
    r = getattr(make_client("client"), method)(path)
    assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_host_hat_diese_seiten_nicht(make_client):
    h = make_client("host")
    h.post("/login", data={"password": PASSWORD})
    page = h.get("/activity")  # der Host hat eine eigene Aktivität (Zugriffe), nicht die des Clients
    assert page.status_code == 200 and "Zugriffe" in page.text and "Letzte Läufe" not in page.text
    assert h.post("/sync/start").status_code == 404


def test_menue_hat_aktivitaet(web):
    page = web.get("/").text
    assert ">Aktivität<" in page and 'href="/activity"' in page


# --- Dashboard und Start ---------------------------------------------------------------

def test_knopf_je_nach_zustand(web):
    assert "Host einrichten" in web.get("/").text
    web.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    assert "Ordner auswählen" in web.get("/").text
    web.post("/browse/toggle", data={"share_id": 1, "share_name": "Animes", "path": "Serien", "back": "/browse"})
    page = web.get("/").text
    assert "Jetzt synchronisieren" in page and "Noch nie synchronisiert" in page


def test_start_ohne_host_und_ohne_auswahl(web):
    web.post("/sync/start")
    assert "noch kein Host eingetragen" in web.get("/").text
    web.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    web.post("/sync/start")
    assert "noch kein Ordner ausgewählt" in web.get("/").text
    assert web.db.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0] == 0


def test_sync_ueber_die_oberflaeche(web, tmp_path):
    connect_and_select(web)
    r = web.post("/sync/start")
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert "Sync gestartet" in web.get("/").text
    web.engine.wait(10)

    page = web.get("/").text
    assert "Alles aktuell" in page and "2 Dateien geladen" in page and "3,9 KB" in page
    target = web.app.state.settings.data_dir / "Animes" / "Serien" / "A" / "e01.mkv"
    assert target.read_bytes() == b"x" * 3000

    web.host.log.clear()
    web.post("/sync/start")
    web.engine.wait(10)
    assert web.host.file_requests() == [] and "0 Dateien geladen" in web.get("/").text


def test_zweiter_start_und_abbrechen(web):
    connect_and_select(web)
    web.engine._reserve("manuell")  # so tun, als läuft ein Sync
    assert "Sync abbrechen" in web.get("/").text and "Jetzt synchronisieren" not in web.get("/").text
    web.post("/sync/start")
    assert "läuft bereits ein Sync" in web.get("/").text
    web.post("/sync/cancel")
    assert "wird abgebrochen" in web.get("/").text
    assert "Wird abgebrochen" in web.get("/sync/progress").text
    web.engine._update(running=False)


def test_fortschrittskasten(web):
    idle = web.get("/sync/progress")
    assert idle.status_code == 200 and 'data-running="0"' in idle.text and "<html" not in idle.text
    web.engine._reserve("Zeitplan")
    web.engine._update(phase="plan", checked_files=1234)
    assert 'data-running="1"' in web.get("/sync/progress").text and "1.234 Dateien geprüft" in web.get("/sync/progress").text
    web.engine._update(phase="download", planned_files=10, planned_bytes=10_000, done_files=4, done_bytes=2_500,
                       current="Serien/A/e01.mkv", current_size=3000, current_done=500, speed=2000.0)
    page = web.get("/sync/progress").text
    assert "25 %" in page and "4 von 10 Dateien" in page and "Serien/A/e01.mkv" in page
    assert "2,0 KB/s" in page and "noch etwa 3 Sek." in page and 'aria-valuenow="25"' in page
    web.engine._update(running=False)


def test_ergebnis_mit_problemen(web):
    connect_and_select(web)
    web.host.statuses = {"Serien/A/e02.mkv": [404]}
    web.post("/sync/start")
    web.engine.wait(10)
    page = web.get("/").text
    assert "1 übersprungen" in page and "Alles aktuell" in page  # übersprungen ist kein Fehler
    web.host.corrupt = [True, True]
    web.db.execute("DELETE FROM local_files")
    web.db.commit()
    web.post("/sync/start")
    web.engine.wait(10)
    assert "Sync mit Fehlern beendet" in web.get("/").text and "fehlgeschlagen" in web.get("/").text


def test_fehlerhinweis_bei_falschem_token(web):
    connect_and_select(web)
    web.host.statuses = {"Serien/A/e01.mkv": [401]}
    web.post("/sync/start")
    web.engine.wait(10)
    assert "lehnt den Token ab" in web.get("/").text


# --- Aktivität -------------------------------------------------------------------------

def test_aktivitaet_leer(web):
    page = web.get("/activity").text
    assert "Noch nichts protokolliert" in page and "Noch kein Sync gelaufen" in page


def test_aktivitaet_protokoll_und_filter(web):
    connect_and_select(web)
    web.host.statuses = {"Serien/A/e02.mkv": [409]}
    web.post("/sync/start")
    web.engine.wait(10)

    alle = web.get("/activity").text
    assert "Geladen" in alle and "Serien/A/e01.mkv" in alle and "Übersprungen" in alle
    probleme = web.get("/activity", params={"view": "probleme"}).text
    assert "Übersprungen" in probleme and "Serien/A/e02.mkv" in probleme and "Serien/A/e01.mkv" not in probleme
    geladen = web.get("/activity", params={"view": "geladen"}).text
    assert "Serien/A/e01.mkv" in geladen and "Serien/A/e02.mkv" not in geladen
    assert "Serien/A/e01.mkv" in web.get("/activity", params={"view": "unsinn"}).text  # fällt auf „Alles“ zurück
    assert "Letzte Läufe" in alle and "1 Datei geladen" in alle


def test_aktivitaet_keine_probleme(web):
    connect_and_select(web)
    web.post("/sync/start")
    web.engine.wait(10)
    assert "Keine Probleme" in web.get("/activity", params={"view": "probleme"}).text


def test_aktivitaet_escaped_inhalte(web):
    store.add_event(web.db, 1, "error", "fehler", "<script>alert(1)</script>", "<img src=x onerror=alert(1)>")
    page = web.get("/activity").text
    assert "<script>alert(1)</script>" not in page and "<img src=x" not in page


def test_token_nicht_in_den_seiten(web):
    connect_and_select(web)
    web.post("/sync/start")
    web.engine.wait(10)
    for path in ("/", "/activity", "/settings", "/sync/progress"):
        assert TOKEN not in web.get(path).text


# --- Zeitplan und Ziel ------------------------------------------------------------------

def test_zeitplan_speichern_und_anzeigen(web):
    r = web.post("/settings/sync", data={"interval": "6", "subdir": "Medien"})
    assert r.status_code == 303
    page = web.get("/settings").text
    assert "gespeichert" in page and 'value="6" selected' in page and 'value="Medien"' in page
    assert str(web.app.state.settings.data_dir / "Medien") in page


def test_zeitplan_fehler(web):
    web.post("/settings/sync", data={"interval": "abc", "subdir": ""})
    assert "Zeitintervall ist ungültig" in web.get("/settings").text
    web.post("/settings/sync", data={"interval": "6", "subdir": "../draussen"})
    assert "Unterordner" in web.get("/settings").text
    assert sy.get_subdir(web.db) == "" and sy.get_interval_hours(web.db) == 0


def test_naechster_automatischer_sync_im_dashboard(web):
    connect_and_select(web)
    web.post("/settings/sync", data={"interval": "6", "subdir": ""})
    web.post("/sync/start")
    web.engine.wait(10)
    assert "Nächster automatischer Sync" in web.get("/").text


def test_ziel_und_freier_platz_im_dashboard(web):
    page = web.get("/").text
    assert str(web.app.state.settings.data_dir) in page and " frei" in page


# --- Echter Durchlauf gegen einen laufenden Host ----------------------------------------

@pytest.fixture
def live_host(tmp_path: Path):
    data = tmp_path / "hdata"
    big = os.urandom(8 * 1024 * 1024)
    files = {"Serien/A/gross.mkv": big, "Serien/A/klein.mkv": b"klein", "Serien/B/x.mkv": b"x" * 100, "readme.txt": b"hi"}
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
    yield type("Live", (), dict(url=f"http://127.0.0.1:{port}", token=token, share_id=share.id, data=data,
                                files=files, app=app))
    server.should_exit = True
    thread.join(10)


def test_echter_durchlauf_mit_abbruch_und_fortsetzen(make_client, live_host, tmp_path):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    c.post("/settings/connection", data={"url": live_host.url, "token": live_host.token})
    c.post("/browse/toggle", data={"share_id": live_host.share_id, "share_name": "Animes", "path": "Serien", "back": "/browse"})
    engine = c.app.state.sync_engine
    engine.min_free_bytes = 0
    target = c.app.state.settings.data_dir / "Animes"

    # Abbruch mitten in der großen Datei
    real_add = engine._add_bytes

    def cancel_after_one_mb(count):
        real_add(count)
        if engine.status().current_done >= 1_000_000:
            engine.cancel()

    engine._add_bytes = cancel_after_one_mb
    engine.run_once()
    assert store.last_run(c_db(c))["status"] == "abgebrochen"
    parts = list(target.rglob("*.part"))
    assert len(parts) == 1 and 1_000_000 <= parts[0].stat().st_size < 8 * 1024 * 1024

    # Fortsetzen
    engine._add_bytes = real_add
    engine.run_once()
    for rel in ("Serien/A/gross.mkv", "Serien/A/klein.mkv", "Serien/B/x.mkv"):
        assert (target / rel).read_bytes() == live_host.files[rel], rel
    assert not (target / "readme.txt").exists()  # nicht ausgewählt
    assert not list(target.rglob("*.part"))
    assert store.last_run(c_db(c))["status"] == "ok"
    assert xxh((target / "Serien/A/gross.mkv").read_bytes()) == xxh(live_host.files["Serien/A/gross.mkv"])

    # Zweiter Lauf: nichts mehr zu tun. Dann ändert sich eine Datei auf dem Host.
    engine.run_once()
    assert store.last_run(c_db(c))["planned_files"] == 0
    changed = live_host.data / "Animes" / "Serien/B/x.mkv"
    changed.write_bytes(b"jetzt anders und laenger")
    os.utime(changed, (time.time() - 1800,) * 2)
    live_host.app.state.indexer.run_once()
    engine.run_once()
    assert (target / "Serien/B/x.mkv").read_bytes() == b"jetzt anders und laenger"
    assert store.last_run(c_db(c))["downloaded_files"] == 1


def c_db(web):
    return connect(web.app.state.settings.config_dir)
