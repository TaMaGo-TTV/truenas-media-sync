import os
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.client import connection as cm
from app.client.connection import SettingsError
from app.config import Settings
from app.db import connect
from app.host import clients as cl
from app.host import shares as sh
from app.main import create_app
from tests.conftest import PASSWORD

TOKEN = "tms_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdefg"


# --- Eingaben --------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("http://192.168.178.69:8088", "http://192.168.178.69:8088"),
        ("192.168.178.69:8088", "http://192.168.178.69:8088"),
        ("  http://192.168.178.69:8088/  ", "http://192.168.178.69:8088"),
        ("https://host.example.org", "https://host.example.org"),
        ("HTTPS://Host.Example.org:443/api/health", "https://Host.Example.org:443"),
        ("http://100.64.0.5:8088/api/manifest?share=1", "http://100.64.0.5:8088"),
        ("http://host/medien/", "http://host/medien"),
        ("http://[fd7a::1]:8088", "http://[fd7a::1]:8088"),
        ("http://media-sync-host:8000", "http://media-sync-host:8000"),
    ],
)
def test_adresse_wird_bereinigt(raw, expected):
    assert cm.normalize_url(raw) == expected


@pytest.mark.parametrize(
    "raw,message",
    [
        ("", "Adresse"),
        ("   ", "Adresse"),
        ("ftp://host", "http://"),
        ("file:///etc/passwd", "http://"),
        ("http://", "Rechnername"),
        ("http://nutzer:geheim@host", "Zugangsdaten"),
        ("http://host:99999", "ungültig"),
        ("http://host:abc", "ungültig"),
    ],
)
def test_ungueltige_adressen(raw, message):
    with pytest.raises(SettingsError, match=message):
        cm.normalize_url(raw)


@pytest.mark.parametrize("raw", ["tms_abc def", "tms_abc\ndef", "x" * 201])
def test_ungueltige_token(raw):
    with pytest.raises(SettingsError):
        cm.clean_token(raw)


def test_token_wird_getrimmt():
    assert cm.clean_token("  tms_abc\n") == "tms_abc"
    assert cm.clean_token(None) == ""


# --- Speichern -------------------------------------------------------------------

@pytest.fixture
def db(tmp_path):
    c = connect(tmp_path / "cfg")
    yield c
    c.close()


def test_speichern_behalten_und_ersetzen(db):
    assert cm.get_connection(db) is None
    with pytest.raises(SettingsError, match="Token"):
        cm.save_connection(db, "host:8088", "")

    saved = cm.save_connection(db, "host:8088", TOKEN)
    assert (saved.url, saved.token, saved.token_hint) == ("http://host:8088", TOKEN, TOKEN[-4:])
    assert saved.test_ok is None and saved.info == {}

    cm.store_result(db, cm.TestResult(True, "ok", {"shares": [{"name": "A"}]}))
    tested = cm.get_connection(db)
    assert tested.test_ok is True and tested.tested_at and tested.info["shares"][0]["name"] == "A"

    kept = cm.save_connection(db, "http://anderer-host:8088", "")  # leerer Token = behalten
    assert kept.token == TOKEN and kept.url == "http://anderer-host:8088"
    assert kept.test_ok is None and kept.info == {}  # altes Ergebnis passt nicht mehr

    replaced = cm.save_connection(db, "http://anderer-host:8088", "tms_neu")
    assert replaced.token == "tms_neu"
    assert db.execute("SELECT COUNT(*) FROM host_connections").fetchone()[0] == 1

    assert cm.delete_connection(db) is True and cm.get_connection(db) is None
    assert cm.delete_connection(db) is False


# --- Verbindung testen (Attrappe des Hosts) ---------------------------------------------

def fake_host(health=None, me=None, manifest=None, seen=None):
    def respond(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((request.url.path, request.headers.get("authorization")))
        table = {
            "/api/health": health or (200, {"status": "ok", "role": "host", "version": "0.0.7"}),
            "/api/me": me or (200, {"client": "Papa", "shares": [{"id": 1, "name": "Animes"}]}),
            "/api/manifest": manifest
            or (
                200,
                {
                    "client": "Papa",
                    "scanning": False,
                    "shares": [{"id": 1, "name": "Animes", "files": 12482, "bytes": 5 * 1024**4, "pending": 3}],
                },
            ),
        }
        status, body = table[request.url.path]
        return httpx.Response(status, json=body) if isinstance(body, (dict, list)) else httpx.Response(status, text=body)

    return httpx.MockTransport(respond)


def run(transport, url="http://host:8088", token=TOKEN):
    return cm.run_test(url, token, transport=transport)


def test_verbindung_ok():
    seen = []
    result = run(fake_host(seen=seen))
    assert result.ok and "Papa" in result.message and "0.0.7" in result.message and "1 Freigabe sichtbar" in result.message
    assert result.info["shares"] == [{"id": 1, "name": "Animes", "files": 12482, "bytes": 5 * 1024**4, "pending": 3}]
    assert result.info["client_name"] == "Papa" and result.info["host_version"] == "0.0.7"
    # Der Token geht nur an die Seiten, die ihn brauchen, nicht an /api/health.
    assert seen == [
        ("/api/health", None),
        ("/api/me", f"Bearer {TOKEN}"),
        ("/api/manifest", f"Bearer {TOKEN}"),
    ]


def test_verbindung_ok_ohne_freigaben():
    result = run(fake_host(me=(200, {"client": "Papa", "shares": []}), manifest=(200, {"scanning": False, "shares": []})))
    assert result.ok and "noch keine Freigabe zugewiesen" in result.message


@pytest.mark.parametrize(
    "kwargs,message",
    [
        (dict(health=(404, {"detail": "Not Found"})), "kein Media-Sync-Host"),
        (dict(health=(200, "<html>Router-Login</html>")), "kein Media-Sync-Host"),
        (dict(health=(200, {"status": "kaputt"})), "kein Media-Sync-Host"),
        (dict(health=(200, {"status": "ok", "role": "client", "version": "1"})), "Client, nicht zu einem Host"),
        (dict(health=(301, "")), "leitet weiter"),
        (dict(me=(401, {"detail": "x"})), "lehnt den Token ab"),
        (dict(me=(429, {"detail": "x"})), "Zu viele Fehlversuche"),
        (dict(me=(500, "Fehler")), "unerwartet"),
        (dict(manifest=(500, "Fehler")), "Dateiliste ist nicht abrufbar"),
        (dict(manifest=(200, "keine json")), "Dateiliste ist nicht abrufbar"),
    ],
)
def test_fehlerfaelle_des_hosts(kwargs, message):
    result = run(fake_host(**kwargs))
    assert not result.ok and message in result.message
    assert TOKEN not in result.message


@pytest.mark.parametrize(
    "exc,message",
    [
        (httpx.ConnectTimeout("timed out"), "Keine Antwort"),
        (httpx.ReadTimeout("timed out"), "Keine Antwort"),
        (httpx.ConnectError("[Errno 111] Connection refused"), "abgelehnt"),
        (httpx.ConnectError("[Errno -2] Name or service not known"), "nicht gefunden werden"),
        (httpx.ConnectError("[Errno -3] Temporary failure in name resolution"), "nicht gefunden werden"),
        (httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"), "Zertifikat"),
        (httpx.ConnectError("[Errno 113] No route to host"), "nicht erreichbar"),
        (httpx.ConnectError("[Errno 101] Network is unreachable"), "nicht erreichbar"),
        (httpx.RemoteProtocolError("Server disconnected"), "Verbindung fehlgeschlagen"),
    ],
)
def test_verbindungsfehler_werden_verstaendlich(exc, message):
    def boom(request):
        raise exc

    result = run(httpx.MockTransport(boom))
    assert not result.ok and message.lower() in result.message.lower()


# --- Oberfläche (Client) ------------------------------------------------------------

@pytest.fixture
def web(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    return c


def set_host(web, **kwargs):
    web.app.state.http_transport = fake_host(**kwargs)


def test_seiten_brauchen_login(make_client):
    c = make_client("client")
    for method, path in [("get", "/settings"), ("post", "/settings/connection"),
                         ("post", "/settings/connection/test"), ("post", "/settings/connection/delete")]:
        r = getattr(c, method)(path)
        assert (r.status_code, r.headers["location"]) == (303, "/login"), path


def test_host_rolle_hat_keine_client_einstellungen(make_client):
    h = make_client("host")
    h.post("/login", data={"password": PASSWORD})
    page = h.get("/settings")  # der Host hat eigene Einstellungen (Bandbreite), aber nicht die des Clients
    assert page.status_code == 200 and "Verbindung zum Host" not in page.text
    assert h.post("/settings/connection", data={"url": "x", "token": "y"}).status_code in (404, 405)
    assert h.get("/settings/sync").status_code in (404, 405)


def test_dashboard_ohne_host(web):
    page = web.get("/").text
    assert "Noch kein Host eingerichtet" in page and "Host einrichten" in page
    assert 'href="/settings"' in page


def test_einrichten_und_testen(web):
    set_host(web)
    r = web.post("/settings/connection", data={"url": "192.168.178.69:8088", "token": TOKEN})
    assert r.status_code == 303 and r.headers["location"] == "/settings"

    page = web.get("/settings").text
    assert "Verbunden als" in page and "Papa" in page
    assert "http://192.168.178.69:8088" in page
    assert "Animes" in page and "12.482 Dateien" in page and "5,0 TB" in page
    assert "3 weitere noch in Vorbereitung" in page
    assert "Verbindungstest erfolgreich" in page
    again = web.get("/settings").text
    assert "Verbindungstest erfolgreich" not in again  # der Hinweis erscheint nur einmal
    assert "Verbunden</div>" in again and "Verbunden als" in again  # der Status bleibt

    dashboard = web.get("/").text
    assert "Verbunden" in dashboard and "Animes" in dashboard and "12.482 Dateien" in dashboard
    assert "Ordner auswählen" in dashboard  # verbunden, aber noch nichts gewählt


def test_token_wird_nirgends_angezeigt(web):
    set_host(web)
    web.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    for path in ["/settings", "/", "/settings/connection"]:
        r = web.get(path)
        assert TOKEN not in r.text and TOKEN[:-4] not in r.text, path
    assert f"…{TOKEN[-4:]}" in web.get("/settings").text


def test_falscher_token_zeigt_fehler_und_bleibt_gespeichert(web):
    set_host(web, me=(401, {"detail": "x"}))
    web.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    page = web.get("/settings").text
    assert "lehnt den Token ab" in page and "Nicht verbunden" in page
    assert "Verbindungstest fehlgeschlagen" in page
    assert "Verbindungstest fehlgeschlagen" not in web.get("/settings").text  # nur einmal
    set_host(web)  # später klappt es: nur testen, nichts neu eintippen
    web.post("/settings/connection/test")
    assert "Verbunden</div>" in web.get("/settings").text


def test_leerer_token_behaelt_den_alten(web):
    seen = []
    web.app.state.http_transport = fake_host(seen=seen)
    web.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    seen.clear()
    web.post("/settings/connection", data={"url": "http://host:9999", "token": ""})
    assert all(auth == f"Bearer {TOKEN}" for path, auth in seen if path != "/api/health")
    assert "http://host:9999" in web.get("/settings").text


@pytest.mark.parametrize(
    "url,token,message",
    [("", TOKEN, "Adresse"), ("ftp://x", TOKEN, "http://"), ("host:8088", "", "Token"), ("host:8088", "a b", "Leerzeichen")],
)
def test_eingabefehler(web, url, token, message):
    r = web.post("/settings/connection", data={"url": url, "token": token})
    assert r.status_code == 400 and message in r.text
    assert 'name="url"' in r.text
    assert cm.get_connection(connect(web.app.state.settings.config_dir)) is None


def test_eingabefehler_behaelt_adresse(web):
    r = web.post("/settings/connection", data={"url": "ftp://meine-adresse", "token": TOKEN})
    assert 'value="ftp://meine-adresse"' in r.text


def test_testen_ohne_host_und_entfernen(web):
    web.post("/settings/connection/test")
    assert "noch kein Host eingetragen" in web.get("/settings").text
    set_host(web)
    web.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    web.post("/settings/connection/delete")
    page = web.get("/settings").text
    assert "wurde entfernt" in page and "Noch kein Host eingerichtet" in page
    assert cm.get_connection(connect(web.app.state.settings.config_dir)) is None


def test_adresse_wird_escaped(web):
    r = web.post("/settings/connection", data={"url": '"><script>alert(1)</script>', "token": TOKEN})
    assert "<script>alert(1)</script>" not in r.text


def test_menue_hat_einstellungen(web):
    assert 'href="/settings"' in web.get("/").text


# --- Echter Durchlauf: Client verbindet sich mit einem laufenden Host --------------------

@pytest.fixture
def live_host(tmp_path: Path):
    data = tmp_path / "hdata"
    (data / "Animes").mkdir(parents=True)
    for name, content in {"a.mkv": b"a" * 1000, "b.mkv": b"b" * 2000}.items():
        f = data / "Animes" / name
        f.write_bytes(content)
        os.utime(f, (time.time() - 3600,) * 2)
    settings = Settings(
        role="host", config_dir=tmp_path / "hcfg", data_dir=data, admin_password="x",
        watch_changes=False, scan_interval_hours=0,
    )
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
    assert server.started
    port = server.servers[0].sockets[0].getsockname()[1]
    yield type("Live", (), dict(url=f"http://127.0.0.1:{port}", token=token, conn=conn, client=client, port=port))
    server.should_exit = True
    thread.join(10)


def test_echter_host_erfolg(web, live_host):
    web.app.state.http_transport = None  # echtes Netz
    web.post("/settings/connection", data={"url": live_host.url, "token": live_host.token})
    page = web.get("/settings").text
    assert "Verbunden als" in page or "Verbunden</div>" in page
    assert "Papa" in page and "Animes" in page and "2 Dateien" in page and "2,9 KB" in page
    assert "Version 0.0." in page


def test_echter_host_falscher_widerrufener_und_fremder_port(web, live_host):
    web.app.state.http_transport = None
    web.post("/settings/connection", data={"url": live_host.url, "token": "tms_falsch"})
    assert "lehnt den Token ab" in web.get("/settings").text

    web.post("/settings/connection", data={"url": live_host.url, "token": live_host.token})
    cl.revoke_token(live_host.conn, live_host.client.id)
    web.post("/settings/connection/test")
    assert "lehnt den Token ab" in web.get("/settings").text

    web.post("/settings/connection", data={"url": f"http://127.0.0.1:{live_host.port + 1}", "token": live_host.token})
    page = web.get("/settings").text
    assert "abgelehnt" in page or "Verbindung fehlgeschlagen" in page


def test_echter_client_ist_keine_gueltige_gegenstelle(tmp_path):
    """Zeigt die Adresse auf einen anderen Client statt auf einen Host, sagt die Meldung das."""
    app = create_app(Settings(role="client", config_dir=tmp_path / "c2", data_dir=tmp_path, admin_password="x"))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        result = cm.run_test(f"http://127.0.0.1:{port}", "tms_x")
        assert not result.ok and "Client, nicht zu einem Host" in result.message
    finally:
        server.should_exit = True
        thread.join(10)
