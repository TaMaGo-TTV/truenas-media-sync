import os
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from app.client import connection as cm
from app.client import syncstore as store
from app.client.connection import SettingsError, describe_error, normalize_proxy
from app.config import Settings, load_settings
from app.db import connect
from app.host import clients as cl
from app.host import shares as sh
from app.main import create_app
from tests.conftest import PASSWORD
from tests.socks import Socks5Proxy

CONTENT = {"Serien/A/e01.mkv": os.urandom(300_000), "Serien/A/e02.mkv": b"zwei", "readme.txt": b"hi"}


# --- Proxy-Adresse prüfen --------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("", None), ("   ", None), (None, None),
    ("socks5://tailscale:1055", "socks5://tailscale:1055"),
    ("tailscale:1055", "socks5://tailscale:1055"),
    ("  SOCKS5://media-sync-client-tailscale:1055/  ", "socks5://media-sync-client-tailscale:1055"),
    ("socks5h://100.64.0.7:1055", "socks5h://100.64.0.7:1055"),
    ("http://proxy:3128", "http://proxy:3128"),
    ("socks5://tailscale", "socks5://tailscale"),
    ("socks5://[fd7a::1]:1055", "socks5://[fd7a::1]:1055"),
])
def test_proxy_wird_bereinigt(raw, expected):
    assert normalize_proxy(raw) == expected


@pytest.mark.parametrize("raw,message", [
    ("ftp://x:1", "socks5://"), ("socks5://", "Rechnername"), ("socks5://nutzer:pw@host:1", "Zugangsdaten"),
    ("socks5://host:99999", "ungültig"), ("socks5://host:abc", "ungültig"),
])
def test_ungueltiger_proxy(raw, message):
    with pytest.raises(SettingsError, match=message):
        normalize_proxy(raw)


def test_proxy_speichern_aendern_und_loeschen(tmp_path):
    db = connect(tmp_path / "cfg")
    saved = cm.save_connection(db, "host:8088", "tms_x", "tailscale:1055")
    assert saved.proxy == "socks5://tailscale:1055"
    kept = cm.save_connection(db, "host:8088", "", "socks5://tailscale:1055")
    assert kept.token == "tms_x" and kept.proxy == "socks5://tailscale:1055"
    cleared = cm.save_connection(db, "host:8088", "", "")
    assert cleared.proxy is None and cleared.token == "tms_x"
    with pytest.raises(SettingsError):
        cm.save_connection(db, "host:8088", "", "ftp://x")
    assert cm.get_connection(db).proxy is None  # nichts halb gespeichert


def test_alte_datenbank_bekommt_die_proxy_spalte(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    old = sqlite3.connect(cfg / "app.db")
    old.executescript("""
        CREATE TABLE host_connections (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL, token TEXT NOT NULL,
          updated_at TEXT NOT NULL DEFAULT (datetime('now')), tested_at TEXT, test_ok INTEGER, test_message TEXT, test_info TEXT);
        INSERT INTO host_connections (url, token) VALUES ('http://alt:8088', 'tms_alt');
    """)
    old.commit()
    old.close()
    connection = cm.get_connection(connect(cfg))
    assert (connection.url, connection.token, connection.proxy) == ("http://alt:8088", "tms_alt", None)


# --- Fehlertexte -------------------------------------------------------------------------

def test_fehlertexte_mit_proxy():
    proxy = "socks5://tailscale:1055"
    assert "Proxy" in describe_error(httpx.ProxyError("Host unreachable"), proxy) and "erreichen" in describe_error(httpx.ProxyError("x"), proxy)
    general = describe_error(httpx.ProxyError("Proxy Server could not connect: General SOCKS server failure."), proxy, "http://100.1.2.3:8088")
    assert "General SOCKS server failure" in general and "VPN-Adresse des Hosts samt Port" in general
    assert "Tailscale-Container beim Host" in general and "Zugriffsregeln" in general
    assert "fehlt der Port" not in general  # Port ist angegeben
    refused = describe_error(httpx.ConnectError("[Errno 111] Connection refused"), proxy)
    assert "Proxy" in refused and "nicht erreichbar" in refused and "Tailscale" in refused
    # ohne Proxy bleibt es bei den bisherigen Texten
    assert "abgelehnt" in describe_error(httpx.ConnectError("[Errno 111] Connection refused"))
    assert "Zeitüberschreitung" not in describe_error(httpx.ReadTimeout("x"), proxy)


# --- Echter Host hinter einem Proxy --------------------------------------------------------

@pytest.fixture
def live_host(tmp_path: Path):
    data = tmp_path / "hdata"
    for rel, content in CONTENT.items():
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
    yield type("Live", (), dict(port=port, direct=f"http://127.0.0.1:{port}", token=token, share_id=share.id))
    server.should_exit = True
    thread.join(10)


@pytest.fixture
def vpn(live_host):
    """Ein Proxy, hinter dem der Host unter dem VPN-Namen „media-sync-host:8088“ erreichbar ist."""
    proxy = Socks5Proxy({"media-sync-host:8088": ("127.0.0.1", live_host.port)})
    yield proxy
    proxy.stop()


VPN_URL = "http://media-sync-host:8088"


def test_verbindungstest_ueber_den_proxy(vpn, live_host):
    result = cm.run_test(VPN_URL, live_host.token, proxy=vpn.url)
    assert result.ok and "Papa" in result.message
    assert result.info["shares"][0]["name"] == "Animes"
    assert vpn.requests and all(r == (3, "media-sync-host", 8088) for r in vpn.requests)  # Name geht an den Proxy


def test_ohne_proxy_ist_der_vpn_name_nicht_erreichbar(live_host):
    result = cm.run_test(VPN_URL, live_host.token)
    assert not result.ok


def test_proxy_kennt_den_namen_nicht(vpn, live_host):
    result = cm.run_test("http://gibt-es-nicht:8088", live_host.token, proxy=vpn.url)
    assert not result.ok and "Proxy" in result.message and "nicht erreichen" in result.message


@pytest.mark.parametrize("url,default", [("http://media-sync-host", 80), ("https://media-sync-host", 443)])
def test_fehlender_port_wird_im_fehler_genannt(vpn, live_host, url, default):
    """Genau der Fall aus der Praxis: Adresse ohne Port, der Host hört nur auf 8088."""
    result = cm.run_test(url, live_host.token, proxy=vpn.url)
    assert not result.ok
    assert "fehlt der Port" in result.message and f"Port {default}" in result.message and ":8088" in result.message
    assert vpn.requests[-1][2] == default  # der Proxy wurde wirklich nach Port 80/443 gefragt


def test_mit_port_kein_hinweis_auf_fehlenden_port(vpn, live_host):
    result = cm.run_test("http://gibt-es-nicht:8088", live_host.token, proxy=vpn.url)
    assert not result.ok and "fehlt der Port" not in result.message


def test_fehlender_port_auch_beim_durchsuchen(web, vpn, live_host):
    web.post("/settings/connection", data={"url": "http://media-sync-host", "token": live_host.token, "proxy": vpn.url})
    page = web.get("/browse").text
    assert "fehlt der Port" in page


def test_proxy_nicht_erreichbar(live_host):
    proxy = Socks5Proxy()
    url = proxy.url
    proxy.stop()  # Port ist jetzt zu
    result = cm.run_test(VPN_URL, live_host.token, proxy=url)
    assert not result.ok and "Proxy" in result.message and "nicht erreichbar" in result.message


def test_falscher_token_ueber_den_proxy(vpn, live_host):
    result = cm.run_test(VPN_URL, "tms_falsch", proxy=vpn.url)
    assert not result.ok and "lehnt den Token ab" in result.message


# --- Oberfläche und Sync über den Proxy ------------------------------------------------------

@pytest.fixture
def web(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    c.app.state.sync_engine.min_free_bytes = 0
    c.app.state.sync_engine.retry_delays = (0, 0, 0)
    return c


def test_einrichten_mit_proxy(web, vpn, live_host):
    r = web.post("/settings/connection", data={"url": VPN_URL, "token": live_host.token, "proxy": vpn.url})
    assert r.status_code == 303
    page = web.get("/settings").text
    assert "Verbunden" in page and "über Proxy" in page and vpn.url in page
    assert f'value="{vpn.url}"' in page and "Animes" in page
    assert "Verbunden" in web.get("/").text and "über Proxy" in web.get("/").text


def test_nur_testen_nutzt_den_gespeicherten_proxy(web, vpn, live_host):
    web.post("/settings/connection", data={"url": VPN_URL, "token": live_host.token, "proxy": vpn.url})
    before = len(vpn.requests)
    web.post("/settings/connection/test")
    assert len(vpn.requests) > before
    assert "Verbindungstest erfolgreich" in web.get("/settings").text


def test_proxy_wieder_entfernen(web, vpn, live_host):
    web.post("/settings/connection", data={"url": VPN_URL, "token": live_host.token, "proxy": vpn.url})
    web.post("/settings/connection", data={"url": live_host.direct, "token": "", "proxy": ""})
    page = web.get("/settings").text
    assert "über Proxy" not in page and "Verbunden" in page
    assert cm.get_connection(connect(web.app.state.settings.config_dir)).proxy is None


@pytest.mark.parametrize("proxy,message", [("ftp://x:1", "socks5://"), ("socks5://u:p@h:1", "Zugangsdaten")])
def test_ungueltiger_proxy_in_den_einstellungen(web, live_host, proxy, message):
    r = web.post("/settings/connection", data={"url": live_host.direct, "token": live_host.token, "proxy": proxy})
    assert r.status_code == 400 and message in r.text and f'value="{proxy}"' in r.text
    assert cm.get_connection(connect(web.app.state.settings.config_dir)) is None


def test_durchsuchen_und_vorschau_ueber_den_proxy(web, vpn, live_host):
    web.post("/settings/connection", data={"url": VPN_URL, "token": live_host.token, "proxy": vpn.url})
    assert "Animes" in web.get("/browse").text
    page = web.get("/browse", params={"share": live_host.share_id, "path": "Serien"}).text
    assert "A" in page
    web.post("/browse/toggle", data={"share_id": live_host.share_id, "share_name": "Animes", "path": "Serien", "back": "/browse"})
    assert "2 Dateien" in web.post("/rules/preview").text
    assert all(r[1] == "media-sync-host" for r in vpn.requests)


def test_sync_ueber_den_proxy_mit_abbruch_und_fortsetzen(web, vpn, live_host, tmp_path):
    web.post("/settings/connection", data={"url": VPN_URL, "token": live_host.token, "proxy": vpn.url})
    web.post("/browse/toggle", data={"share_id": live_host.share_id, "share_name": "Animes", "path": "Serien", "back": "/browse"})
    engine = web.app.state.sync_engine
    target = web.app.state.settings.data_dir / "Animes"

    real_add = engine._add_bytes

    def cancel_midway(count):
        real_add(count)
        if engine.status().current_done >= 100_000:
            engine.cancel()

    engine._add_bytes = cancel_midway
    engine.run_once()
    parts = list(target.rglob("*.part"))
    assert len(parts) == 1 and 100_000 <= parts[0].stat().st_size < 300_000

    engine._add_bytes = real_add
    engine.run_once()
    assert (target / "Serien/A/e01.mkv").read_bytes() == CONTENT["Serien/A/e01.mkv"]
    assert (target / "Serien/A/e02.mkv").read_bytes() == b"zwei"
    assert not (target / "readme.txt").exists() and not list(target.rglob("*.part"))
    assert store.last_run(connect(web.app.state.settings.config_dir))["status"] == "ok"
    assert vpn.requests and all(r[1] == "media-sync-host" for r in vpn.requests)


def test_ohne_proxy_geht_nichts_ueber_den_proxy(web, vpn, live_host):
    web.post("/settings/connection", data={"url": live_host.direct, "token": live_host.token, "proxy": ""})
    assert "Verbunden" in web.get("/settings").text
    assert vpn.requests == []


# --- Adresse des Hosts für Clients (PUBLIC_URL) -------------------------------------------------

def test_oeffentliche_adresse_beim_neuen_token(tmp_path):
    from fastapi.testclient import TestClient

    settings = Settings(role="host", config_dir=tmp_path / "cfg", data_dir=tmp_path, admin_password=PASSWORD,
                        watch_changes=False, scan_interval_hours=0, public_url="http://media-sync-host:8088")
    c = TestClient(create_app(settings), follow_redirects=False)
    c.post("/login", data={"password": PASSWORD})
    page = c.post("/clients", data={"name": "Papa"}).text
    assert "http://media-sync-host:8088" in page and "Adresse dieses Hosts für den Client" in page
    assert "testserver" not in page


def test_ohne_oeffentliche_adresse_mit_hinweis(make_client):
    c = make_client("host")
    c.post("/login", data={"password": PASSWORD})
    page = c.post("/clients", data={"name": "Papa"}).text
    assert "http://testserver" in page and "PUBLIC_URL" in page


def test_einstellung_public_url(monkeypatch):
    monkeypatch.setenv("ROLE", "host")
    assert load_settings().public_url is None
    monkeypatch.setenv("PUBLIC_URL", " http://media-sync-host:8088/ ")
    assert load_settings().public_url == "http://media-sync-host:8088"
    monkeypatch.setenv("PUBLIC_URL", "  ")
    assert load_settings().public_url is None
