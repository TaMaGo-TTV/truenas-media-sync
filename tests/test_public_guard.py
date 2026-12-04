import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import netutil
from app.config import Settings, load_settings
from app.db import connect
from app.host import clients as cl
from app.host import shares as sh
from app.main import create_app
from tests.conftest import PASSWORD

PUBLIC = "203.0.113.9"  # Dokumentationsadresse, gilt als öffentlich


def req(headers=None, client=("testclient", 123)):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "headers": raw, "client": client, "method": "GET", "path": "/", "query_string": b""})


# --- Adressen --------------------------------------------------------------------------

@pytest.mark.parametrize("text,private", [
    ("192.168.178.20", True), ("10.1.2.3", True), ("172.16.5.5", True), ("127.0.0.1", True), ("::1", True),
    ("100.102.5.51", True), ("100.64.0.1", True), ("100.127.255.255", True),   # Tailscale
    ("fd7a:115c:a1e0::cf37:656b", True), ("fe80::1", True), ("169.254.1.1", True),
    ("::ffff:192.168.1.5", True), ("::ffff:203.0.113.9", False),
    ("203.0.113.9", False), ("8.8.8.8", False), ("100.128.0.1", False), ("100.63.255.255", False),
    ("2001:db8::1", False), ("2a0a:a54a:d3d6::1", False),
    # Test- und reservierte Bereiche sind NICHT „privat“ (Pythons is_private wäre hier True)
    ("198.18.0.1", False), ("192.0.0.1", False), ("0.0.0.0", False), ("240.0.0.1", False), ("192.0.2.1", False),
    ("172.32.0.1", False), ("172.15.255.255", False), ("192.169.0.1", False), ("11.0.0.1", False),
    ("", False), ("unknown", False), ("999.1.1.1", False), ("192.168.1", False),
])
def test_ist_privat(text, private):
    assert netutil.is_private_address(text) is private


def test_echte_adresse_ist_der_letzte_eintrag():
    assert netutil.client_ip(req({"X-Forwarded-For": PUBLIC})) == PUBLIC
    assert netutil.client_ip(req({"X-Forwarded-For": f"192.168.1.5, {PUBLIC}"})) == PUBLIC  # Fälschung zählt nicht
    assert netutil.client_ip(req({"X-Forwarded-For": f" {PUBLIC} "})) == PUBLIC


def test_ohne_proxy_gilt_die_direkte_adresse():
    assert netutil.client_ip(req(client=("192.168.178.5", 1))) == "192.168.178.5"
    assert netutil.client_ip(req(client=None)) == "unbekannt"


def test_proxy_ohne_forwarded_for_ist_nicht_die_adresse_des_proxys():
    """Sonst würden alle Anrufer als „Proxy-Adresse“ zählen und sich gegenseitig aussperren."""
    for header in ("X-Forwarded-Proto", "X-Real-IP", "X-Forwarded-Host", "Via", "Forwarded", "CF-Connecting-IP"):
        ip = netutil.client_ip(req({header: "x"}, client=("172.18.0.5", 1)))
        assert ip.startswith("unbekannt") and "172.18.0.5" not in ip, header


@pytest.mark.parametrize("headers,client,private", [
    ({}, ("192.168.178.20", 1), True),
    ({}, ("203.0.113.9", 1), False),
    ({}, ("testclient", 1), True),  # keine Netzwerkadresse
    ({}, None, True),
    ({"X-Forwarded-For": PUBLIC}, ("172.18.0.5", 1), False),
    ({"X-Forwarded-For": "192.168.178.20"}, ("172.18.0.5", 1), True),
    ({"X-Forwarded-For": f"192.168.178.20, {PUBLIC}"}, ("172.18.0.5", 1), False),
    ({"X-Forwarded-For": f"{PUBLIC}, 192.168.178.20"}, ("172.18.0.5", 1), True),
    ({"X-Forwarded-For": "unknown"}, ("172.18.0.5", 1), False),
    ({"X-Forwarded-Proto": "https"}, ("172.18.0.5", 1), False),  # Proxy ohne Adress-Header: lieber nein
    ({"X-Forwarded-For": "100.102.5.51"}, ("172.18.0.5", 1), True),
    ({"X-Forwarded-For": "[2001:db8::1]"}, ("172.18.0.5", 1), False),
])
def test_herkunft(headers, client, private):
    assert netutil.from_private_network(req(headers, client=client)) is private


# --- App -------------------------------------------------------------------------------

@pytest.fixture
def host(tmp_path: Path):
    data = tmp_path / "hdata"
    f = data / "Animes" / "Serie" / "e01.mkv"
    f.parent.mkdir(parents=True)
    f.write_bytes(bytes(range(256)) * 40)
    os.utime(f, (time.time() - 3600,) * 2)
    settings = Settings(role="host", config_dir=tmp_path / "cfg", data_dir=data, admin_password=PASSWORD,
                        watch_changes=False, scan_interval_hours=0)
    app = create_app(settings)
    conn = connect(settings.config_dir)
    share = sh.add_share(conn, data, "Animes", "Animes")
    client, token = cl.create_client(conn, "Papa", [share.id])
    app.state.indexer.run_once()
    api = TestClient(app, follow_redirects=False)
    return type("H", (), dict(app=app, api=api, token=token, share=share.id, settings=settings))


def via_proxy(ip, **extra):
    return {"X-Forwarded-For": ip, "X-Forwarded-Proto": "https", "X-Real-IP": ip, **extra}


@pytest.mark.parametrize("path", ["/", "/login", "/shares", "/clients", "/docs", "/openapi.json", "/redoc",
                                  "/static/app.css", "/shares/new", "/scan/progress", "/nicht-vorhanden"])
def test_oberflaeche_ist_aus_dem_internet_nicht_da(host, path):
    r = host.api.get(path, headers=via_proxy(PUBLIC))
    assert r.status_code == 404 and r.json() == {"detail": "Not Found"}
    assert "set-cookie" not in r.headers  # nicht einmal eine Sitzung wird angelegt


def test_anmelden_aus_dem_internet_ist_nicht_moeglich(host):
    r = host.api.post("/login", data={"password": PASSWORD}, headers=via_proxy(PUBLIC))
    assert r.status_code == 404 and "set-cookie" not in r.headers
    assert host.api.get("/shares").status_code == 303  # ohne Anmeldung (aus dem Heimnetz) wie bisher


@pytest.mark.parametrize("method,path", [("post", "/scan/start"), ("post", "/clients"), ("post", "/shares"),
                                         ("post", "/clients/1/token"), ("post", "/logout")])
def test_schreibende_seiten_aus_dem_internet_ebenfalls_nicht(host, method, path):
    assert getattr(host.api, method)(path, headers=via_proxy(PUBLIC)).status_code == 404


def test_aus_dem_heimnetz_und_vpn_funktioniert_alles(host):
    for ip in ("192.168.178.20", "100.102.5.51", "fd7a:115c:a1e0::1"):
        assert host.api.get("/login", headers=via_proxy(ip)).status_code == 200, ip
    assert host.api.get("/login").status_code == 200  # direkt, ohne Proxy


def test_gefaelschter_header_hilft_nicht(host):
    fake = {"X-Forwarded-For": f"192.168.178.20, {PUBLIC}", "X-Real-IP": "192.168.178.20"}
    assert host.api.get("/login", headers=fake).status_code == 404


def test_proxy_ohne_adress_header_ist_sicher(host):
    assert host.api.get("/login", headers={"X-Forwarded-Proto": "https", "Host": "sync.example.org"}).status_code == 404


def test_schnittstelle_bleibt_aus_dem_internet_erreichbar(host):
    h = {"Authorization": f"Bearer {host.token}"}
    assert host.api.get("/api/health", headers=via_proxy(PUBLIC)).json()["status"] == "ok"
    me = host.api.get("/api/me", headers={**h, **via_proxy(PUBLIC)})
    assert me.status_code == 200 and me.json()["client"] == "Papa"
    assert host.api.get("/api/manifest", headers={**h, **via_proxy(PUBLIC)}).status_code == 200
    assert host.api.get("/api/tree", params={"share": host.share}, headers={**h, **via_proxy(PUBLIC)}).status_code == 200
    assert host.api.get("/api/speedtest", params={"size": 1000}, headers={**h, **via_proxy(PUBLIC)}).status_code == 200
    assert host.api.get("/api/manifest", headers=via_proxy(PUBLIC)).status_code == 401  # ohne Token wie immer


def test_download_mit_range_durch_den_schutz(host):
    h = {"Authorization": f"Bearer {host.token}", **via_proxy(PUBLIC)}
    params = {"share": host.share, "path": "Serie/e01.mkv"}
    full = host.api.get("/api/file", params=params, headers=h)
    assert full.status_code == 200 and len(full.content) == 256 * 40
    part = host.api.get("/api/file", params=params, headers={**h, "Range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == full.content[100:200]
    assert host.api.head("/api/file", params=params, headers=h).headers["content-length"] == str(256 * 40)


def test_falsche_tokens_sperren_nur_den_jeweiligen_anrufer(host):
    """Hinter dem Proxy zählt die echte Adresse, nicht die des Proxys."""
    bad = {"Authorization": "Bearer tms_falsch"}
    for _ in range(10):
        assert host.api.get("/api/me", headers={**bad, **via_proxy("203.0.113.9")}).status_code == 401
    assert host.api.get("/api/me", headers={**bad, **via_proxy("203.0.113.9")}).status_code == 429
    good = {"Authorization": f"Bearer {host.token}"}
    assert host.api.get("/api/me", headers={**good, **via_proxy("203.0.113.9")}).status_code == 429  # gesperrt
    assert host.api.get("/api/me", headers={**good, **via_proxy("198.51.100.7")}).status_code == 200  # anderer Anrufer frei


def test_login_sperre_je_anrufer_aus_dem_heimnetz(host):
    for _ in range(5):
        host.api.post("/login", data={"password": "falsch"}, headers=via_proxy("192.168.178.20"))
    assert host.api.post("/login", data={"password": PASSWORD}, headers=via_proxy("192.168.178.20")).status_code == 429
    assert host.api.post("/login", data={"password": PASSWORD}, headers=via_proxy("192.168.178.21")).status_code == 303


def test_wer_den_schutz_ausschaltet_bekommt_die_oberflaeche(host, tmp_path):
    settings = Settings(role="host", config_dir=tmp_path / "cfg2", data_dir=host.settings.data_dir, admin_password=PASSWORD,
                        watch_changes=False, scan_interval_hours=0, ui_allow_public=True)
    open_app = TestClient(create_app(settings), follow_redirects=False)
    assert open_app.get("/login", headers=via_proxy(PUBLIC)).status_code == 200


def test_einstellung_ui_allow_public(monkeypatch):
    monkeypatch.setenv("ROLE", "host")
    assert load_settings().ui_allow_public is False
    monkeypatch.setenv("UI_ALLOW_PUBLIC", "1")
    assert load_settings().ui_allow_public is True


def test_client_rolle_hat_denselben_schutz(make_client):
    c = make_client("client")
    assert c.get("/login", headers=via_proxy(PUBLIC)).status_code == 404
    assert c.get("/login").status_code == 200
