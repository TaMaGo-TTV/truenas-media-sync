"""ROLE=both: Host und Client in einem Container, Oberfläche umschaltbar."""

import os
import re
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.combined import MODE_COOKIE, read_mode
from app.config import Settings, load_settings
from app.db import connect
from app.host import clients as cl
from app.host import shares as sh
from app.main import create_app
from tests.conftest import PASSWORD

PUBLIC = "203.0.113.9"


def make(tmp_path: Path, **kw) -> tuple:
    data, target = tmp_path / "data", tmp_path / "target"
    (data / "Animes").mkdir(parents=True, exist_ok=True)
    settings = Settings(role="both", config_dir=tmp_path / "cfg", data_dir=data, target_dir=target,
                        admin_password=PASSWORD, watch_changes=False, scan_interval_hours=0, **kw)
    app = create_app(settings)
    target.mkdir(exist_ok=True)  # im Betrieb legt das eingebundene Volume den Ordner an
    return app, settings


@pytest.fixture
def both(tmp_path):
    app, settings = make(tmp_path)
    c = TestClient(app, follow_redirects=False)
    assert c.post("/login", data={"password": PASSWORD}).status_code == 303
    return type("B", (), dict(app=app, c=c, settings=settings, tmp=tmp_path))


# --- Einstellungen ---------------------------------------------------------------------------------------------------

def test_rolle_both_wird_gelesen(monkeypatch):
    monkeypatch.setenv("ROLE", " Both ")
    monkeypatch.setenv("TARGET_DIR", "/mnt/ziel")
    s = load_settings()
    assert s.role == "both" and s.target_dir == Path("/mnt/ziel") and s.combined is False


def test_ziel_hat_einen_standard(monkeypatch):
    monkeypatch.setenv("ROLE", "both")
    monkeypatch.delenv("TARGET_DIR", raising=False)
    assert load_settings().target_dir == Path("/target")


def test_andere_rollen_bleiben_wie_sie_waren(make_client):
    host = make_client("host")
    assert host.app.state.settings.combined is False and not hasattr(host.app.state, "host_app")
    host.post("/login", data={"password": PASSWORD})
    assert "wechseln" not in host.get("/").text  # kein Umschalter, wenn es nur eine Rolle gibt


# --- Weiche ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cookie,expected", [
    (None, "host"), (f"{MODE_COOKIE}=client", "client"), (f"{MODE_COOKIE}=host", "host"),
    (f"{MODE_COOKIE}=quatsch", "host"), (f"x=1; {MODE_COOKIE}=client; y=2", "client"), ("kaputt;;==", "host"), ("", "host"),
])
def test_gewaehlte_oberflaeche_aus_dem_cookie(cookie, expected):
    headers = [(b"cookie", cookie.encode())] if cookie is not None else []
    assert read_mode({"headers": headers}) == expected


def test_standard_ist_der_host(both):
    page = both.c.get("/").text
    assert "Freigaben" in page and "Zu Client" in page and "Durchsuchen" not in page


def test_umschalten_zwischen_host_und_client(both):
    r = both.c.post("/switch/client")
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert f"{MODE_COOKIE}=client" in r.headers["set-cookie"] and "HttpOnly" in r.headers["set-cookie"]
    page = both.c.get("/").text
    assert "Durchsuchen" in page and "Zu Host" in page and "Freigaben" not in page
    both.c.post("/switch/host")
    assert "Freigaben" in both.c.get("/").text


def test_jede_seite_gehoert_zur_gewaehlten_rolle(both):
    assert both.c.get("/clients").status_code == 200 and both.c.get("/browse").status_code == 404
    both.c.post("/switch/client")
    assert both.c.get("/browse").status_code == 200 and both.c.get("/clients").status_code == 404
    both.c.cookies.clear()
    both.c.post("/login", data={"password": PASSWORD})
    assert both.c.get("/clients").status_code == 200  # ohne Cookie: wieder Host


def test_einstellungen_sind_je_rolle_die_richtigen(both):
    assert "Bandbreite" in both.c.get("/settings").text
    both.c.post("/switch/client")
    page = both.c.get("/settings").text
    assert "Verbindung zum Host" in page and "Bandbreite" not in page


def test_eine_anmeldung_fuer_beide(both):
    both.c.post("/switch/client")
    assert both.c.get("/").status_code == 200  # nicht erneut anmelden
    both.c.post("/logout")
    assert both.c.get("/").status_code == 303
    both.c.post("/switch/host")
    assert both.c.get("/").status_code == 303


def test_falsches_passwort_zaehlt_fuer_beide_zusammen(both):
    """Wer abwechselnd bei Host- und Client-Anmeldung rät, hat zusammen nur so viele Versuche wie bei einer."""
    attacker = TestClient(both.app, follow_redirects=False)
    codes = []
    for i in range(10):
        attacker.cookies.set(MODE_COOKIE, "client" if i % 2 else "host")
        codes.append(attacker.post("/login", data={"password": "falsch"}).status_code)
    limit = both.app.state.host_app.state.login_limiter.max_failures
    assert 429 not in codes[:limit] and codes[limit] == 429 and set(codes[limit:]) == {429}
    assert both.app.state.client_app.state.login_limiter is both.app.state.host_app.state.login_limiter


@pytest.mark.parametrize("method,path,status", [("get", "/switch/client", 405), ("put", "/switch/client", 405),
                                                 ("post", "/switch/unsinn", 404), ("post", "/switch/", 404),
                                                 ("post", "/switch/client/x", 404)])
def test_umschalter_nimmt_nur_post_und_bekannte_ziele(both, method, path, status):
    assert getattr(both.c, method)(path).status_code == status


def test_umschalter_ist_aus_dem_internet_nicht_da(both):
    r = both.c.post("/switch/client", headers={"X-Forwarded-For": PUBLIC})
    assert r.status_code == 404 and "set-cookie" not in r.headers


# --- Schnittstelle bleibt die des Hosts ----------------------------------------------------------------------------------

def test_schnittstelle_ist_immer_die_des_hosts(both):
    for mode in ("host", "client"):
        both.c.post(f"/switch/{mode}")
        r = both.c.get("/api/health")
        assert r.status_code == 200 and r.json()["role"] == "host"  # so erkennt ein anderer Client einen Host


def test_schnittstelle_funktioniert_aus_dem_internet_mit_token(both):
    conn = connect(both.settings.config_dir)
    share = sh.add_share(conn, both.settings.data_dir, "Animes", "Animes")
    _, token = cl.create_client(conn, "Papa", [share.id])
    both.c.post("/switch/client")  # auch wenn die Oberfläche gerade der Client ist
    r = both.c.get("/api/me", headers={"Authorization": f"Bearer {token}", "X-Forwarded-For": PUBLIC})
    assert r.status_code == 200 and r.json()["client"] == "Papa"
    assert both.c.get("/login", headers={"X-Forwarded-For": PUBLIC}).status_code == 404


def test_beide_teil_apps_teilen_konfiguration_und_datenbank(both):
    host, client = both.app.state.host_app, both.app.state.client_app
    assert host.state.settings.config_dir == client.state.settings.config_dir == both.settings.config_dir
    assert host.state.settings.data_dir == both.settings.data_dir
    assert client.state.settings.data_dir == both.settings.target_dir  # der Client schreibt NICHT nach /data
    assert hasattr(host.state, "indexer") and hasattr(client.state, "sync_engine")
    assert not hasattr(host.state, "sync_engine") and not hasattr(client.state, "indexer")


def test_client_zeigt_sein_ziel_nicht_die_host_daten(both):
    both.c.post("/switch/client")
    page = both.c.get("/").text
    assert str(both.settings.target_dir) in page and str(both.settings.data_dir) not in page
    both.c.post("/switch/host")
    assert str(both.settings.data_dir) in both.c.get("/").text


def test_der_client_teil_schreibt_nur_ins_ziel(both):
    engine = both.app.state.client_app.state.sync_engine
    assert Path(engine.data_dir) == both.settings.target_dir != both.settings.data_dir


# --- Start und Beenden -------------------------------------------------------------------------------------------------

def test_beide_dienste_starten_und_stoppen_mit_der_app(tmp_path):
    app, _ = make(tmp_path)
    events = []
    for name in ("host_app", "client_app"):
        sub = getattr(app.state, name)
        original = sub.router.lifespan_context

        def wrapped(a, name=name, original=original):
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def cm():
                events.append(f"{name} start")
                async with original(a):
                    yield
                events.append(f"{name} ende")
            return cm()

        sub.router.lifespan_context = wrapped
    with TestClient(app):
        assert events == ["host_app start", "client_app start"]
    assert events[2:] == ["client_app ende", "host_app ende"]


# --- Echter Durchlauf: ein Container ist Host und Client zugleich ---------------------------------------------------------

@pytest.fixture
def live(tmp_path):
    app, settings = make(tmp_path)
    content = os.urandom(300_000)
    f = settings.data_dir / "Animes" / "Serie" / "e01.mkv"
    f.parent.mkdir(parents=True)
    f.write_bytes(content)
    os.utime(f, (time.time() - 3600,) * 2)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield type("L", (), dict(url=f"http://127.0.0.1:{port}", app=app, settings=settings, content=content))
    server.should_exit = True
    thread.join(10)


def test_ein_container_gibt_frei_und_laedt_sich_selbst(live):
    http = httpx.Client(base_url=live.url, follow_redirects=False, timeout=30)
    assert http.post("/login", data={"password": PASSWORD}).status_code == 303

    # Als Host: Freigabe anlegen, scannen, Client mit Token anlegen
    assert http.post("/shares", data={"name": "Animes", "path": "Animes"}).status_code == 303
    live.app.state.host_app.state.indexer.run_once()
    page = http.post("/clients", data={"name": "Testclient", "share_ids": "1"}).text
    token = re.search(r"tms_[A-Za-z0-9_\-]+", page).group(0)

    # Als Client: mit dem eigenen Host verbinden, Ordner wählen, laden
    assert http.post("/switch/client").status_code == 303
    r = http.post("/settings/connection", data={"url": live.url, "token": token})
    assert r.status_code == 303
    assert "Verbindung" in http.get("/settings").text
    r = http.post("/browse/toggle", data={"share_id": "1", "share_name": "Animes", "path": "Serie", "back": "/browse"})
    assert r.status_code == 303
    engine = live.app.state.client_app.state.sync_engine
    engine.min_free_bytes = 0
    engine.run_once()

    target = live.settings.target_dir / "Animes" / "Serie" / "e01.mkv"
    assert target.read_bytes() == live.content
    # Die Host-Daten wurden nicht angefasst, nichts landete im Freigabe-Ordner
    assert [p.name for p in (live.settings.data_dir / "Animes").rglob("*") if p.is_file()] == ["e01.mkv"]
    http.post("/switch/host")
    page = http.get(f"/clients/1").text
    assert "Testclient" in page and "Noch nie verbunden" not in page  # der Host hat die Anfragen des Clients gesehen


def test_bandbreitenlimit_gilt_auch_fuer_den_eigenen_client(live, monkeypatch):
    """Das Limit des Hosts bremst auch den Client im selben Container (so lässt es sich ohne zweiten Server testen)."""
    from app.host import bandwidth as bw

    delays = []

    async def fake_sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr(bw.anyio, "sleep", fake_sleep)
    http = httpx.Client(base_url=live.url, follow_redirects=False, timeout=30)
    http.post("/login", data={"password": PASSWORD})
    http.post("/shares", data={"name": "Animes", "path": "Animes"})
    live.app.state.host_app.state.indexer.run_once()
    token = re.search(r"tms_[A-Za-z0-9_\-]+", http.post("/clients", data={"name": "T", "share_ids": "1"}).text).group(0)
    http.post("/settings/bandwidth", data={"limit": "0,5"})
    http.post("/switch/client")
    http.post("/settings/connection", data={"url": live.url, "token": token})
    http.post("/browse/toggle", data={"share_id": "1", "share_name": "Animes", "path": "Serie", "back": "/browse"})
    engine = live.app.state.client_app.state.sync_engine
    engine.min_free_bytes = 0
    engine.run_once()
    assert (live.settings.target_dir / "Animes" / "Serie" / "e01.mkv").read_bytes() == live.content
    assert delays and max(delays) > 0.3  # 300 kB bei 0,5 MB/s


def test_fehlendes_ziel_wird_nicht_stillschweigend_im_container_angelegt(tmp_path):
    """Vergisst man das Volume für /target, muss der Client das melden, statt ins Container-Innere zu schreiben."""
    text = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
    assert "/target" not in text  # sonst gäbe es den Ordner immer und die Prüfung griffe nie
    app, settings = make(tmp_path)
    settings.target_dir.rmdir()
    from app.client.sync import SyncError, resolve_target
    with pytest.raises(SyncError, match=f"Volume nach {settings.target_dir}"):
        resolve_target(app.state.client_app.state.settings.data_dir, "")


# --- Vorlage für den Testbetrieb ---------------------------------------------------------------------------------------

def test_stack_vorlage_fuer_den_testbetrieb():
    import yaml

    path = Path(__file__).resolve().parents[1] / "docs" / "test" / "stack-testbetrieb.yml"
    service = yaml.safe_load(path.read_text())["services"]["media-sync-test"]
    assert service["environment"]["ROLE"] == "both"
    assert service["container_name"] == "media-sync-test"  # nicht der Name des echten Hosts
    assert service["ports"] == ["8099:8000"]  # nicht der Port des echten Hosts (8088)
    mounts = {v.rsplit(":", 2)[-2] if v.endswith(":ro") else v.rsplit(":", 1)[-1]: v for v in service["volumes"]}
    assert "/data/Test" in mounts and mounts["/data/Test"].endswith(":ro")  # Quelle nur lesend
    assert "/config" in mounts and "/target" in mounts and not mounts["/target"].endswith(":ro")
    assert "media-sync-host" not in path.read_text().replace("echte Host (media-sync-host)", "")
