"""Phase 4b: Der Client zeigt Poster, Namen, 18+ und Ecchi vom Host; Info-Seite; Ausblenden."""

from datetime import datetime, timezone

import httpx
import pytest

from app.client import meta as meta_mod
from app.client import selection as sel_mod
from app.db import connect
from tests.conftest import PASSWORD
from tests.test_client_pages import TOKEN, fake_host, make_files
from tests.test_metadata import JPEG

FILES = [("Kaguya/S01/e01.mkv", 100), ("Kaguya/S02/e01.mkv", 200), ("Nachtzug/e01.mkv", 50), ("Liebe/e01.mkv", 70), ("Ohne Angaben/e01.mkv", 5)]
META = [
    {"folder": "Kaguya", "kind": "serie", "title": "Kaguya-sama: Love is War", "original_title": "Kaguya-sama wa Kokurasetai", "year": 2019,
     "overview": "Zwei Genies\n\nund die Liebe.", "genres": ["Comedy", "Romance"], "rating": "", "adult": False, "ecchi": False, "poster": True},
    {"folder": "Nachtzug", "kind": "serie", "title": "Nachtzug 9", "original_title": "", "year": 2019, "overview": "", "genres": [], "rating": "FSK 18",
     "adult": True, "ecchi": False, "poster": False},
    {"folder": "Liebe", "kind": "serie", "title": "To Love Ru", "original_title": "", "year": 2008, "overview": "", "genres": ["Ecchi"], "rating": "",
     "adult": False, "ecchi": True, "poster": True},
]


class Host:
    def __init__(self, meta=META, meta_status=200, poster=JPEG, new_files=()):
        self.base = fake_host({1: ("Animes", make_files(FILES))})
        self.meta, self.meta_status, self.poster, self.new_files = meta, meta_status, poster, list(new_files)
        self.calls = []

    def transport(self):
        def respond(request: httpx.Request) -> httpx.Response:
            self.calls.append(request.url.path)
            if request.url.path == "/api/meta":
                return httpx.Response(self.meta_status, json={"share": {"id": 1, "name": "Animes"}, "titles": self.meta})
            if request.url.path == "/api/poster":
                t = request.url.params["title"]
                if any(m["folder"] == t and m["poster"] for m in self.meta):
                    return httpx.Response(200, content=self.poster, headers={"content-type": "image/jpeg"})
                return httpx.Response(404, json={})
            if request.url.path == "/api/new":
                return httpx.Response(200, json={"days": 30, "files": self.new_files, "truncated": False})
            return self.base.handle_request(request)
        return httpx.MockTransport(respond)


@pytest.fixture
def web(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    c.host = Host()
    c.app.state.http_transport = c.host.transport()
    c.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    return c


def db_of(web):
    return connect(web.app.state.settings.config_dir)


# --- Bibliothek mit Angaben ---------------------------------------------------------------

def test_bibliothek_zeigt_poster_namen_und_tags(web):
    page = web.get("/library").text
    assert "Kaguya-sama: Love is War" in page and "To Love Ru" in page and "Nachtzug 9" in page
    assert '/poster?share=1&amp;title=Kaguya' in page
    assert 'tag-18">18+' in page and 'tag-ec">Ecchi' in page
    assert "Ohne Angaben" in page  # ohne Angaben: Ordnername
    assert "Info zu Kaguya-sama" in page


def test_bibliothek_findet_auch_ueber_den_ordnernamen(web):
    assert "Kaguya-sama: Love is War" in web.get("/library", params={"q": "kaguya"}).text
    assert "Kaguya-sama: Love is War" in web.get("/library", params={"q": "love is war"}).text
    assert "Nichts gefunden" in web.get("/library", params={"q": "gibtsnicht"}).text


def test_ausblenden_wirkt_und_bleibt_gespeichert(web):
    r = web.post("/library/hide", data={"which": "adult", "back": "/library?q=x"})
    assert r.status_code == 303 and r.headers["location"] == "/library?q=x"
    page = web.get("/library").text
    assert "Nachtzug 9" not in page and "To Love Ru" in page and 'aria-pressed="true"' in page
    web.post("/library/hide", data={"which": "ecchi", "back": "/library"})
    page = web.get("/library").text
    assert "To Love Ru" not in page and "Kaguya-sama: Love is War" in page and "Ohne Angaben" in page
    web.post("/library/hide", data={"which": "adult", "back": "/library"})  # wieder einblenden
    assert "Nachtzug 9" in web.get("/library").text
    assert meta_mod.hidden(db_of(web)) == {"adult": False, "ecchi": True}


def test_gewaehlte_titel_bleiben_beim_ausblenden_sichtbar(web):
    web.post("/browse/toggle", data={"share_id": 1, "share_name": "Animes", "path": "Nachtzug", "back": "/library"})
    web.post("/library/hide", data={"which": "adult", "back": "/library"})
    assert "Nachtzug 9" in web.get("/library").text


def test_hide_ignoriert_unsinn_und_boese_weiterleitung(web):
    assert web.post("/library/hide", data={"which": "quatsch", "back": "https://boese.example/"}).headers["location"] == "/library"
    assert web.post("/library/hide", data={"which": "adult", "back": "/library//x"}).headers["location"] == "/library"
    assert meta_mod.hidden(db_of(web)) == {"adult": True, "ecchi": False}


def test_ausblenden_knoepfe_nur_mit_angaben(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    c.host = Host(meta=[])
    c.app.state.http_transport = c.host.transport()
    c.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    page = c.get("/library").text
    assert "18+ ausblenden" not in page and "Ohne Angaben" in page and "Kaguya" in page


def test_aelterer_host_ohne_meta_schnittstelle(web):
    web.host.meta_status = 404
    page = web.get("/library")
    assert page.status_code == 200 and "Kaguya" in page.text and "Kaguya-sama: Love is War" not in page.text


# --- Poster -----------------------------------------------------------------------------------

def test_poster_wird_ueber_den_client_ausgeliefert(web):
    r = web.get("/poster", params={"share": 1, "title": "Kaguya"})
    assert r.status_code == 200 and r.content == JPEG and r.headers["content-type"] == "image/jpeg"
    assert "max-age" in r.headers["cache-control"]
    assert web.get("/poster", params={"share": 1, "title": "Nachtzug"}).status_code == 404


def test_poster_ablehnen_wenn_kein_bild_oder_zu_gross(web):
    web.host.poster = b"<html>nein</html>"
    assert web.get("/poster", params={"share": 1, "title": "Kaguya"}).status_code == 404
    web.host.poster = JPEG + b"0" * (3 * 1024 * 1024)
    assert web.get("/poster", params={"share": 1, "title": "Kaguya"}).status_code == 404


def test_poster_braucht_login_und_host(make_client):
    c = make_client("client")
    assert c.get("/poster", params={"share": 1, "title": "x"}).headers["location"] == "/login"
    c.post("/login", data={"password": PASSWORD})
    assert c.get("/poster", params={"share": 1, "title": "x"}).status_code == 404


def test_poster_gibt_den_token_nicht_preis(web):
    r = web.get("/poster", params={"share": 1, "title": "Kaguya"})
    assert TOKEN.encode() not in r.content and TOKEN not in str(r.headers)


# --- Info-Seite -------------------------------------------------------------------------------

def test_info_seite(web):
    page = web.get("/title", params={"share": 1, "title": "Kaguya"}).text
    assert "Kaguya-sama: Love is War" in page and "Serie · 2019" in page and "Comedy" in page and "Zwei Genies" in page
    assert "Kaguya-sama wa Kokurasetai" in page
    assert "S01" in page and "S02" in page and "Ganzen Titel synchronisieren" in page
    assert "/browse?share=1&amp;path=Kaguya" in page


def test_info_seite_ohne_angaben_und_mit_tags(web):
    page = web.get("/title", params={"share": 1, "title": "Ohne Angaben"}).text
    assert "keine Angaben vom Host" in page and "Ohne Angaben" in page
    adult = web.get("/title", params={"share": 1, "title": "Nachtzug"}).text
    assert 'tag-18">18+' in adult and "FSK 18" in adult


def test_info_seite_waehlen_staffel_und_titel(web):
    web.post("/browse/toggle", data={"share_id": 1, "share_name": "Animes", "path": "Kaguya/S02", "back": "/title?share=1&title=Kaguya"})
    page = web.get("/title", params={"share": 1, "title": "Kaguya"}).text
    assert "Teilweise gewählt" in page and page.count("cbox-selected") == 1
    web.post("/browse/toggle", data={"share_id": 1, "share_name": "Animes", "path": "Kaguya", "back": "/title?share=1&title=Kaguya"})
    page = web.get("/title", params={"share": 1, "title": "Kaguya"}).text
    assert "Wird synchronisiert" in page and "über den Titel" in page
    assert [s.path for s in sel_mod.list_selections(db_of(web))] == ["Kaguya"]


def test_info_seite_weiterleitung_zurueck(web):
    r = web.post("/browse/toggle", data={"share_id": 1, "share_name": "Animes", "path": "Kaguya", "back": "/title?share=1&title=Kaguya"})
    assert r.headers["location"] == "/title?share=1&title=Kaguya"


def test_info_seite_fehler(web):
    assert "gibt es beim Host nicht" in web.get("/title", params={"share": 1, "title": "Gibts nicht"}).text
    assert "nicht aus dem Datenordner" in web.get("/title", params={"share": 1, "title": "../.."}).text
    assert web.get("/title", params={"share": 1}).status_code == 422


def test_info_seite_escaped(web):
    web.host.meta = [dict(META[0], title="<script>x</script>", overview="<b>fett</b>")]
    page = web.get("/title", params={"share": 1, "title": "Kaguya"}).text
    assert "<script>x" not in page and "<b>fett" not in page and "&lt;script&gt;" in page


# --- Neu mit Angaben ---------------------------------------------------------------------------

def test_neu_zeigt_name_poster_und_tags(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d 08:00:00")
    c.host = Host(new_files=[{"share_id": 1, "share_name": "Animes", "path": "Kaguya/S02/e02.mkv", "size": 5, "added_at": today},
                             {"share_id": 1, "share_name": "Animes", "path": "Nachtzug/e02.mkv", "size": 5, "added_at": today}])
    c.app.state.http_transport = c.host.transport()
    c.post("/settings/connection", data={"url": "host:8088", "token": TOKEN})
    page = c.get("/new").text
    assert "Kaguya-sama: Love is War" in page and "Nachtzug 9" in page and "/poster?share=1&amp;title=Kaguya" in page
    assert 'tag-18">18+' in page
    c.post("/library/hide", data={"which": "adult", "back": "/library"})
    page = c.get("/new").text
    assert "Nachtzug 9" not in page and "Kaguya-sama: Love is War" in page
