import os
import re
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from app.client import connection as cm
from app.client import rules as rules_mod
from app.client import selection as sel_mod
from app.config import Settings
from app.db import connect
from app.host import clients as cl
from app.host import shares as sh
from app.main import create_app
from tests.conftest import PASSWORD

TOKEN = "tms_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdefg"

ANIMES = [
    ("Serien/Serie/Season 1/e01.mkv", 100), ("Serien/Serie/Season 1/e02.mkv", 200),
    ("Serien/Serie/Season 1/e01.nfo", 1), ("Serien/Serie/Season 2/e01.mkv", 400),
    ("Serien/Serie/Extras/trailer.mkv", 50), ("Serien/Serie/poster.jpg", 10),
    ("Serien/Serie 2/x.mkv", 7), ("Filme/film.mkv", 1000), ("readme.txt", 5),
]


def make_files(items):
    return [{"id": i + 1, "path": p, "size": s, "mtime_ns": 0, "hash": "h"} for i, (p, s) in enumerate(items)]


def fake_host(shares=None):
    """Attrappe des Hosts mit /api/manifest und /api/tree (rechnet wie der echte Host)."""
    shares = shares or {1: ("Animes", make_files(ANIMES))}

    def respond(request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        if path == "/api/health":
            return httpx.Response(200, json={"status": "ok", "role": "host", "version": "0.0.8"})
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"detail": "x"})
        if path == "/api/me":
            return httpx.Response(200, json={"client": "Papa", "shares": []})
        if path == "/api/manifest" and "share" not in params:
            return httpx.Response(200, json={"scanning": False, "shares": [
                {"id": sid, "name": name, "files": len(files), "bytes": sum(f["size"] for f in files), "pending": 0}
                for sid, (name, files) in shares.items()]})
        sid = int(params.get("share", 0))
        if sid not in shares:
            return httpx.Response(404, json={"detail": "x"})
        files = shares[sid][1]
        if path == "/api/manifest":
            after, limit = int(params.get("after", 0)), int(params.get("limit", 5000))
            rest = [f for f in files if f["id"] > after]
            page = rest[:limit]
            return httpx.Response(200, json={"files": page, "next": page[-1]["id"] if len(rest) > limit else None})
        if path == "/api/tree":
            rel = params.get("path", "")
            prefix = rel + "/" if rel else ""
            dirs, direct = {}, []
            for f in files:
                if not f["path"].startswith(prefix):
                    continue
                rest = f["path"][len(prefix):]
                if "/" in rest:
                    d = dirs.setdefault(rest.split("/")[0], [0, 0])
                    d[0] += 1
                    d[1] += f["size"]
                else:
                    direct.append({"name": rest, "size": f["size"]})
            if not dirs and not direct and rel:
                return httpx.Response(404, json={"detail": "x"})
            return httpx.Response(200, json={
                "share": {"id": sid, "name": shares[sid][0]}, "path": rel,
                "dirs": [{"name": n, "files": c[0], "bytes": c[1]} for n, c in sorted(dirs.items())],
                "files": direct, "files_total": len(direct)})
        return httpx.Response(404, json={"detail": "x"})

    return httpx.MockTransport(respond)


@pytest.fixture
def web(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    c.app.state.http_transport = fake_host()
    c.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    return c


def db_of(web):
    return connect(web.app.state.settings.config_dir)


def toggle(web, path, share_id=1, name="Animes", back="/browse"):
    return web.post("/browse/toggle", data={"share_id": share_id, "share_name": name, "path": path, "back": back})


# --- Zugang -----------------------------------------------------------------------

@pytest.mark.parametrize(
    "method,path",
    [("get", "/browse"), ("post", "/browse/toggle"), ("post", "/selection/1/delete"), ("get", "/rules"),
     ("post", "/rules/add"), ("post", "/rules/1/delete"), ("post", "/rules/limits"), ("post", "/rules/preview")],
)
def test_seiten_brauchen_login(make_client, method, path):
    r = getattr(make_client("client"), method)(path)
    assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_host_rolle_hat_diese_seiten_nicht(make_client):
    h = make_client("host")
    h.post("/login", data={"password": PASSWORD})
    assert h.get("/browse").status_code == 404 and h.get("/rules").status_code == 404


def test_menue(web):
    page = web.get("/").text
    for label in ("Bibliothek", "Einstellungen"):
        assert f">{label}<" in page
    assert 'href="/library"' in page
    assert ">Durchsuchen<" not in page and ">Regeln<" not in page  # stecken jetzt in der Bibliothek


# --- Durchsuchen -------------------------------------------------------------------

def test_ohne_host(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    page = c.get("/browse").text
    assert "noch kein Host eingetragen" in page and "Host einrichten" in page


def test_freigaben_werden_aufgelistet(web):
    page = web.get("/browse").text
    assert "Animes" in page and "9 Dateien" in page and "1,7 KB" in page
    assert "Noch nichts ausgewählt" in page


def test_ordner_oeffnen_und_navigieren(web):
    page = web.get("/browse", params={"share": 1}).text
    assert "Serien" in page and "Filme" in page and "readme.txt" in page
    assert page.count('class="crumbs"') == 1
    assert "1 Datei ·" in page and "1 Dateien" not in page  # „Filme“ hat genau eine Datei

    page = web.get("/browse", params={"share": 1, "path": "Serien/Serie"}).text
    for name in ("Season 1", "Season 2", "Extras", "poster.jpg"):
        assert name in page
    assert "Serie 2" not in page  # anderer Ordner
    assert 'href="/browse?share=1&amp;path=Serien/Serie/Season%201"' in page
    assert "Diesen ganzen Ordner synchronisieren" in page


def test_anhaken_und_abhaken(web):
    r = toggle(web, "Serien/Serie", back="/browse?share=1&path=Serien")
    assert r.status_code == 303 and r.headers["location"] == "/browse?share=1&path=Serien"
    page = web.get("/browse", params={"share": 1, "path": "Serien"}).text
    assert "wird synchronisiert" in page and "cbox-selected" in page and "ausgewählt" in page

    web.get("/browse")  # Hinweis verbrauchen
    assert "Serien/Serie" in web.get("/browse").text  # steht unter „Deine Auswahl“

    toggle(web, "Serien/Serie")
    assert sel_mod.list_selections(db_of(web)) == []
    assert "nicht mehr synchronisiert" in web.get("/browse").text


def test_zustaende_in_der_anzeige(web):
    toggle(web, "Serien/Serie/Season 1")
    root = web.get("/browse", params={"share": 1}).text
    assert "cbox-partial" in root and "enthält Auswahl" in root  # Serien enthält Auswahl
    inner = web.get("/browse", params={"share": 1, "path": "Serien/Serie/Season 1"}).text
    assert "Diesen ganzen Ordner synchronisieren" in inner and "cbox-selected" in inner


def test_untergeordnet_ist_schon_gewaehlt(web):
    toggle(web, "Serien/Serie")
    toggle(web, "Serien/Serie/Season 1")
    page = web.get("/browse", params={"share": 1, "path": "Serien/Serie"}).text
    assert "schon zu einem gewählten übergeordneten Ordner" in page
    assert [s.path for s in sel_mod.list_selections(db_of(web))] == ["Serien/Serie"]
    assert "cbox-inherited" in page and "über übergeordneten Ordner" in page


def test_ganze_freigabe_waehlen(web):
    toggle(web, "")
    assert [(s.share_name, s.path) for s in sel_mod.list_selections(db_of(web))] == [("Animes", "")]
    assert "cbox-selected" in web.get("/browse").text


def test_auswahl_entfernen_ueber_die_liste(web):
    toggle(web, "Filme")
    sid = sel_mod.list_selections(db_of(web))[0].id
    r = web.post(f"/selection/{sid}/delete", data={"back": "/browse"})
    assert r.status_code == 303
    assert sel_mod.list_selections(db_of(web)) == []
    assert "Die Auswahl wurde entfernt" in web.get("/browse").text


@pytest.mark.parametrize("back,expected", [
    ("https://boese.example/", "/browse"), ("//boese.example", "/browse"), ("/rules", "/browse"),
    ("/browse\\evil", "/browse"), ("/browse?share=1&path=Filme", "/browse?share=1&path=Filme"),
])
def test_weiterleitung_bleibt_im_durchsuchen(web, back, expected):
    r = toggle(web, "Filme", back=back)
    assert r.headers["location"] == expected


def test_ungueltiger_pfad_beim_anhaken(web):
    r = toggle(web, "../etc")
    assert r.status_code == 303
    assert "nicht aus dem Datenordner" in web.get("/browse").text
    assert sel_mod.list_selections(db_of(web)) == []


def test_host_fehler_werden_angezeigt(web):
    web.app.state.http_transport = httpx.MockTransport(lambda r: httpx.Response(401, json={"detail": "x"}))
    page = web.get("/browse").text
    assert "lehnt den Token ab" in page and "Noch einmal versuchen" in page

    def boom(request):
        raise httpx.ConnectError("[Errno 111] Connection refused")

    web.app.state.http_transport = httpx.MockTransport(boom)
    assert "abgelehnt" in web.get("/browse", params={"share": 1}).text


def test_unbekannter_ordner(web):
    page = web.get("/browse", params={"share": 1, "path": "gibt-es-nicht"}).text
    assert "gibt es beim Host nicht" in page
    assert "gibt es beim Host nicht" in web.get("/browse", params={"share": 99}).text


def test_namen_werden_escaped(web):
    web.app.state.http_transport = fake_host({1: ('<script>alert(1)</script>', make_files([("<b>x</b>/y.mkv", 1)]))})
    page = web.get("/browse").text + web.get("/browse", params={"share": 1}).text
    assert "<script>alert(1)</script>" not in page and "<b>x</b>" not in page


def test_token_wird_nicht_angezeigt(web):
    toggle(web, "Filme")
    for path in ("/browse", "/rules", "/"):
        assert TOKEN not in web.get(path).text


# --- Regeln ------------------------------------------------------------------------

def test_regel_hinzufuegen_und_loeschen(web):
    r = web.post("/rules/add", data={"kind": "exclude", "pattern": "*/Extras/*"})
    assert r.status_code == 303
    page = web.get("/rules").text
    assert "*/Extras/*" in page and "Ausschließen" in page and "wurde hinzugefügt" in page
    rule = rules_mod.list_rules(db_of(web))[0]
    web.post(f"/rules/{rule.id}/delete")
    assert rules_mod.list_rules(db_of(web)) == []
    assert "Die Regel wurde gelöscht" in web.get("/rules").text


@pytest.mark.parametrize("kind,pattern,message", [("exclude", "", "Muster eingeben"), ("quatsch", "*.mkv", "Einschließen"), ("exclude", "x" * 201, "ungültig")])
def test_regel_fehler(web, kind, pattern, message):
    r = web.post("/rules/add", data={"kind": kind, "pattern": pattern})
    assert r.status_code == 400 and message in r.text
    assert rules_mod.list_rules(db_of(web)) == []


def test_doppelte_regel_behaelt_eingabe(web):
    web.post("/rules/add", data={"kind": "exclude", "pattern": "*.nfo"})
    r = web.post("/rules/add", data={"kind": "exclude", "pattern": "*.NFO"})
    assert r.status_code == 400 and "schon" in r.text and 'value="*.NFO"' in r.text


def test_grenzen_speichern(web):
    r = web.post("/rules/limits", data={"file_types": "MKV, .srt", "max_size_gb": "2,5"})
    assert r.status_code == 303
    page = web.get("/rules").text
    assert 'value="mkv, srt"' in page and 'value="2,5"' in page and "wurden gespeichert" in page
    web.post("/rules/limits", data={"file_types": "", "max_size_gb": ""})
    page = web.get("/rules").text
    assert 'id="file_types" name="file_types" type="text" value=""' in page


def test_grenzen_fehler(web):
    r = web.post("/rules/limits", data={"file_types": "mkv", "max_size_gb": "viel"})
    assert r.status_code == 400 and "Zahl in GB" in r.text and 'value="viel"' in r.text
    assert rules_mod.get_types(db_of(web)) == []


def test_regel_muster_wird_escaped(web):
    web.post("/rules/add", data={"kind": "exclude", "pattern": '<script>alert(1)</script>'})
    assert "<script>alert(1)</script>" not in web.get("/rules").text


# --- Vorschau ----------------------------------------------------------------------

def preview(web):
    r = web.post("/rules/preview")
    assert r.status_code == 200
    return r.text


def test_vorschau_braucht_host_und_auswahl(make_client, web, tmp_path):
    assert "noch kein Ordner ausgewählt" in preview(web)
    c = make_client("client", config=tmp_path / "ohne-host")
    c.post("/login", data={"password": PASSWORD})
    assert "noch kein Host eingetragen" in preview(c)


def test_vorschau_rechnet_mit_regeln(web):
    toggle(web, "Serien/Serie")
    page = preview(web)  # ohne Regeln: alles in Serie (5 Dateien, nicht „Serie 2“)
    assert "Würde geladen" in page and "6 Dateien" in page and "761 B" in page

    web.post("/rules/add", data={"kind": "exclude", "pattern": "*/Extras/*"})
    web.post("/rules/add", data={"kind": "exclude", "pattern": "*.nfo"})
    web.post("/rules/limits", data={"file_types": "mkv", "max_size_gb": ""})
    page = preview(web)
    assert "3 Dateien" in page  # e01, e02, Season 2/e01
    assert "700 B" in page
    assert "durch Ausschluss-Regeln" in page and "wegen des Dateityps" in page
    assert "Ausgeschlossen durch die Regel" in page and "Serien/Serie/Extras/trailer.mkv" in page


def test_vorschau_groessenlimit(web):
    toggle(web, "Serien/Serie")
    web.post("/rules/limits", data={"file_types": "", "max_size_gb": "0,0000001"})  # ca. 107 Bytes
    page = preview(web)
    assert "wegen der Dateigröße" in page


def test_vorschau_fehlende_freigabe_und_hostfehler(web):
    toggle(web, "Filme")
    web.app.state.http_transport = fake_host({2: ("Andere", make_files([("a.mkv", 1)]))})
    assert "gibt es beim Host nicht mehr" in preview(web)
    web.app.state.http_transport = httpx.MockTransport(lambda r: httpx.Response(401, json={"detail": "x"}))
    assert "lehnt den Token ab" in preview(web)


def test_dashboard_zeigt_auswahl(web):
    toggle(web, "Filme")
    web.post("/rules/add", data={"kind": "exclude", "pattern": "*.nfo"})
    page = web.get("/").text
    assert "1 Auswahl" in page and "1 Regel" in page


# --- Echter Durchlauf gegen einen laufenden Host --------------------------------------

@pytest.fixture
def live_host(tmp_path: Path):
    data = tmp_path / "hdata"
    for rel, size in ANIMES:
        f = data / "Animes" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x" * size)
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
    yield type("Live", (), dict(url=f"http://127.0.0.1:{port}", token=token, share_id=share.id))
    server.should_exit = True
    thread.join(10)


def test_echter_durchlauf(make_client, live_host):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    c.post("/settings/connection", data={"url": live_host.url, "token": live_host.token})

    root = c.get("/browse").text
    assert "Animes" in root and "9 Dateien" in root
    page = c.get("/browse", params={"share": live_host.share_id, "path": "Serien/Serie"}).text
    for name in ("Season 1", "Season 2", "Extras", "poster.jpg"):
        assert name in page
    assert "Serie 2" not in page

    c.post("/browse/toggle", data={"share_id": live_host.share_id, "share_name": "Animes", "path": "Serien/Serie"})
    c.post("/rules/add", data={"kind": "exclude", "pattern": "*/Extras/*"})
    c.post("/rules/limits", data={"file_types": "mkv", "max_size_gb": ""})
    page = preview(c)
    assert "3 Dateien" in page and "700 B" in page


# --- Bibliothek --------------------------------------------------------------------

def test_bibliothek_braucht_login(make_client):
    r = make_client("client").get("/library")
    assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_bibliothek_nur_im_client(make_client):
    h = make_client("host")
    h.post("/login", data={"password": PASSWORD})
    assert h.get("/library").status_code == 404


def test_bibliothek_ohne_host(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    assert "noch kein Host eingetragen" in c.get("/library").text


def test_bibliothek_zeigt_oberste_ordner_als_titel(web):
    page = web.get("/library").text
    for title in ("Serien", "Filme"):
        assert f'<div class="nm" title="{title}">' in page
    assert "Serie 2" not in page  # liegt unter „Serien“, ist kein eigener Titel
    assert "✓ Ausgewählt" not in page and ">Synchronisieren<" in page


def test_bibliothek_suche_ignoriert_gross_und_kleinschreibung(web):
    page = web.get("/library", params={"q": "FILM"}).text
    assert 'title="Filme"' in page and 'title="Serien"' not in page
    assert "Nichts gefunden" in web.get("/library", params={"q": "gibtsnicht"}).text


def test_bibliothek_anhaken_und_nur_ausgewaehlte(web):
    r = toggle(web, "Filme", back="/library?show=gewaehlt")
    assert r.status_code == 303 and r.headers["location"] == "/library?show=gewaehlt"
    page = web.get("/library", params={"show": "gewaehlt"}).text
    assert 'title="Filme"' in page and 'title="Serien"' not in page and "✓ Ausgewählt" in page
    assert "Nur ausgewählte (1)" in page
    toggle(web, "Filme")
    assert "Nichts gefunden" in web.get("/library", params={"show": "gewaehlt"}).text


def test_bibliothek_ganze_freigabe_gewaehlt(web):
    toggle(web, "")
    page = web.get("/library").text
    assert page.count("✓ Über Freigabe") == 2


def test_bibliothek_teilweise_gewaehlt(web):
    toggle(web, "Serien/Serie/Season 1")
    assert "Teilweise gewählt" in web.get("/library").text


def test_bibliothek_mehrere_freigaben_haben_filter():
    from app.client import library_routes as lib
    from app.client import selection as sel
    ms = [{"id": 1, "name": "Animes"}, {"id": 2, "name": "Filme IRL"}]
    trees = {1: {"dirs": [{"name": "A", "files": 1, "bytes": 1}]}, 2: {"dirs": [{"name": "B", "files": 1, "bytes": 2}]}}
    titles = lib.build_titles(ms, trees, [])
    assert [t["name"] for t in titles] == ["A", "B"]
    assert [t["name"] for t in lib.filter_titles(titles, "", 2, "alle")] == ["B"]
    chosen = [sel.Selection(1, 1, "Animes", "A")]
    assert [t["name"] for t in lib.filter_titles(lib.build_titles(ms, trees, chosen), "", None, "gewaehlt")] == ["A"]


def test_poster_farbe_ist_stabil():
    from app.client.library_routes import poster_class
    assert poster_class("Sternenhafen") == poster_class("sternenhafen")
    assert all(poster_class(n) in {f"g{i}" for i in range(1, 11)} for n in ("a", "Ünïcode ✓", ""))


def test_bibliothek_escaped_titel():
    from app.client import library_routes as lib
    titles = lib.build_titles([{"id": 1, "name": "Animes"}], {1: {"dirs": [{"name": "<b>fett</b>", "files": 1, "bytes": 5}]}}, [])
    assert titles[0]["url"] == "/browse?share=1&path=%3Cb%3Efett%3C/b%3E"


def test_bibliothek_such_xss(web):
    page = web.get("/library", params={"q": '"><script>alert(1)</script>'}).text
    assert "<script>alert(1)" not in page


def test_bibliothek_host_fehler(web):
    def boom(request):
        return httpx.Response(500, json={"detail": "kaputt"})
    web.app.state.http_transport = httpx.MockTransport(boom)
    assert web.get("/library").status_code == 200


def test_weiterleitung_in_die_bibliothek_ist_erlaubt(web):
    r = toggle(web, "Filme", back="/library?q=x")
    assert r.headers["location"] == "/library?q=x"
    assert toggle(web, "Filme", back="/library//evil").headers["location"] == "/browse"


def test_unterseiten_halten_bibliothek_im_menue_hervorgehoben(web):
    for url in ("/browse", "/rules", "/library"):
        page = web.get(url).text
        assert re.search(r'class="nav-item active" href="/library"', page), url


def test_bibliothek_seite_escaped_titel(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    c.app.state.http_transport = fake_host({1: ("Animes", make_files([("<b>fett/e.mkv", 5)]))})
    c.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    page = c.get("/library").text
    assert "<b>fett" not in page and "&lt;b&gt;fett" in page


# --- Einzelne Dateien auswählen -----------------------------------------------------------

def test_dateien_haben_ein_kaestchen(web):
    page = web.get("/browse", params={"share": 1, "path": "Serien/Serie/Season 1"}).text
    assert "Dateien in diesem Ordner (3)" in page
    assert page.count('name="path" value="Serien/Serie/Season 1/e01.mkv"') == 1
    assert "einzelne Datei" in page


def test_einzelne_datei_anhaken_und_abhaken(web):
    folder = "Serien/Serie/Season 1"
    back = f"/browse?share=1&path={folder}"
    r = toggle(web, f"{folder}/e01.mkv", back=back)
    assert r.status_code == 303
    page = web.get("/browse", params={"share": 1, "path": folder}).text
    assert "cbox-selected" in page and "ausgewählt" in page
    assert page.count("cbox-selected") == 1  # nur diese eine Datei
    assert [s.path for s in sel_mod.list_selections(db_of(web))] == [f"{folder}/e01.mkv"]
    # im übergeordneten Ordner steht jetzt „enthält Auswahl“
    assert "enthält Auswahl" in web.get("/browse", params={"share": 1, "path": "Serien/Serie"}).text
    toggle(web, f"{folder}/e01.mkv", back=back)
    assert sel_mod.list_selections(db_of(web)) == []


def test_datei_unter_gewaehltem_ordner_ist_geerbt(web):
    toggle(web, "Serien/Serie/Season 1")
    page = web.get("/browse", params={"share": 1, "path": "Serien/Serie/Season 1"}).text
    assert page.count("cbox-inherited") == 3 and page.count("cbox-selected") == 1  # drei Dateien erben, der Ordner ist gewählt
    assert "über übergeordneten Ordner" in page
    r = toggle(web, "Serien/Serie/Season 1/e02.mkv", back="/browse")
    assert "gehört schon zu einem gewählten übergeordneten Ordner" in web.get("/browse").text
    assert [s.path for s in sel_mod.list_selections(db_of(web))] == ["Serien/Serie/Season 1"]


def test_ordner_waehlen_ersetzt_einzelne_dateien(web):
    folder = "Serien/Serie/Season 1"
    toggle(web, f"{folder}/e01.mkv")
    toggle(web, f"{folder}/e02.mkv")
    toggle(web, folder)
    assert [s.path for s in sel_mod.list_selections(db_of(web))] == [folder]


def test_dateiname_wird_escaped(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    c.app.state.http_transport = fake_host({1: ("Animes", make_files([("Ordner/<i>x.mkv", 5)]))})
    c.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    page = c.get("/browse", params={"share": 1, "path": "Ordner"}).text
    assert "<i>x" not in page and "&lt;i&gt;x" in page


def test_einzelne_datei_zeigt_titel_in_der_bibliothek_als_teilweise(web):
    toggle(web, "Serien/Serie/Season 1/e01.mkv")
    assert "Teilweise gewählt" in web.get("/library").text
