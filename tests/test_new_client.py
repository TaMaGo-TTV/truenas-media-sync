"""Phase 3, Client: Gruppieren der Neuzugänge, Auswahl einzelner Dateien/Staffeln/Serien, Seite „Neu“."""

import re
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from app.client import connection as cm
from app.client import news
from app.client import selection as sel_mod
from app.client.sync import SyncEngine
from app.db import connect
from tests.conftest import PASSWORD
from tests.fakehost import TOKEN as FAKE_TOKEN
from tests.fakehost import FakeHost
from tests.test_client_pages import TOKEN, fake_host, make_files

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def nf(path, size=100, added="2026-12-05 10:00:00", share=1, name="Animes"):
    return {"share_id": share, "share_name": name, "path": path, "size": size, "added_at": added}


# --- Gruppieren ----------------------------------------------------------------------

def test_serie_mit_staffel_und_mehreren_folgen():
    entries = news.group_new([nf("Stern/S02/e07.mkv"), nf("Stern/S02/e08.mkv"), nf("Stern/S01/e24.mkv", added="2026-12-04 09:00:00")])
    assert len(entries) == 1
    e = entries[0]
    assert (e.title, e.kind, e.count, e.bytes) == ("Stern", "serie", 3, 300)
    assert sorted(e.seasons) == ["Stern/S01", "Stern/S02"]
    assert e.newest == "2026-12-05 10:00:00"
    assert [o[0] for o in e.options()] == ["datei", "staffel", "serie"]
    assert dict(e.options())["staffel"] == "Diese Staffeln" and dict(e.options())["datei"] == "Diese Folgen"


def test_einzelne_folge_und_staffel_beschriftung():
    e = news.group_new([nf("Stern/S02/e07.mkv")])[0]
    assert dict(e.options()) == {"datei": "Nur diese Folge", "staffel": "Ganze Staffel", "serie": "Ganze Serie"}
    assert e.sub == "e07.mkv"


def test_film_in_eigenem_ordner_und_direkt_in_der_freigabe():
    a = news.group_new([nf("Roter Himmel/film.mkv")])[0]
    b = news.group_new([nf("Mondhaus (2019).mkv")])[0]
    assert (a.kind, a.title, a.key) == ("film", "Roter Himmel", "Roter Himmel")
    assert (b.kind, b.title, b.key) == ("film", "Mondhaus (2019)", "Mondhaus (2019).mkv")
    assert a.options() == [("film", "Film hinzufügen")]
    assert a.paths_for("film") == ["Roter Himmel"] and b.paths_for("film") == ["Mondhaus (2019).mkv"]


def test_serie_ohne_staffelordner():
    e = news.group_new([nf("Kurz/e1.mkv"), nf("Kurz/e2.mkv")])[0]
    assert e.kind == "serie" and e.seasons == [] and [o[0] for o in e.options()] == ["datei", "serie"]


def test_pfade_je_bereich():
    e = news.group_new([nf("Stern/S02/e07.mkv"), nf("Stern/S02/e08.mkv"), nf("Stern/S01/e24.mkv")])[0]
    assert sorted(e.paths_for("datei")) == ["Stern/S01/e24.mkv", "Stern/S02/e07.mkv", "Stern/S02/e08.mkv"]
    assert sorted(e.paths_for("staffel")) == ["Stern/S01", "Stern/S02"]
    assert e.paths_for("serie") == ["Stern"]
    assert e.paths_for("film") == [] and e.paths_for("unsinn") == []


def test_gleiche_titel_in_verschiedenen_freigaben_bleiben_getrennt():
    entries = news.group_new([nf("X/e.mkv", share=1), nf("X/e.mkv", share=2, name="Filme")])
    assert len(entries) == 2


def test_sortierung_neueste_zuerst_und_leere_pfade():
    entries = news.group_new([nf("A/e.mkv", added="2026-12-01 10:00:00"), nf("B/e.mkv", added="2026-12-05 10:00:00"), nf("")])
    assert [e.title for e in entries] == ["B", "A"]


def test_gruppen_nach_tag():
    f = [nf("Heute/e.mkv", added="2026-12-05 08:00:00"), nf("Gestern/e.mkv", added="2026-12-04 08:00:00"),
         nf("Woche/e.mkv", added="2026-12-01 08:00:00"), nf("Alt/e.mkv", added="2026-11-01 08:00:00")]
    groups = news.build_groups(news.group_new(f), NOW, "UTC")
    assert [(g["label"], [e.title for e in g["items"]]) for g in groups] == [
        ("Heute", ["Heute"]), ("Gestern", ["Gestern"]), ("Diese Woche", ["Woche"]), ("Älter", ["Alt"])]


def test_tagesgrenze_folgt_der_zeitzone():
    # 23:30 UTC am 4.12. ist in Berlin schon der 5.12. = heute
    assert news.bucket("2026-12-04 23:30:00", NOW, "Europe/Berlin") == "Heute"
    assert news.bucket("2026-12-04 23:30:00", NOW, "UTC") == "Gestern"
    assert news.bucket("2026-12-05 10:00:00", NOW, "Kein/Ort") == "Heute"  # unbekannte Zeitzone: UTC


# --- Status (was ist schon gewählt) ---------------------------------------------------

def sel(path, share=1):
    return sel_mod.Selection(1, share, "Animes", path)


@pytest.mark.parametrize("selections,status", [
    ([], "none"),
    ([sel("Stern/S02/e07.mkv")], "partial"),
    ([sel("Stern/S02/e07.mkv"), sel("Stern/S02/e08.mkv")], "datei"),
    ([sel("Stern/S02")], "staffel"),
    ([sel("Stern")], "serie"),
    ([sel("")], "indirect"),
    ([sel("Stern/S02", share=2)], "none"),
])
def test_status(selections, status):
    e = news.group_new([nf("Stern/S02/e07.mkv"), nf("Stern/S02/e08.mkv")])[0]
    news.set_status(e, selections)
    assert e.status == status


def test_status_film():
    e = news.group_new([nf("Himmel/film.mkv")])[0]
    news.set_status(e, [sel("Himmel")])
    assert e.status == "film"


# --- Auswahl einzelner Dateien -------------------------------------------------------

def test_auswahl_add_und_remove_path(tmp_path):
    conn = connect(tmp_path)
    assert sel_mod.add(conn, 1, "Animes", "Stern/S02/e07.mkv") == "added"
    assert sel_mod.add(conn, 1, "Animes", "Stern/S02/e07.mkv") == "exists"
    assert sel_mod.add(conn, 1, "Animes", "Stern/S02/e08.mkv") == "added"
    assert sel_mod.add(conn, 1, "Animes", "Stern/S02") == "added"  # ersetzt die beiden Dateien darunter
    assert [s.path for s in sel_mod.list_selections(conn)] == ["Stern/S02"]
    assert sel_mod.add(conn, 1, "Animes", "Stern/S02/e09.mkv") == "inherited"
    assert sel_mod.remove_path(conn, 1, "Stern") is False and sel_mod.remove_path(conn, 1, "Stern/S02") is True
    assert sel_mod.list_selections(conn) == []


def test_auswahl_add_weist_boese_pfade_ab(tmp_path):
    from app.host.shares import ShareError
    conn = connect(tmp_path)
    for bad in ("../x", "/etc/passwd", "a/../../b"):
        with pytest.raises(ShareError):
            sel_mod.add(conn, 1, "Animes", bad)


def test_einzelne_datei_wird_wirklich_synchronisiert(tmp_path):
    """Echter Sync gegen die Host-Attrappe: nur die gewählte Datei kommt an, die Nachbarin nicht."""
    cfg, target = tmp_path / "cfg", tmp_path / "ziel"
    target.mkdir()
    host = FakeHost()
    host.add("Stern/S02/e07.mkv", b"sieben", 1_700_000_000_000_000_000)
    host.add("Stern/S02/e08.mkv", b"acht", 1_700_000_000_000_000_000)
    conn = connect(cfg)
    cm.save_connection(conn, "host:8088", FAKE_TOKEN)
    sel_mod.add(conn, 1, "Animes", "Stern/S02/e07.mkv")
    engine = SyncEngine(cfg, target, get_transport=host.transport, min_free_bytes=0, retry_delays=(0, 0, 0))
    engine.run_once()
    assert (target / "Animes/Stern/S02/e07.mkv").read_bytes() == b"sieben"
    assert not (target / "Animes/Stern/S02/e08.mkv").exists()
    # Staffel abonniert: die nächste Folge kommt beim nächsten Sync von selbst
    sel_mod.add(conn, 1, "Animes", "Stern/S02")
    host.add("Stern/S02/e09.mkv", b"neun", 1_700_000_000_000_000_000)
    engine.run_once()
    assert (target / "Animes/Stern/S02/e08.mkv").exists() and (target / "Animes/Stern/S02/e09.mkv").read_bytes() == b"neun"


# --- Seite „Neu“ -----------------------------------------------------------------------

def host_with_new(new_files):
    """Die Seiten-Attrappe aus den anderen Tests, ergänzt um /api/new."""
    base = fake_host()
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/new":
            calls.append(dict(request.url.params))
            if request.headers.get("authorization") != f"Bearer {TOKEN}":
                return httpx.Response(401, json={"detail": "x"})
            return httpx.Response(200, json={"days": int(request.url.params.get("days", 30)), "files": new_files, "truncated": False})
        return base.handle_request(request)

    return httpx.MockTransport(respond), calls


@pytest.fixture
def web(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    c.app.state.http_transport = fake_host()
    c.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d 08:00:00")
    transport, c.calls = host_with_new([
        nf("Stern/S02/e07.mkv", 1_600_000_000, today), nf("Roter Himmel/film.mkv", 3_600_000_000, today)])
    c.app.state.http_transport = transport
    return c


def add(web, key, scope, share_id=1, back="/new"):
    return web.post("/new/add", data={"share_id": share_id, "key": key, "scope": scope, "back": back})


def test_neu_braucht_login_und_gibt_es_nur_im_client(make_client):
    for method, path in (("get", "/new"), ("post", "/new/add"), ("post", "/new/undo")):
        r = getattr(make_client("client"), method)(path)
        assert (r.status_code, r.headers["location"]) == (303, "/login")
    h = make_client("host")
    h.post("/login", data={"password": PASSWORD})
    assert h.get("/new").status_code == 404


def test_neu_im_menue(web):
    assert re.search(r'href="/new"', web.get("/").text) and ">Neu<" in web.get("/").text


def test_seite_zeigt_titel_mit_auswahl(web):
    page = web.get("/new").text
    assert "Stern" in page and "Roter Himmel" in page and "Heute" in page
    assert "Nur diese Folge" in page and "Ganze Staffel" in page and "Ganze Serie" in page
    assert "Film hinzufügen" in page
    assert web.calls[-1] == {"days": "30"}


def test_zeitraum_wird_an_den_host_gegeben(web):
    web.get("/new", params={"range": "7"})
    assert web.calls[-1] == {"days": "7"}
    web.get("/new", params={"range": "Quatsch"})
    assert web.calls[-1] == {"days": "30"}


def test_folge_hinzufuegen_und_rueckgaengig(web):
    r = add(web, "Stern", "datei")
    assert r.status_code == 303 and r.headers["location"] == "/new"
    conn = connect(web.app.state.settings.config_dir)
    assert [s.path for s in sel_mod.list_selections(conn)] == ["Stern/S02/e07.mkv"]
    page = web.get("/new").text
    assert "Wird geladen" in page and "Rückgängig" in page and "„Stern“ – Wird geladen." in page
    web.post("/new/undo", data={"share_id": 1, "key": "Stern", "back": "/new"})
    assert sel_mod.list_selections(conn) == []
    assert "Nur diese Folge" in web.get("/new").text


def test_staffel_und_serie_werden_abonniert(web):
    add(web, "Stern", "staffel")
    conn = connect(web.app.state.settings.config_dir)
    assert [s.path for s in sel_mod.list_selections(conn)] == ["Stern/S02"]
    assert "Staffel abonniert" in web.get("/new").text
    add(web, "Stern", "serie")
    assert [s.path for s in sel_mod.list_selections(conn)] == ["Stern"]
    assert "Serie abonniert" in web.get("/new").text


def test_film_wird_hinzugefuegt(web):
    add(web, "Roter Himmel", "film")
    conn = connect(web.app.state.settings.config_dir)
    assert [s.path for s in sel_mod.list_selections(conn)] == ["Roter Himmel"]


def test_schon_ueber_grossen_ordner_gewaehlt(web):
    web.post("/browse/toggle", data={"share_id": 1, "share_name": "Animes", "path": "", "back": "/library"})
    page = web.get("/new").text
    assert "Schon über einen größeren Ordner gewählt" in page and "Rückgängig" not in page
    web.post("/new/undo", data={"share_id": 1, "key": "Stern", "back": "/new"})
    assert "kommt von einem größeren Ordner" in web.get("/new").text
    conn = connect(web.app.state.settings.config_dir)
    assert [s.path for s in sel_mod.list_selections(conn)] == [""]  # nichts wurde entfernt


def test_nur_was_ich_noch_nicht_habe(web):
    add(web, "Stern", "serie")
    web.get("/new")  # Hinweis verbrauchen
    page = web.get("/new", params={"open": 1}).text
    assert "Roter Himmel" in page and "Rückgängig" not in page and "Stern" not in page


def test_bereich_der_nicht_passt_wird_abgelehnt(web):
    add(web, "Roter Himmel", "staffel")
    conn = connect(web.app.state.settings.config_dir)
    assert sel_mod.list_selections(conn) == []
    assert "nicht mehr neu oder passt nicht" in web.get("/new").text


def test_unbekannter_titel_und_boese_weiterleitung(web):
    assert add(web, "Gibts nicht", "serie").status_code == 303
    assert add(web, "Stern", "serie", back="https://boese.example/").headers["location"] == "/new"
    assert add(web, "Stern", "datei", back="/new?range=7").headers["location"] == "/new?range=7"


def test_ohne_host_und_host_fehler(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    assert "noch kein Host eingetragen" in c.get("/new").text
    assert c.post("/new/add", data={"share_id": 1, "key": "x", "scope": "serie"}).headers["location"] == "/settings"
    c.app.state.http_transport = fake_host()
    c.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    page = c.get("/new").text  # der Test-Host kennt /api/new nicht (404)
    assert "zu alt" in page


def test_namen_werden_escaped(web):
    transport, _ = host_with_new([nf("<script>x</script> y/e.mkv", 5, datetime.now(timezone.utc).strftime("%Y-%m-%d 08:00:00"))])
    web.app.state.http_transport = transport
    page = web.get("/new").text
    assert "<script>x" not in page and "&lt;script&gt;" in page


def test_token_wird_nicht_angezeigt(web):
    assert TOKEN not in web.get("/new").text


# --- Echter Host und echter Client zusammen --------------------------------------------

def test_echter_host_und_client_zusammen(tmp_path):
    """Ausgangslage -> neue Folge auf dem Host -> „Neu“ zeigt sie -> Staffel abonnieren -> Sync lädt sie."""
    import os
    import threading
    import time

    import uvicorn

    from app.config import Settings
    from app.host import clients as cl
    from app.host import shares as sh
    from app.main import create_app

    old = time.time() - 3600
    data = tmp_path / "hdata"

    def put(rel, content):
        f = data / "Animes" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(content)
        os.utime(f, (old, old))

    put("Stern/S01/e01.mkv", b"eins")
    hs = Settings(role="host", config_dir=tmp_path / "hcfg", data_dir=data, admin_password="x", watch_changes=False, scan_interval_hours=0)
    happ = create_app(hs)
    hconn = connect(hs.config_dir)
    share = sh.add_share(hconn, data, "Animes", "Animes")
    _, token = cl.create_client(hconn, "Papa", [share.id])
    happ.state.indexer.run_once()  # Ausgangslage
    put("Stern/S02/e01.mkv", b"neue folge")
    happ.state.indexer.run_once()
    server = uvicorn.Server(uvicorn.Config(happ, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    try:
        from fastapi.testclient import TestClient
        target = tmp_path / "ziel"
        target.mkdir()
        cs = Settings(role="client", config_dir=tmp_path / "ccfg", data_dir=target, admin_password=PASSWORD)
        c = TestClient(create_app(cs), follow_redirects=False)
        c.post("/login", data={"password": PASSWORD})
        c.post("/settings/connection", data={"url": url, "token": token})
        page = c.get("/new").text
        assert "Stern" in page and "e01.mkv" in page and "Ganze Staffel" in page
        assert "S01" not in page  # die Ausgangslage ist nicht neu
        c.post("/new/add", data={"share_id": share.id, "key": "Stern", "scope": "staffel", "back": "/new"})
        assert "Staffel abonniert" in c.get("/new").text
        c.post("/sync/start")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not (target / "Animes/Stern/S02/e01.mkv").exists():
            time.sleep(0.1)
        assert (target / "Animes/Stern/S02/e01.mkv").read_bytes() == b"neue folge"
        assert not (target / "Animes/Stern/S01").exists()  # nur die abonnierte Staffel
    finally:
        server.should_exit = True
        thread.join(10)
