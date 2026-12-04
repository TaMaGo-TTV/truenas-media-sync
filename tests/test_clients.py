import re
from pathlib import Path

import pytest

from app.db import connect
from app.host import clients as cl
from app.host import shares as sh
from app.host.clients import ClientError
from tests.conftest import PASSWORD


@pytest.fixture
def conn(tmp_path: Path, data_dir: Path):
    c = connect(tmp_path / "cfg")
    sh.add_share(c, data_dir, "Animes", "Animes")
    sh.add_share(c, data_dir, "Filme", "Filme IRL")
    yield c
    c.close()


def share_id(conn, name):
    return next(s.id for s in sh.list_shares(conn) if s.name == name)


# --- Logik -----------------------------------------------------------------------

def test_client_anlegen(conn):
    client, token = cl.create_client(conn, "  Papa  ", [share_id(conn, "Animes")])
    assert client.name == "Papa" and client.active and client.share_count == 1
    assert token.startswith("tms_") and len(token) > 40
    assert client.token_hint == token[-4:]
    assert [s.name for s in cl.shares_of(conn, client.id)] == ["Animes"]
    assert client.last_seen_at is None


def test_token_wird_nur_als_pruefwert_gespeichert(conn, tmp_path):
    _, token = cl.create_client(conn, "Papa")
    stored = conn.execute("SELECT token_hash FROM clients").fetchone()[0]
    assert stored == cl.hash_token(token) and token not in stored
    conn.commit()
    for path in (tmp_path / "cfg").glob("app.db*"):
        assert token.encode() not in path.read_bytes(), path.name


def test_tokens_sind_einmalig(conn):
    tokens = {cl.create_client(conn, f"c{i}")[1] for i in range(20)}
    assert len(tokens) == 20


@pytest.mark.parametrize("name,message", [("", "Namen"), ("   ", "Namen"), ("x" * 61, "höchstens")])
def test_ungueltige_namen(conn, name, message):
    with pytest.raises(ClientError, match=message):
        cl.create_client(conn, name)


def test_doppelter_name_ohne_beachtung_der_schreibweise(conn):
    cl.create_client(conn, "Papa")
    with pytest.raises(ClientError, match="schon"):
        cl.create_client(conn, "papa")


def test_unbekannte_freigabe_wird_abgelehnt(conn):
    with pytest.raises(ClientError, match="gibt es nicht mehr"):
        cl.create_client(conn, "Papa", [9999])
    assert cl.list_clients(conn) == []  # nichts halb angelegt


def test_freigaben_zuweisen(conn):
    client, _ = cl.create_client(conn, "Papa")
    a, f = share_id(conn, "Animes"), share_id(conn, "Filme")
    cl.set_shares(conn, client.id, [a, f])
    assert cl.assigned_share_ids(conn, client.id) == {a, f}
    cl.set_shares(conn, client.id, [f])
    assert cl.assigned_share_ids(conn, client.id) == {f}
    cl.set_shares(conn, client.id, [])
    assert cl.assigned_share_ids(conn, client.id) == set()
    with pytest.raises(ClientError):
        cl.set_shares(conn, client.id, [9999])


def test_freigabe_loeschen_entzieht_sie_den_clients(conn):
    client, _ = cl.create_client(conn, "Papa", [share_id(conn, "Animes"), share_id(conn, "Filme")])
    sh.delete_share(conn, share_id(conn, "Animes"))
    assert [s.name for s in cl.shares_of(conn, client.id)] == ["Filme"]


def test_anmelden_mit_token(conn):
    client, token = cl.create_client(conn, "Papa")
    found = cl.authenticate(conn, token)
    assert found.id == client.id and found.last_seen_at is not None
    assert cl.authenticate(conn, f"  {token}\n").id == client.id  # Leerzeichen stören nicht


@pytest.mark.parametrize("bad", [None, "", "   ", "tms_falsch", "Bearer", "x" * 100])
def test_falsche_tokens(conn, bad):
    cl.create_client(conn, "Papa")
    assert cl.authenticate(conn, bad) is None


def test_widerrufener_token_gilt_nicht_mehr(conn):
    client, token = cl.create_client(conn, "Papa")
    assert cl.revoke_token(conn, client.id) is True
    assert cl.authenticate(conn, token) is None
    assert cl.get_client(conn, client.id).revoked_at is not None
    assert cl.revoke_token(conn, client.id) is False  # schon widerrufen


def test_neuer_token_ersetzt_den_alten_und_hebt_widerruf_auf(conn):
    client, old = cl.create_client(conn, "Papa")
    cl.revoke_token(conn, client.id)
    new = cl.rotate_token(conn, client.id)
    assert new != old
    assert cl.authenticate(conn, old) is None
    assert cl.authenticate(conn, new).id == client.id
    assert cl.get_client(conn, client.id).active
    assert cl.rotate_token(conn, 9999) is None


def test_client_loeschen(conn):
    client, token = cl.create_client(conn, "Papa", [share_id(conn, "Animes")])
    assert cl.delete_client(conn, client.id) is True
    assert cl.authenticate(conn, token) is None
    assert conn.execute("SELECT COUNT(*) FROM client_shares").fetchone()[0] == 0
    assert cl.delete_client(conn, client.id) is False


# --- API -------------------------------------------------------------------------

@pytest.fixture
def api(make_client, data_dir):
    """Host mit Freigaben und einem Client; liefert (Browser mit Login, API-Client, Token)."""
    admin = make_client("host")
    admin.post("/login", data={"password": PASSWORD})
    admin.post("/shares", data={"name": "Animes", "path": "Animes"})
    admin.post("/shares", data={"name": "Filme", "path": "Filme IRL"})
    conn = connect(admin.app.state.settings.config_dir)
    client, token = cl.create_client(conn, "Papa", [share_id(conn, "Animes")])
    conn.close()
    from fastapi.testclient import TestClient

    return admin, TestClient(admin.app, follow_redirects=False), client, token


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_api_me_mit_gueltigem_token(api):
    _, c, client, token = api
    r = c.get("/api/me", headers=bearer(token))
    assert r.status_code == 200
    body = r.json()
    assert body["client"] == "Papa"
    assert [s["name"] for s in body["shares"]] == ["Animes"]  # nur die erlaubte


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer tms_falsch"}, {"Authorization": "Basic abc"}])
def test_api_me_ohne_oder_mit_falschem_token(api, headers):
    _, c, _, _ = api
    r = c.get("/api/me", headers=headers)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert "tms_" not in r.text


def test_api_widerruf_und_neuer_token_wirken_sofort(api):
    admin, c, client, token = api
    assert c.get("/api/me", headers=bearer(token)).status_code == 200

    admin.post(f"/clients/{client.id}/revoke")
    assert c.get("/api/me", headers=bearer(token)).status_code == 401

    page = admin.post(f"/clients/{client.id}/token").text
    new = re.search(r">(tms_[^<]+)</textarea>", page).group(1)
    assert c.get("/api/me", headers=bearer(token)).status_code == 401
    assert c.get("/api/me", headers=bearer(new)).status_code == 200


def test_api_aenderung_der_freigaben_wirkt_sofort(api):
    admin, c, client, token = api
    ids = [s.id for s in sh.list_shares(connect(admin.app.state.settings.config_dir))]
    admin.post(f"/clients/{client.id}/shares", data={"share_ids": ids})
    names = [s["name"] for s in c.get("/api/me", headers=bearer(token)).json()["shares"]]
    assert names == ["Animes", "Filme"]


def test_api_bremse_bei_falschen_tokens(api):
    _, c, _, token = api
    for _ in range(10):
        assert c.get("/api/me", headers=bearer("tms_falsch")).status_code == 401
    assert c.get("/api/me", headers=bearer("tms_falsch")).status_code == 429
    assert c.get("/api/me", headers=bearer(token)).status_code == 429  # auch der richtige, kurz
    assert c.get("/api/health").status_code == 200  # Health bleibt erreichbar


def test_api_fehlender_token_zaehlt_nicht_als_fehlversuch(api):
    _, c, _, token = api
    for _ in range(15):
        assert c.get("/api/me").status_code == 401
    assert c.get("/api/me", headers=bearer(token)).status_code == 200


def test_client_rolle_hat_keine_host_api(make_client):
    assert make_client("client").get("/api/me").status_code == 404


# --- Oberfläche ------------------------------------------------------------------

@pytest.mark.parametrize(
    "method,path",
    [("get", "/clients"), ("get", "/clients/new"), ("get", "/clients/1"), ("post", "/clients"),
     ("post", "/clients/1/token"), ("post", "/clients/1/revoke"), ("post", "/clients/1/delete"),
     ("post", "/clients/1/shares")],
)
def test_seiten_brauchen_login(client, method, path):
    r = getattr(client, method)(path)
    assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_anlegen_zeigt_token_nur_einmal(make_client, data_dir):
    web = make_client("host")
    web.post("/login", data={"password": PASSWORD})
    web.post("/shares", data={"name": "Animes", "path": "Animes"})
    shares = sh.list_shares(connect(web.app.state.settings.config_dir))

    r = web.post("/clients", data={"name": "Papa", "share_ids": [shares[0].id]})
    assert r.status_code == 200 and "nur jetzt" in r.text
    token = re.search(r">(tms_[^<]+)</textarea>", r.text).group(1)
    assert "http://testserver" in r.text  # Adresse des Hosts

    conn = connect(web.app.state.settings.config_dir)
    client = cl.list_clients(conn)[0]
    assert cl.authenticate(conn, token).id == client.id

    for path in ["/clients", f"/clients/{client.id}", "/"]:
        assert token not in web.get(path).text  # nirgends sonst zu sehen
    assert f"…{token[-4:]}" in web.get("/clients").text


def test_anlegen_fehler_behaelt_eingaben(make_client, data_dir):
    web = make_client("host")
    web.post("/login", data={"password": PASSWORD})
    web.post("/shares", data={"name": "Animes", "path": "Animes"})
    web.post("/clients", data={"name": "Papa"})
    shares = sh.list_shares(connect(web.app.state.settings.config_dir))

    r = web.post("/clients", data={"name": "papa", "share_ids": [shares[0].id]})
    assert r.status_code == 400 and "schon" in r.text
    assert 'value="papa"' in r.text and "checked" in r.text
    assert len(cl.list_clients(connect(web.app.state.settings.config_dir))) == 1


def test_verwaltung_ueber_die_oberflaeche(make_client, data_dir):
    web = make_client("host")
    web.post("/login", data={"password": PASSWORD})
    web.post("/shares", data={"name": "Animes", "path": "Animes"})
    web.post("/shares", data={"name": "Filme", "path": "Filme IRL"})
    config = web.app.state.settings.config_dir
    animes, filme = [s.id for s in sh.list_shares(connect(config))]

    assert "Noch kein Client" in web.get("/clients").text
    assert "Animes" in web.get("/clients/new").text
    web.post("/clients", data={"name": "Papa", "share_ids": [animes]})
    client = cl.list_clients(connect(config))[0]

    detail = web.get(f"/clients/{client.id}").text
    assert "Token" in detail and "aktiv" in detail and "Noch nie verbunden" in detail

    r = web.post(f"/clients/{client.id}/shares", data={"share_ids": [animes, filme]})
    assert r.status_code == 303
    assert "gespeichert" in web.get(f"/clients/{client.id}").text
    assert cl.assigned_share_ids(connect(config), client.id) == {animes, filme}

    web.post(f"/clients/{client.id}/revoke")
    assert "widerrufen" in web.get("/clients").text
    assert "1 widerrufen" in web.get("/").text

    r = web.post(f"/clients/{client.id}/delete")
    assert r.status_code == 303 and r.headers["location"] == "/clients"
    assert "Noch kein Client" in web.get("/clients").text


def test_unbekannter_client(make_client):
    web = make_client("host")
    web.post("/login", data={"password": PASSWORD})
    for method, path in [("get", "/clients/99"), ("post", "/clients/99/token"),
                         ("post", "/clients/99/revoke"), ("post", "/clients/99/delete"),
                         ("post", "/clients/99/shares")]:
        r = getattr(web, method)(path)
        assert (r.status_code, r.headers["location"]) == (303, "/clients"), path
    assert "gibt es nicht" in web.get("/clients").text


def test_namen_werden_escaped(make_client):
    web = make_client("host")
    web.post("/login", data={"password": PASSWORD})
    r = web.post("/clients", data={"name": '<script>alert(1)</script>"\''})
    assert "<script>alert(1)</script>" not in r.text
    assert "<script>alert(1)</script>" not in web.get("/clients").text
    client = cl.list_clients(connect(web.app.state.settings.config_dir))[0]
    assert "<script>alert(1)</script>" not in web.get(f"/clients/{client.id}").text


def test_menue_und_dashboard(make_client):
    web = make_client("host")
    web.post("/login", data={"password": PASSWORD})
    page = web.get("/").text
    assert 'href="/clients"' in page and ">Clients<" in page
    web.post("/clients", data={"name": "Papa"})
    assert re.search(r"Clients</div>\s*<div class=\"value\">1</div>", web.get("/").text)
