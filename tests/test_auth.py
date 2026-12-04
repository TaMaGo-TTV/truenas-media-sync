import pytest

from app.auth import LoginLimiter
from tests.conftest import PASSWORD


@pytest.mark.parametrize("path", ["/", "/shares", "/shares/new"])
def test_ohne_login_weiter_zur_anmeldung(client, path):
    r = client.get(path)
    assert r.status_code == 303
    assert r.headers["location"] == "/login"


def test_post_ohne_login_wird_abgelehnt(client):
    assert client.post("/shares", data={"name": "x", "path": "Animes"}).status_code == 303
    assert client.post("/shares/1/delete").status_code == 303


def test_login_seite_wird_angezeigt(client):
    r = client.get("/login")
    assert r.status_code == 200
    assert "Passwort" in r.text


def test_falsches_passwort(client):
    r = client.post("/login", data={"password": "falsch"})
    assert r.status_code == 401
    assert "Falsches Passwort" in r.text
    assert client.get("/").status_code == 303


def test_richtiges_passwort_und_abmelden(client):
    r = client.post("/login", data={"password": PASSWORD})
    assert r.status_code == 303
    assert r.headers["location"] == "/"
    assert client.get("/").status_code == 200

    assert client.post("/logout").status_code == 303
    assert client.get("/").status_code == 303


def test_angemeldet_springt_login_seite_zum_dashboard(logged_in):
    assert logged_in.get("/login").status_code == 303


def test_ohne_gesetztes_passwort_ist_keine_anmeldung_moeglich(make_client):
    c = make_client(password=None)
    page = c.get("/login")
    assert "ADMIN_PASSWORD" in page.text
    for guess in ["", "none", "None", "null"]:
        r = c.post("/login", data={"password": guess})
        assert r.status_code == 503
    assert c.get("/").status_code == 303


def test_sperre_nach_fehlversuchen(client):
    for _ in range(5):
        assert client.post("/login", data={"password": "falsch"}).status_code == 401
    # Auch das richtige Passwort wird während der Sperre abgewiesen.
    r = client.post("/login", data={"password": PASSWORD})
    assert r.status_code == 429


def test_limiter_gibt_nach_ablauf_wieder_frei():
    now = [0.0]
    limiter = LoginLimiter(max_failures=2, lock_seconds=10, clock=lambda: now[0])
    limiter.register_failure("ip")
    limiter.register_failure("ip")
    assert limiter.is_locked("ip")
    now[0] = 11
    assert not limiter.is_locked("ip")


def test_erfolgreicher_login_setzt_fehlversuche_zurueck(client):
    for _ in range(4):
        client.post("/login", data={"password": "falsch"})
    assert client.post("/login", data={"password": PASSWORD}).status_code == 303
    client.post("/logout")
    for _ in range(4):
        assert client.post("/login", data={"password": "falsch"}).status_code == 401


def test_login_bleibt_nach_neustart_gueltig(make_client, tmp_path):
    """Der Cookie-Schlüssel liegt in /config, nicht nur im Speicher."""
    first = make_client("host", config=tmp_path / "cfg")
    first.post("/login", data={"password": PASSWORD})
    cookie = first.cookies.get("mediasync_session")
    assert (tmp_path / "cfg" / "secret_key").exists()

    second = make_client("host", config=tmp_path / "cfg")
    second.cookies.set("mediasync_session", cookie)
    assert second.get("/").status_code == 200


def test_client_rolle_hat_login_und_dashboard(make_client):
    c = make_client("client")
    assert c.get("/").status_code == 303
    c.post("/login", data={"password": PASSWORD})
    page = c.get("/")
    assert page.status_code == 200
    assert "Client" in page.text
    assert c.get("/shares").status_code == 404
