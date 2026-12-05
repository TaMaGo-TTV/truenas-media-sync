"""Host-Aktivität: Zugriffe, abgewiesene Versuche, Tagesmengen je Client, Scans."""

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import connect
from app.host import accesslog as al
from app.host import bandwidth as bw
from app.host import clients as cl
from app.host import shares as sh
from app.main import create_app
from tests.conftest import PASSWORD

PUBLIC = "203.0.113.9"
OTHER = "198.51.100.7"
CONTENT = bytes(range(256)) * 400  # 100 KB


@pytest.fixture
def host(tmp_path):
    data = tmp_path / "data"
    f = data / "Animes" / "Serie" / "e01.mkv"
    f.parent.mkdir(parents=True)
    f.write_bytes(CONTENT)
    os.utime(f, (time.time() - 3600,) * 2)
    settings = Settings(role="host", config_dir=tmp_path / "cfg", data_dir=data, admin_password=PASSWORD,
                        watch_changes=False, scan_interval_hours=0)
    app = create_app(settings)
    conn = connect(settings.config_dir)
    share = sh.add_share(conn, data, "Animes", "Animes")
    client, token = cl.create_client(conn, "Papa", [share.id])
    app.state.indexer.run_once()
    api = TestClient(app, follow_redirects=False)
    admin = TestClient(app, follow_redirects=False)
    admin.post("/login", data={"password": PASSWORD})
    return type("H", (), dict(app=app, api=api, admin=admin, conn=conn, token=token, share=share.id, client=client))


def get(host, path, ip=PUBLIC, token=None, **kw):
    headers = {"X-Forwarded-For": ip, "Authorization": f"Bearer {token or host.token}", **kw.pop("headers", {})}
    return host.api.get(path, headers=headers, **kw)


def entries(host, view="alle"):
    return al.recent(host.conn, view)


# --- Protokoll-Baustein -------------------------------------------------------------------------------------------------

@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "cfg")
    yield c
    c.close()


def test_eintrag_schreiben_und_lesen(conn):
    al.log(conn, "datei", "1.2.3.4", "Papa", path="S/e.mkv", share_name="Animes", nbytes=100, status=200)
    (e,) = al.recent(conn)
    assert (e["kind"], e["client_name"], e["ip"], e["path"], e["share_name"], e["bytes"], e["status"], e["count"]) == (
        "datei", "Papa", "1.2.3.4", "S/e.mkv", "Animes", 100, 200, 1)


def test_gleiche_versuche_werden_zusammengefasst(conn):
    for _ in range(5):
        al.log(conn, "abgewiesen", "1.2.3.4", note="Token ungültig oder widerrufen", status=401, dedupe=True)
    (e,) = al.recent(conn)
    assert e["count"] == 5
    al.log(conn, "abgewiesen", "5.6.7.8", note="Token ungültig oder widerrufen", status=401, dedupe=True)  # andere Adresse
    al.log(conn, "abgewiesen", "1.2.3.4", note="Standort nicht erlaubt", status=403, dedupe=True)  # anderer Grund
    assert len(al.recent(conn)) == 3


def test_zusammenfassen_gilt_nur_kurz(conn):
    al.log(conn, "abgewiesen", "1.2.3.4", note="x", dedupe=True)
    conn.execute("UPDATE access_log SET at = datetime('now', '-11 minutes')")
    conn.commit()
    al.log(conn, "abgewiesen", "1.2.3.4", note="x", dedupe=True)
    assert len(al.recent(conn)) == 2


def test_ohne_zusammenfassen_gibt_es_jedes_mal_einen_eintrag(conn):
    for _ in range(3):
        al.log(conn, "datei", "1.2.3.4", "Papa", path="a", nbytes=1)
    assert len(al.recent(conn)) == 3


def test_nur_die_letzten_eintraege_bleiben(conn, monkeypatch):
    monkeypatch.setattr(al, "KEEP_ENTRIES", 10)
    for i in range(25):
        al.log(conn, "datei", "1.2.3.4", "Papa", path=f"f{i}", nbytes=1)
    rows = al.recent(conn, limit=100)
    assert len(rows) == 10 and rows[0]["path"] == "f24" and rows[-1]["path"] == "f15"


def test_lange_texte_werden_gekuerzt(conn):
    al.log(conn, "datei", "9" * 500, "N" * 500, path="p" * 5000, share_name="s" * 500, note="n" * 5000)
    (e,) = al.recent(conn)
    assert len(e["ip"]) == 64 and len(e["client_name"]) == 100 and len(e["path"]) == 500 and len(e["note"]) == 200


@pytest.mark.parametrize("view,kinds", [("alle", {"datei", "liste", "abgewiesen", "gesperrt"}), ("downloads", {"datei"}),
                                         ("abgewiesen", {"abgewiesen", "gesperrt"}), ("unsinn", {"datei", "liste", "abgewiesen", "gesperrt"})])
def test_filter(conn, view, kinds):
    for kind in ("datei", "liste", "abgewiesen", "gesperrt"):
        al.log(conn, kind, "1.2.3.4")
    assert {e["kind"] for e in al.recent(conn, view)} == kinds


def test_tagesmengen(conn):
    al.add_traffic(conn, "2026-12-05", "Papa", 1000, True)
    al.add_traffic(conn, "2026-12-05", "Papa", 500, False)  # abgebrochen: Bytes zählen, die Datei nicht
    al.add_traffic(conn, "2026-12-04", "Papa", 200, True)
    al.add_traffic(conn, "2026-11-20", "Papa", 9999, True)  # älter als 7 Tage
    al.add_traffic(conn, "2026-12-05", "Mama", 7, True)
    t = al.traffic(conn, "2026-12-05")
    assert t["Papa"] == {"client_name": "Papa", "today_bytes": 1500, "today_files": 1, "week_bytes": 1700, "week_files": 2}
    assert t["Mama"]["today_bytes"] == 7


def test_alte_tagesmengen_werden_aufgeraeumt(conn):
    al.add_traffic(conn, "2026-01-01", "Papa", 1, True)
    al.add_traffic(conn, "2026-12-05", "Papa", 1, True)
    assert conn.execute("SELECT COUNT(*) FROM traffic_daily").fetchone()[0] == 1


# --- Protokollieren in der Schnittstelle ---------------------------------------------------------------------------------------

def test_download_wird_mit_menge_protokolliert(host):
    r = get(host, "/api/file", params={"share": host.share, "path": "Serie/e01.mkv"})
    assert r.status_code == 200 and len(r.content) == len(CONTENT)
    (e,) = entries(host, "downloads")
    assert (e["client_name"], e["ip"], e["share_name"], e["path"], e["bytes"], e["status"], e["note"]) == (
        "Papa", PUBLIC, "Animes", "Serie/e01.mkv", len(CONTENT), 200, None)
    day = bw.local_now().strftime("%Y-%m-%d")
    assert al.traffic(host.conn, day)["Papa"]["today_bytes"] == len(CONTENT)
    assert al.traffic(host.conn, day)["Papa"]["today_files"] == 1


def test_fortsetzen_wird_als_teil_download_protokolliert(host):
    r = get(host, "/api/file", params={"share": host.share, "path": "Serie/e01.mkv"}, headers={"Range": "bytes=1000-"})
    assert r.status_code == 206
    (e,) = entries(host, "downloads")
    assert e["status"] == 206 and e["bytes"] == len(CONTENT) - 1000


def test_kopfabfrage_wird_nicht_protokolliert(host):
    r = host.api.head("/api/file", params={"share": host.share, "path": "Serie/e01.mkv"},
                      headers={"Authorization": f"Bearer {host.token}"})
    assert r.status_code == 200 and entries(host) == []


def test_dateiliste_wird_protokolliert_und_zusammengefasst(host):
    for _ in range(3):
        assert get(host, "/api/manifest").status_code == 200
    (e,) = entries(host)
    assert e["kind"] == "liste" and e["client_name"] == "Papa" and e["count"] == 3
    get(host, "/api/manifest", params={"share": host.share})  # die Seiten der Dateiliste füllen das Protokoll nicht
    assert len(entries(host)) == 1


def test_falscher_token_wird_protokolliert_ohne_den_token(host):
    for _ in range(3):
        assert get(host, "/api/me", token="tms_geheim-falsch").status_code == 401
    (e,) = entries(host, "abgewiesen")
    assert (e["kind"], e["ip"], e["count"], e["status"], e["client_name"]) == ("abgewiesen", PUBLIC, 3, 401, None)
    assert "geheim" not in str(dict(e))


def test_fehlender_token_ist_kein_eintrag(host):
    r = host.api.get("/api/me", headers={"X-Forwarded-For": PUBLIC})
    assert r.status_code == 401 and entries(host) == []  # Rauschen aus dem Internet füllt das Protokoll nicht


def test_falscher_standort_wird_mit_clientname_protokolliert(host):
    cl.add_location(host.conn, host.client.id, PUBLIC)
    assert get(host, "/api/me", ip=OTHER).status_code == 403
    (e,) = entries(host, "abgewiesen")
    assert (e["client_name"], e["ip"], e["note"], e["status"]) == ("Papa", OTHER, "Standort nicht erlaubt", 403)


def test_sperre_wird_protokolliert(host):
    for _ in range(10):
        get(host, "/api/me", token="tms_falsch")
    assert get(host, "/api/me", token="tms_falsch").status_code == 429
    kinds = {e["kind"] for e in entries(host)}
    assert kinds == {"abgewiesen", "gesperrt"}
    (locked,) = [e for e in entries(host) if e["kind"] == "gesperrt"]
    assert locked["status"] == 429 and locked["ip"] == PUBLIC


def test_erfolgreiche_anmeldung_von_me_fuellt_nichts(host):
    assert get(host, "/api/me").status_code == 200 and entries(host) == []


def test_ein_defektes_protokoll_stoert_den_zugriff_nicht(host):
    host.conn.execute("DROP TABLE access_log")
    host.conn.commit()
    assert get(host, "/api/me", token="tms_falsch").status_code == 401  # trotzdem die richtige Antwort
    assert get(host, "/api/file", params={"share": host.share, "path": "Serie/e01.mkv"}).status_code == 200


# --- Seite ----------------------------------------------------------------------------------------------------------------------------

def test_seite_ohne_eintraege(host):
    page = host.admin.get("/activity")
    assert page.status_code == 200 and "Noch nichts protokolliert" in page.text and "Noch kein Scan" not in page.text
    assert "Papa" in page.text and "Noch nie verbunden" in page.text and "Heute geladen: 0 B (0 Dateien)" in page.text


def test_seite_zeigt_downloads_und_mengen(host):
    get(host, "/api/file", params={"share": host.share, "path": "Serie/e01.mkv"})
    page = host.admin.get("/activity").text
    assert "Download" in page and "Animes/Serie/e01.mkv" in page and PUBLIC in page
    assert "Heute geladen: 100,0 KB (1 Datei)" in page
    assert "Letzte 7 Tage: 100,0 KB (1 Datei)" in page
    assert "Zuletzt verbunden" in page


def test_seite_zeigt_abgewiesene_mit_zaehler(host):
    for _ in range(4):
        get(host, "/api/me", token="tms_falsch")
    page = host.admin.get("/activity?view=abgewiesen").text
    assert "Abgewiesen" in page and "×4" in page and "Token ungültig oder widerrufen" in page
    assert "Keine abgewiesenen Versuche" not in page


def test_filter_seiten(host):
    get(host, "/api/file", params={"share": host.share, "path": "Serie/e01.mkv"})
    get(host, "/api/me", token="tms_falsch")
    downloads = host.admin.get("/activity?view=downloads").text
    rejected = host.admin.get("/activity?view=abgewiesen").text
    assert "Serie/e01.mkv" in downloads and "Token ungültig" not in downloads
    assert "Token ungültig" in rejected and "Serie/e01.mkv" not in rejected
    assert host.admin.get("/activity?view=unsinn").status_code == 200  # unbekannter Filter = alles


def test_leere_ansicht_abgewiesen(host):
    assert "Keine abgewiesenen Versuche" in host.admin.get("/activity?view=abgewiesen").text


def test_seite_zeigt_scans(host):
    page = host.admin.get("/activity").text
    assert "Scans" in page and "gesehen" in page and "Prüfsummen" in page  # der Scan aus der Vorbereitung


def test_pfade_werden_entschaerft(host):
    al.log(host.conn, "datei", "1.2.3.4", "<b>x</b>", path="<script>alert(1)</script>", share_name="A", nbytes=1)
    page = host.admin.get("/activity").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    assert "<b>x</b>" not in page


def test_widerrufener_client_ist_gekennzeichnet(host):
    cl.revoke_token(host.conn, host.client.id)
    assert "Token widerrufen" in host.admin.get("/activity").text


def test_im_menue(host):
    page = host.admin.get("/").text
    assert 'href="/activity"' in page and ">Aktivität<" in page


def test_seite_braucht_anmeldung_und_ist_nicht_aus_dem_internet_erreichbar(host):
    assert TestClient(host.app, follow_redirects=False).get("/activity").status_code == 303
    assert host.admin.get("/activity", headers={"X-Forwarded-For": PUBLIC}).status_code == 404


def test_client_rolle_hat_ihre_eigene_aktivitaet(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    page = c.get("/activity").text
    assert "Protokoll" in page and "Zugriffe" not in page


# --- Abbruch ------------------------------------------------------------------------------------------------------------------------------

def test_abgebrochener_download_wird_mit_der_gesendeten_menge_eingetragen(tmp_path):
    """Direkt am Antwortobjekt: bricht der Empfänger mittendrin ab, steht „abgebrochen“ und die Teilmenge im Protokoll."""
    import asyncio

    path = tmp_path / "datei.bin"
    path.write_bytes(os.urandom(300_000))
    seen = []
    response = bw.ThrottledFileResponse(path, on_finish=lambda sent, done: seen.append((sent, done)))
    chunks = []

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            chunks.append(len(message["body"]))
            if len(chunks) == 2:
                raise ConnectionResetError("Empfänger weg")

    async def receive():
        await asyncio.sleep(10)
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "GET", "headers": [], "path": "/", "asgi": {"spec_version": "2.3"}}
    asyncio.run(response(scope, receive, send))  # „Empfänger weg“ ist kein Fehler, sondern ein Ende
    assert seen and seen[0][1] is False and 0 < seen[0][0] < 300_000


def test_auflegen_beendet_die_uebertragung_sofort(tmp_path):
    """Meldet der Server „Empfänger weg“, darf nicht weiter gesendet (und gewartet) werden."""
    import asyncio

    path = tmp_path / "datei.bin"
    path.write_bytes(os.urandom(5 * 1024 * 1024))
    seen, blocks = [], []

    class Policy:
        def current(self):
            return bw.Active(256 * 1024, "Standard")  # 256 KB/s: 5 MB würden 20 Sekunden dauern

    throttle = bw.Throttle(Policy())
    response = bw.ThrottledFileResponse(path, throttle=throttle, on_finish=lambda sent, done: seen.append((sent, done)))

    async def run():
        hangup = asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                blocks.append(len(message["body"]))
                if len(blocks) == 3:
                    hangup.set()

        async def receive():
            await hangup.wait()  # der Empfänger legt nach drei Blöcken auf
            return {"type": "http.disconnect"}

        scope = {"type": "http", "method": "GET", "headers": [], "path": "/", "asgi": {"spec_version": "2.3"}}
        started = time.monotonic()
        await asyncio.wait_for(response(scope, receive, send), timeout=5)
        return time.monotonic() - started

    elapsed = asyncio.run(run())
    assert elapsed < 3 and len(blocks) <= 5  # nicht 20 Sekunden, nicht 80 Blöcke
    assert seen and seen[0][1] is False and seen[0][0] == sum(blocks) < 5 * 1024 * 1024
    assert throttle.total_bytes <= sum(blocks) + 64 * 1024  # höchstens ein Block mehr reserviert


def test_vollstaendiger_download_meldet_vollstaendig(tmp_path):
    import asyncio

    path = tmp_path / "datei.bin"
    path.write_bytes(b"x" * 1000)
    seen = []
    response = bw.ThrottledFileResponse(path, on_finish=lambda sent, done: seen.append((sent, done)))

    async def send(message):
        pass

    async def receive():
        await asyncio.sleep(10)
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "GET", "headers": [], "path": "/", "asgi": {"spec_version": "2.3"}}
    asyncio.run(response(scope, receive, send))
    assert seen == [(1000, True)]


def test_fehler_im_protokoll_stoert_die_uebertragung_nicht(tmp_path):
    import asyncio

    path = tmp_path / "datei.bin"
    path.write_bytes(b"x" * 1000)

    def kaputt(sent, done):
        raise RuntimeError("Datenbank kaputt")

    response = bw.ThrottledFileResponse(path, on_finish=kaputt)
    received = []

    async def send(message):
        received.append(message)

    async def receive():
        await asyncio.sleep(10)
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "GET", "headers": [], "path": "/", "asgi": {"spec_version": "2.3"}}
    asyncio.run(response(scope, receive, send))  # darf nichts auslösen
    assert received[-1]["type"] == "http.response.body" and not received[-1].get("more_body")


def test_echter_server_empfaenger_legt_mittendrin_auf(tmp_path):
    """Ein Client bricht den Download ab: im Protokoll steht „abgebrochen“ mit der Teilmenge."""
    import threading

    import httpx
    import uvicorn

    data = tmp_path / "hdata"
    big = data / "Animes" / "gross.bin"
    big.parent.mkdir(parents=True)
    big.write_bytes(os.urandom(12 * 1024 * 1024))
    os.utime(big, (time.time() - 3600,) * 2)
    settings = Settings(role="host", config_dir=tmp_path / "hcfg", data_dir=data, admin_password="x",
                        watch_changes=False, scan_interval_hours=0)
    app = create_app(settings)
    conn = connect(settings.config_dir)
    share = sh.add_share(conn, data, "Animes", "Animes")
    _, token = cl.create_client(conn, "Papa", [share.id])
    app.state.indexer.run_once()
    bw.set_default(conn, "2")  # 2 MB/s, damit die Übertragung lange genug dauert
    app.state.policy.invalidate()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"Authorization": f"Bearer {token}"}, timeout=30) as http:
            with http.stream("GET", "/api/file", params={"share": share.id, "path": "gross.bin"}) as r:
                got = 0
                for chunk in r.iter_bytes():
                    got += len(chunk)
                    if got >= 500_000:
                        break  # und die Verbindung wird geschlossen
        deadline = time.monotonic() + 10
        rows = []
        while not rows and time.monotonic() < deadline:
            time.sleep(0.05)
            rows = al.recent(conn, "downloads")
        assert rows, "Der abgebrochene Download wurde nicht protokolliert"
        (e,) = rows
        assert e["note"] == "abgebrochen" and 0 < e["bytes"] < 12 * 1024 * 1024 and e["client_name"] == "Papa"
        # Der Host hört sofort auf: es wird nichts mehr gesendet und das Limit nicht weiter belegt
        used = app.state.throttle.total_bytes
        time.sleep(1.5)
        assert app.state.throttle.total_bytes == used and used < 4 * 1024 * 1024
        day = bw.local_now().strftime("%Y-%m-%d")
        traffic = al.traffic(conn, day)["Papa"]
        assert traffic["today_bytes"] == e["bytes"] and traffic["today_files"] == 0  # Bytes zählen, die Datei nicht
    finally:
        server.should_exit = True
        thread.join(10)


def test_fehler_der_datei_werden_nicht_verschluckt(tmp_path):
    import asyncio

    response = bw.ThrottledFileResponse(tmp_path / "gibt-es-nicht.bin")

    async def send(message):
        pass

    async def receive():
        await asyncio.sleep(10)
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "GET", "headers": [], "path": "/", "asgi": {"spec_version": "2.3"}}
    with pytest.raises(RuntimeError, match="does not exist"):
        asyncio.run(response(scope, receive, send))
