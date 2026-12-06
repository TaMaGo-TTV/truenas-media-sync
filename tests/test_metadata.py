"""Phase 4a: Metadaten vom Host (AniList, TMDB) mit Attrappen, die so antworten wie die echten Dienste."""

import json
import os
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.db import connect
from app.host import clients as cl
from app.host import metadata as md
from app.host import shares as sh
from tests.conftest import PASSWORD

JPEG = b"\xff\xd8\xff\xe0" + b"jpegdaten" * 50
PNG = b"\x89PNG\r\n\x1a\n" + b"png" * 50
TMDB_KEY = "abcdef1234567890SECRETKEY"


def ani(id, romaji, english=None, fmt="TV", year=2019, genres=("Comedy",), adult=False, desc="Eine Beschreibung.<br><br>(Quelle)",
        cover="https://s4.anilist.co/file/anilistcdn/media/anime/cover/medium/bx1.jpg", synonyms=()):
    return {"id": id, "title": {"romaji": romaji, "english": english, "native": "名前"}, "format": fmt, "seasonYear": year,
            "genres": list(genres), "isAdult": adult, "description": desc, "coverImage": {"large": cover}, "synonyms": list(synonyms)}


ANILIST = {
    "Kaguya-sama": [ani(101921, "Kaguya-sama wa Kokurasetai", "Kaguya-sama: Love is War", synonyms=["Kaguya Wants to be Confessed To"]),
                    ani(5, "Kaguya-sama Movie", fmt="MOVIE")],
    "To Love-Ru": [ani(1, "To LOVE-Ru", "To Love Ru", year=2008, genres=["Comedy", "Ecchi", "Romance"])],
    "Nachtzug 9": [ani(2, "Nachtzug 9", genres=["Drama"], adult=True)],
    "Roter Himmel": [ani(3, "Roter Himmel", fmt="MOVIE", year=2023)],
}


class Services:
    """Attrappe für AniList, TMDB und die Bild-Server. Merkt sich alle Anfragen."""

    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.ani_status = 200
        self.tmdb_status = 200
        self.cover = JPEG
        self.cover_hosts: list[str] = []

    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        host, path = request.url.host, request.url.path
        if host == "graphql.anilist.co":
            if self.ani_status != 200:
                return httpx.Response(self.ani_status, json={})
            body = json.loads(request.content)
            v = body["variables"]
            if "id" in v:
                found = [m for items in ANILIST.values() for m in items if m["id"] == v["id"]]
                return httpx.Response(200, json={"data": {"Media": found[0] if found else None}})
            term = v["s"]
            return httpx.Response(200, json={"data": {"Page": {"media": next((m for k, m in ANILIST.items() if k.lower() in term.lower() or term.lower() in k.lower()), [])}}})
        if host == "api.themoviedb.org":
            if self.tmdb_status != 200:
                return httpx.Response(self.tmdb_status, json={"status_message": f"Invalid API key: {request.url}"})
            if path == "/3/search/multi":
                q = request.url.params["query"].lower()
                if "himmel" in q:
                    return httpx.Response(200, json={"results": [
                        {"media_type": "person", "id": 9, "name": "Himmel"},
                        {"media_type": "movie", "id": 603, "title": "Roter Himmel", "original_title": "Roter Himmel", "release_date": "2023-04-20",
                         "overview": "Ein Film.", "poster_path": "/abc.jpg", "adult": False}]})
                if "nacht" in q:
                    return httpx.Response(200, json={"results": [{"media_type": "tv", "id": 1399, "name": "Nachtzug 9", "original_name": "Night Train 9",
                                                               "first_air_date": "2019-01-01", "overview": "Serie", "poster_path": "/xyz.jpg"}]})
                return httpx.Response(200, json={"results": []})
            if path == "/3/movie/603":
                return httpx.Response(200, json={"id": 603, "title": "Roter Himmel", "adult": False, "genres": [{"id": 1, "name": "Drama"}],
                    "release_date": "2023-04-20", "release_dates": {"results": [
                        {"iso_3166_1": "US", "release_dates": [{"certification": "R"}]},
                        {"iso_3166_1": "DE", "release_dates": [{"certification": ""}, {"certification": "12"}]}]}})
            if path == "/3/tv/1399":
                return httpx.Response(200, json={"id": 1399, "name": "Nachtzug 9", "genres": [{"id": 2, "name": "Krimi"}],
                    "first_air_date": "2019-01-01", "content_ratings": {"results": [{"iso_3166_1": "DE", "rating": "18"}]}})
            return httpx.Response(404, json={})
        if host in ("s4.anilist.co", "image.tmdb.org"):
            self.cover_hosts.append(host)
            return httpx.Response(200, content=self.cover, headers={"content-type": "image/jpeg"})
        return httpx.Response(500)


@pytest.fixture
def svc():
    return Services()


@pytest.fixture
def host(make_client, data_dir: Path, svc):
    for rel in ("Animes/Kaguya-sama/S01/e01.mkv", "Animes/To Love-Ru/e01.mkv", "Animes/Unbekannt Xyz/e01.mkv",
                "Animes/Nachtzug 9/e01.mkv", "Filme IRL/Roter Himmel (2023)/film.mkv", "Animes/lose.mkv"):
        p = data_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        os.utime(p, (time.time() - 3600,) * 2)
    admin = make_client("host")
    admin.post("/login", data={"password": PASSWORD})
    admin.post("/shares", data={"name": "Animes", "path": "Animes"})
    admin.post("/shares", data={"name": "Filme", "path": "Filme IRL"})
    admin.app.state.indexer.run_once()
    admin.app.state.meta_transport = svc.transport()
    conn = connect(admin.app.state.settings.config_dir)
    ids = {s.name: s.id for s in sh.list_shares(conn)}
    _, token = cl.create_client(conn, "Papa", [ids["Animes"]])
    conn.close()
    api = TestClient(admin.app, follow_redirects=False)
    api.headers.update({"Authorization": f"Bearer {token}"})
    worker = admin.app.state.metadata
    worker.pause = 0
    db = lambda: connect(admin.app.state.settings.config_dir)  # noqa: E731
    return type("H", (), dict(admin=admin, api=api, ids=ids, worker=worker, db=db, svc=svc, cfg=admin.app.state.settings.config_dir))


def enable(host, share="Animes", source="anilist"):
    conn = host.db()
    md.set_source(conn, host.ids[share], source)
    conn.close()


def rows(host):
    conn = host.db()
    return {r["folder"]: r for r in conn.execute("SELECT * FROM media_titles")}


# --- Reine Helfer --------------------------------------------------------------------

@pytest.mark.parametrize("folder,title,year", [
    ("Mondhaus (2019)", "Mondhaus", 2019), ("Die Letzte Linie [1080p] (2021)", "Die Letzte Linie", 2021),
    ("Roter.Himmel.2023", "Roter Himmel 2023", None), ("Kaguya-sama", "Kaguya-sama", None), ("(2019)", "(2019)", 2019)])
def test_clean_title(folder, title, year):
    assert md.clean_title(folder) == (title, year)


def test_aehnlichkeit_und_auswahl():
    assert md.similarity("Kaguya-sama", "kaguya sama") == 1.0
    assert md.similarity("", "x") == 0.0
    cands = [md.Candidate("anilist", "1", "serie", "Ganz Anderes"), md.Candidate("anilist", "2", "serie", "Sternenhafen", year=2020)]
    assert md.choose(cands, "Sternenhafen", None).source_id == "2"
    assert md.choose(cands, "Zzzzz Qqqq", None) is None
    assert md.choose([], "x", None) is None


def test_kurzer_ordnername_trifft_den_langen_titel_und_die_reihenfolge_entscheidet():
    serie = md.Candidate("anilist", "1", "serie", "Kaguya-sama wa Kokurasetai")
    film = md.Candidate("anilist", "2", "film", "Kaguya-sama Movie")
    assert md.choose([serie, film], "Kaguya-sama", None).source_id == "1"
    assert md.choose([film, serie], "Kaguya-sama", None).source_id == "2"  # Reihenfolge des Dienstes zählt
    assert md.choose([serie, film], "Kaguya-sama Movie", None).source_id == "2"  # genauer Treffer schlägt Vorrang
    assert md.similarity("abc", "abc def") < md.PREFIX_SCORE  # zu kurze Namen zählen nicht als Anfang


def test_hauptname_schlaegt_synonym():
    werbung = md.Candidate("anilist", "1", "serie", "Suntory Minami Alps", year=2016, names=["Kimi no Na wa."])
    film = md.Candidate("anilist", "2", "film", "Your Name.", original="Kimi no Na wa.", year=2016)
    assert md.choose([werbung, film], "Kimi no Na wa", 2016).source_id == "2"
    assert md.choose([werbung], "Kimi no Na wa", 2016).source_id == "1"  # sonst ist das Synonym immer noch gut genug


def test_jahr_hilft_bei_gleichem_namen():
    a = md.Candidate("tmdb", "movie/1", "film", "Dune", year=1984)
    b = md.Candidate("tmdb", "movie/2", "film", "Dune", year=2021)
    assert md.choose([a, b], "Dune", 2021).source_id == "movie/2"


def test_html_wird_entfernt():
    assert md.strip_html("Hallo<br><br>Welt &amp; <i>mehr</i>") == "Hallo\n\nWelt & mehr"
    assert len(md.strip_html("a" * 5000)) == md.MAX_OVERVIEW


@pytest.mark.parametrize("data,kind", [(JPEG, "image/jpeg"), (PNG, "image/png"), (b"RIFF1234WEBPxxxx", "image/webp"), (b"<html>", None), (b"", None)])
def test_bildtyp(data, kind):
    assert md.image_type(data) == kind


def test_schluessel_pruefung():
    assert md.valid_key(TMDB_KEY) and md.valid_key("eyJhbGciOi.JIUzI1NiJ9.abc-def")
    for bad in ("", "kurz", "mit leerzeichen und mehr", "a" * 3000, "schlüssel123456"):
        assert not md.valid_key(bad)
    assert md.key_hint("abcdefgh") == "efgh" and md.key_hint("") == ""


# --- Abgleich mit AniList -----------------------------------------------------------------

def test_anilist_abgleich(host):
    enable(host)
    status = host.worker.run_once()
    assert status["running"] is False and "gefunden" in status["message"]
    r = rows(host)
    assert set(r) == {"Kaguya-sama", "To Love-Ru", "Unbekannt Xyz", "Nachtzug 9"}  # „lose.mkv“ liegt direkt in der Freigabe: kein Titel
    k = r["Kaguya-sama"]
    assert (k["status"], k["source"], k["source_id"], k["kind"], k["year"]) == ("ok", "anilist", "101921", "serie", 2019)
    assert k["title"] == "Kaguya-sama: Love is War" and k["overview"] == "Eine Beschreibung.\n\n(Quelle)"
    assert json.loads(k["genres"]) == ["Comedy"] and k["adult"] == 0 and k["ecchi"] == 0
    assert r["To Love-Ru"]["ecchi"] == 1 and r["To Love-Ru"]["adult"] == 0
    assert r["Nachtzug 9"]["adult"] == 1
    assert r["Unbekannt Xyz"]["status"] == "none"
    assert (host.cfg / "posters" / k["poster"]).read_bytes() == JPEG


def test_anilist_film_wird_erkannt(host):
    enable(host)
    conn = host.db()
    md.save(conn, host.ids["Animes"], "x", None, None, status="none")
    r = rows(host)
    cand = md._ani_candidate(ANILIST["Kaguya-sama"][1])
    assert cand.kind == "film"


def test_ohne_quelle_wird_nichts_abgefragt(host):
    host.worker.run_once()
    assert host.svc.calls == [] and rows(host) == {}


def test_zweiter_durchlauf_fragt_nicht_noch_einmal(host):
    enable(host)
    host.worker.run_once()
    n = len(host.svc.calls)
    host.worker.run_once()
    assert len(host.svc.calls) == n


def test_nichts_gefunden_wird_nach_einer_woche_wiederholt(host):
    enable(host)
    host.worker.run_once()
    conn = host.db()
    conn.execute("UPDATE media_titles SET checked_at = '2000-01-01 00:00:00' WHERE folder = 'Unbekannt Xyz'")
    conn.commit()
    before = len(host.svc.calls)
    host.worker.run_once()
    assert len(host.svc.calls) == before + 1


def test_von_hand_gesetzte_werden_nie_ueberschrieben(host):
    enable(host)
    host.worker.run_once()
    host.worker.fix(host.ids["Animes"], "Unbekannt Xyz", "anilist", "101921")
    conn = host.db()
    conn.execute("UPDATE media_titles SET checked_at = '2000-01-01 00:00:00'")
    conn.commit()
    host.worker.run_once()
    r = rows(host)["Unbekannt Xyz"]
    assert (r["status"], r["manual"], r["source_id"]) == ("ok", 1, "101921")


def test_dienst_nicht_erreichbar_bricht_ab_und_merkt_den_fehler(host):
    enable(host)
    host.svc.ani_status = 500
    status = host.worker.run_once()
    r = rows(host)
    assert r and all(x["status"] == "error" for x in r.values())
    assert "HTTP 500" in status["message"]
    host.svc.ani_status = 200
    host.worker.run_once()  # sofort wiederholt wird nicht (1 Stunde Pause)
    assert all(x["status"] == "error" for x in rows(host).values())


def test_fehler_wird_nach_einer_stunde_wiederholt(host):
    enable(host)
    host.svc.ani_status = 500
    host.worker.run_once()
    conn = host.db()
    conn.execute("UPDATE media_titles SET checked_at = '2000-01-01 00:00:00'")
    conn.commit()
    host.svc.ani_status = 200
    host.worker.run_once()
    assert rows(host)["Kaguya-sama"]["status"] == "ok"


def test_ratenbegrenzung_bricht_den_durchlauf_ab(host):
    enable(host)
    host.svc.ani_status = 429
    status = host.worker.run_once()
    assert "bremst" in status["message"] and len(rows(host)) == 1  # nur der erste Titel, dann Schluss


# --- TMDB ----------------------------------------------------------------------------------

def tmdb_on(host):
    conn = host.db()
    md.set_setting(conn, md.KEY_SETTING, TMDB_KEY)
    md.set_source(conn, host.ids["Filme"], "tmdb")
    conn.close()


def test_tmdb_film_mit_altersfreigabe(host):
    tmdb_on(host)
    host.worker.run_once()
    r = rows(host)["Roter Himmel (2023)"]
    assert (r["status"], r["source"], r["source_id"], r["kind"], r["year"]) == ("ok", "tmdb", "movie/603", "film", 2023)
    assert r["rating"] == "FSK 12" and r["adult"] == 0 and json.loads(r["genres"]) == ["Drama"]
    assert r["poster"] and "image.tmdb.org" in host.svc.cover_hosts


def test_tmdb_serie_fsk_18_ist_18plus(host):
    tmdb_on(host)
    enable(host, "Animes", "tmdb")
    host.worker.run_once()
    r = rows(host)["Nachtzug 9"]
    assert (r["source_id"], r["rating"], r["adult"], r["kind"]) == ("tv/1399", "FSK 18", 1, "serie")


def test_tmdb_ohne_schluessel(host):
    conn = host.db()
    md.set_source(conn, host.ids["Filme"], "tmdb")
    conn.close()
    host.worker.run_once()
    assert rows(host)["Roter Himmel (2023)"]["error"] == "Kein TMDB-Schlüssel eingetragen."
    assert not [c for c in host.svc.calls if c.url.host == "api.themoviedb.org"]


def test_tmdb_schluessel_taucht_nirgends_auf(host):
    tmdb_on(host)
    host.svc.tmdb_status = 401
    status = host.worker.run_once()
    assert "lehnt den Schlüssel ab" in status["message"]
    dump = json.dumps(status) + json.dumps([dict(r) for r in rows(host).values()], default=str)
    assert TMDB_KEY not in dump
    page = host.admin.get("/settings").text
    assert TMDB_KEY not in page and "…" + TMDB_KEY[-4:] in page


def test_langer_token_geht_als_header(host):
    token = "eyJhbGciOiJIUzI1NiJ9.eyJhdWQiOiJ4In0.signatur_abc"
    conn = host.db()
    md.set_setting(conn, md.KEY_SETTING, token)
    md.set_source(conn, host.ids["Filme"], "tmdb")
    conn.close()
    host.worker.run_once()
    call = next(c for c in host.svc.calls if c.url.host == "api.themoviedb.org")
    assert call.headers["authorization"] == f"Bearer {token}" and "api_key" not in str(call.url)


def test_kurzer_schluessel_geht_als_parameter(host):
    tmdb_on(host)
    host.worker.run_once()
    call = next(c for c in host.svc.calls if c.url.host == "api.themoviedb.org")
    assert call.url.params["api_key"] == TMDB_KEY and "authorization" not in call.headers


# --- Poster-Sicherheit ----------------------------------------------------------------------

def test_poster_nur_von_den_beiden_diensten(host):
    http = httpx.Client(transport=host.svc.transport())
    d = host.cfg / "p"
    assert md.download_poster(http, "https://boese.example/a.jpg", d, "a.img") is None
    assert md.download_poster(http, "http://s4.anilist.co/a.jpg", d, "a.img") is None  # kein https
    assert md.download_poster(http, "https://s4.anilist.co.boese.example/a.jpg", d, "a.img") is None
    assert md.download_poster(http, "https://s4.anilist.co/a.jpg", d, "a.img") == "a.img"
    assert not host.svc.cover_hosts[1:]  # nur der eine erlaubte Abruf ging raus


def test_kein_bild_wird_nicht_gespeichert(host):
    host.svc.cover = b"<html>kein bild</html>"
    enable(host)
    host.worker.run_once()
    r = rows(host)["Kaguya-sama"]
    assert r["status"] == "ok" and r["poster"] is None
    assert not (host.cfg / "posters").exists() or not list((host.cfg / "posters").iterdir())


def test_zu_grosses_bild_wird_abgelehnt(host):
    host.svc.cover = JPEG + b"0" * md.MAX_POSTER
    http = httpx.Client(transport=host.svc.transport())
    assert md.download_poster(http, "https://s4.anilist.co/a.jpg", host.cfg / "p", "a.img") is None


# --- Die Schnittstelle für Clients ------------------------------------------------------------

def test_api_meta_und_poster(host):
    enable(host)
    host.worker.run_once()
    body = host.api.get("/api/meta", params={"share": host.ids["Animes"]}).json()
    by = {t["folder"]: t for t in body["titles"]}
    assert set(by) == {"Kaguya-sama", "To Love-Ru", "Nachtzug 9"}  # „nichts gefunden“ fehlt
    assert by["To Love-Ru"]["ecchi"] is True and by["Nachtzug 9"]["adult"] is True
    assert by["Kaguya-sama"]["poster"] is True and by["Kaguya-sama"]["genres"] == ["Comedy"]
    r = host.api.get("/api/poster", params={"share": host.ids["Animes"], "title": "Kaguya-sama"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content == JPEG
    assert "max-age" in r.headers["cache-control"]


def test_api_meta_nur_erlaubte_freigaben_und_token(host):
    enable(host)
    host.worker.run_once()
    assert host.api.get("/api/meta", params={"share": host.ids["Filme"]}).status_code == 404
    assert host.api.get("/api/poster", params={"share": host.ids["Filme"], "title": "x"}).status_code == 404
    anon = TestClient(host.admin.app, follow_redirects=False)
    assert anon.get("/api/meta", params={"share": 1}).status_code == 401
    assert anon.get("/api/poster", params={"share": 1, "title": "x"}).status_code == 401


def test_poster_ohne_eintrag_oder_beschaedigt(host):
    enable(host)
    host.worker.run_once()
    sid = host.ids["Animes"]
    assert host.api.get("/api/poster", params={"share": sid, "title": "Unbekannt Xyz"}).status_code == 404
    assert host.api.get("/api/poster", params={"share": sid, "title": "../../etc/passwd"}).status_code == 404
    name = rows(host)["Kaguya-sama"]["poster"]
    (host.cfg / "posters" / name).write_bytes(b"kaputt")
    assert host.api.get("/api/poster", params={"share": sid, "title": "Kaguya-sama"}).status_code == 404


# --- Oberfläche -------------------------------------------------------------------------------

def test_einstellungen_zeigen_den_tab(host):
    page = host.admin.get("/settings").text
    assert 'id="tab-meta"' in page and "Quelle je Freigabe" in page and "TMDB-Schlüssel" in page
    assert "Animes" in page and "Jetzt abgleichen" in page


def test_oberflaeche_quelle_schluessel_abgleich(host):
    r = host.admin.post("/settings/metadata/source", data={"share_id": host.ids["Animes"], "source": "anilist"})
    assert r.status_code == 303 and r.headers["location"] == "/settings#tab-meta"
    conn = host.db()
    assert md.get_source(conn, host.ids["Animes"]) == "anilist"
    host.admin.post("/settings/metadata/source", data={"share_id": host.ids["Animes"], "source": "quatsch"})
    assert md.get_source(conn, host.ids["Animes"]) == "anilist"
    host.admin.post("/settings/metadata/source", data={"share_id": 999, "source": "anilist"})
    host.admin.post("/settings/metadata/key", data={"key": TMDB_KEY})
    assert md.get_key(conn) == TMDB_KEY
    host.admin.post("/settings/metadata/key", data={"key": "kurz"})
    assert md.get_key(conn) == TMDB_KEY  # ungültig: unverändert
    host.admin.post("/settings/metadata/key", data={"key": ""})
    assert md.get_key(conn) == ""


def test_jetzt_abgleichen_ohne_quelle_meldet_das(host):
    host.admin.post("/settings/metadata/run")
    assert "Wähle zuerst" in host.admin.get("/settings").text


def test_titel_pruefen_und_korrigieren(host):
    enable(host)
    host.worker.run_once()
    page = host.admin.get("/settings").text
    assert "Titel prüfen" in page and "Unbekannt Xyz" in page and "Kein passender Treffer" in page
    r = host.admin.post("/settings/metadata/fix", data={"share_id": host.ids["Animes"], "folder": "Unbekannt Xyz", "source": "anilist", "text": "Kaguya-sama"})
    assert r.status_code == 303
    row = rows(host)["Unbekannt Xyz"]
    assert (row["status"], row["manual"], row["source_id"]) == ("ok", 1, "101921")
    assert "von Hand" in host.admin.get("/settings").text


def test_korrigieren_fehler(host):
    enable(host)
    for data in ({"folder": "Gibts nicht", "text": "x"}, {"folder": "Kaguya-sama", "text": ""}, {"folder": "Kaguya-sama", "text": "Zzzzzqqq"},
                 {"folder": "Kaguya-sama", "text": "abc123", "source": "anilist"}):
        data = {"share_id": host.ids["Animes"], "source": "anilist", **data}
        assert host.admin.post("/settings/metadata/fix", data=data).status_code == 303
    assert rows(host) == {}
    r = host.admin.post("/settings/metadata/fix", data={"share_id": host.ids["Animes"], "folder": "Kaguya-sama", "source": "tmdb", "text": "tv/1"})
    assert "fehlt der Schlüssel" in host.admin.get("/settings").text


def test_tmdb_id_formate(host):
    tmdb_on(host)
    assert host.worker.fix(host.ids["Filme"], "Roter Himmel (2023)", "tmdb", "movie:603") == "Roter Himmel"
    assert rows(host)["Roter Himmel (2023)"]["source_id"] == "movie/603"
    with pytest.raises(md.MetaError):
        host.worker.fix(host.ids["Filme"], "Roter Himmel (2023)", "tmdb", "tv/abc")  # keine ID und kein Treffer


def test_seiten_brauchen_login(make_client):
    c = make_client("host")
    for path in ("/settings/metadata/key", "/settings/metadata/source", "/settings/metadata/run", "/settings/metadata/fix"):
        r = c.post(path, data={})
        assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_client_rolle_hat_die_schnittstelle_nicht(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    assert c.post("/settings/metadata/run").status_code == 404


def test_namen_werden_escaped(host):
    p = host.data_dir if hasattr(host, "data_dir") else None
    conn = host.db()
    md.save(conn, host.ids["Animes"], "<b>x", None, None, status="none")
    assert "<b>x" not in host.admin.get("/settings").text


def test_trigger_laeuft_nicht_doppelt(host):
    enable(host)
    host.worker._status["running"] = True
    assert host.worker.trigger() is False
    host.worker._status["running"] = False
