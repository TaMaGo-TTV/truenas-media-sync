"""Phase 4c: Sperre je Client für 18+ und Ecchi am Host. Gesperrte Titel sind unsichtbar UND nicht ladbar."""

import os
import time

import pytest
from fastapi.testclient import TestClient

from app.db import connect
from app.host import clients as cl
from app.host import metadata as md
from tests.conftest import PASSWORD
from tests.test_metadata import enable, host, svc  # noqa: F401  (Fixtures)
from tests.test_new_host import put

ADULT = "Nachtzug 9"   # bei AniList als 18+ erkannt
ECCHI = "To Love-Ru"   # Genre „Ecchi“
NORMAL = "Kaguya-sama"
NOMETA = "Unbekannt Xyz"  # kein Treffer: nicht einzuordnen, also nie gesperrt


@pytest.fixture
def setup(host):  # noqa: F811
    enable(host)
    host.worker.run_once()
    conn = host.db()
    sid = host.ids["Animes"]
    _, tok_free = cl.create_client(conn, "Frei", [sid])
    c2, tok_blocked = cl.create_client(conn, "Kind", [sid])
    conn.close()

    def api(token):
        c = TestClient(host.admin.app, follow_redirects=False)
        c.headers.update({"Authorization": f"Bearer {token}"})
        return c

    host.free, host.kid, host.kid_id, host.sid = api(tok_free), api(tok_blocked), c2.id, sid

    def block(adult=True, ecchi=False):
        conn = host.db()
        cl.set_blocks(conn, host.kid_id, adult, ecchi)
        conn.close()

    host.block = block
    return host


def paths(api, sid):
    r = api.get("/api/manifest", params={"share": sid})
    assert r.status_code == 200
    return {f["path"] for f in r.json()["files"]}


def folders_in_tree(api, sid, path=""):
    r = api.get("/api/tree", params={"share": sid, "path": path})
    assert r.status_code == 200
    return {d["name"] for d in r.json()["dirs"]}


def test_ohne_sperre_sieht_jeder_alles(setup):
    assert {ADULT, ECCHI, NORMAL, NOMETA} <= folders_in_tree(setup.kid, setup.sid)


def test_sperre_18plus_verbirgt_den_titel_ueberall(setup):
    setup.block(adult=True)
    kid, free, sid = setup.kid, setup.free, setup.sid
    assert not any(p.startswith(ADULT + "/") for p in paths(kid, sid))
    assert any(p.startswith(ADULT + "/") for p in paths(free, sid))
    assert ADULT not in folders_in_tree(kid, sid) and {ECCHI, NORMAL, NOMETA} <= folders_in_tree(kid, sid)
    assert kid.get("/api/tree", params={"share": sid, "path": ADULT}).status_code == 404
    assert kid.get("/api/tree", params={"share": sid, "path": ADULT + "/Unterordner"}).status_code == 404
    assert kid.get("/api/file", params={"share": sid, "path": ADULT + "/e01.mkv"}).status_code == 404
    assert free.get("/api/file", params={"share": sid, "path": ADULT + "/e01.mkv"}).status_code == 200


def test_ladeversuche_mit_tricks_scheitern(setup):
    setup.block(adult=True)
    for path in (f"./{ADULT}/e01.mkv", f"{ADULT}//e01.mkv", f"{ADULT}/./e01.mkv", f"/{ADULT}/e01.mkv"):
        r = setup.kid.get("/api/file", params={"share": setup.sid, "path": path})
        assert r.status_code in (400, 404), path
    r = setup.kid.get("/api/file", params={"share": setup.sid, "path": ADULT + "/e01.mkv"}, headers={"Range": "bytes=0-1"})
    assert r.status_code == 404


def test_zahlen_in_der_freigabeliste_enthalten_den_titel_nicht(setup):
    free = {s["name"]: s for s in setup.free.get("/api/manifest").json()["shares"]}["Animes"]
    setup.block(adult=True)
    kid = {s["name"]: s for s in setup.kid.get("/api/manifest").json()["shares"]}["Animes"]
    assert kid["files"] == free["files"] - 1 and kid["bytes"] == free["bytes"] - 1  # eine Datei zu je 1 Byte


def test_ecchi_und_18plus_sind_getrennt_schaltbar(setup):
    setup.block(adult=False, ecchi=True)
    tree = folders_in_tree(setup.kid, setup.sid)
    assert ECCHI not in tree and ADULT in tree
    setup.block(adult=True, ecchi=True)
    tree = folders_in_tree(setup.kid, setup.sid)
    assert ECCHI not in tree and ADULT not in tree and NORMAL in tree
    setup.block(adult=False, ecchi=False)
    assert {ADULT, ECCHI} <= folders_in_tree(setup.kid, setup.sid)


def test_titel_ohne_angaben_und_dateien_direkt_in_der_freigabe_bleiben(setup):
    setup.block(adult=True, ecchi=True)
    assert NOMETA in folders_in_tree(setup.kid, setup.sid)
    assert "lose.mkv" in paths(setup.kid, setup.sid)


def test_meta_und_poster_zeigen_gesperrtes_nicht(setup):
    setup.block(adult=True)
    titles = {t["folder"] for t in setup.kid.get("/api/meta", params={"share": setup.sid}).json()["titles"]}
    assert ADULT not in titles and {ECCHI, NORMAL} <= titles
    assert setup.kid.get("/api/poster", params={"share": setup.sid, "title": ADULT}).status_code == 404
    assert setup.kid.get("/api/poster", params={"share": setup.sid, "title": NORMAL}).status_code == 200
    free = {t["folder"] for t in setup.free.get("/api/meta", params={"share": setup.sid}).json()["titles"]}
    assert ADULT in free
    assert setup.free.get("/api/poster", params={"share": setup.sid, "title": ADULT}).status_code == 200


def test_neu_zeigt_gesperrtes_nicht(setup):
    put(setup.data, f"Animes/{ADULT}/e02.mkv")
    put(setup.data, f"Animes/{NORMAL}/S01/e02.mkv")
    setup.scan()
    setup.block(adult=True)
    kid = {f["path"] for f in setup.kid.get("/api/new").json()["files"]}
    free = {f["path"] for f in setup.free.get("/api/new").json()["files"]}
    assert kid == {f"{NORMAL}/S01/e02.mkv"} and free == {f"{NORMAL}/S01/e02.mkv", f"{ADULT}/e02.mkv"}


def test_pending_liste_mit_all_ist_ebenfalls_gefiltert(setup):
    setup.block(adult=True)
    r = setup.kid.get("/api/manifest", params={"share": setup.sid, "all": 1})
    assert r.status_code == 200 and not any(f["path"].startswith(ADULT + "/") for f in r.json()["files"])


def test_nachtraegliche_erkennung_greift_sofort(setup):
    setup.block(adult=True)
    conn = setup.db()
    conn.execute("UPDATE media_titles SET adult = 1 WHERE folder = ?", (NORMAL,))
    conn.commit()
    assert NORMAL not in folders_in_tree(setup.kid, setup.sid)
    conn.execute("UPDATE media_titles SET adult = 0 WHERE folder = ?", (NORMAL,))
    conn.commit()
    assert NORMAL in folders_in_tree(setup.kid, setup.sid)


def test_ordnernamen_mit_sonderzeichen_koennen_nichts_einschleusen(setup):
    """Der Name eines gesperrten Ordners wird als Wert übergeben, nicht in SQL eingesetzt."""
    conn = setup.db()
    md.save(conn, setup.sid, "x') OR 1=1 --", md.Candidate("anilist", "9", "serie", "Böse", adult=True), None, status="ok")
    setup.block(adult=True)
    assert NORMAL in folders_in_tree(setup.kid, setup.sid)


# --- Oberfläche -------------------------------------------------------------------------------

def test_oberflaeche_sperre_speichern_und_anzeigen(setup):
    admin = setup.admin
    page = admin.get(f"/clients/{setup.kid_id}").text
    assert "Sperre für 18+ und Ecchi" in page and "Zurzeit betroffen: 1 Titel" in page and ADULT in page
    r = admin.post(f"/clients/{setup.kid_id}/blocks", data={"adult": "1"})
    assert r.status_code == 303
    conn = setup.db()
    c = cl.get_client(conn, setup.kid_id)
    assert (c.block_adult, c.block_ecchi) == (True, False)
    page = admin.get(f"/clients/{setup.kid_id}").text
    assert "18+ gesperrt" in page and "checked" in page
    admin.post(f"/clients/{setup.kid_id}/blocks", data={"adult": "1", "ecchi": "1"})
    assert (cl.get_client(conn, setup.kid_id).block_adult, cl.get_client(conn, setup.kid_id).block_ecchi) == (True, True)
    admin.post(f"/clients/{setup.kid_id}/blocks", data={})
    assert not cl.get_client(conn, setup.kid_id).block_adult


def test_oberflaeche_unbekannter_client_und_login(setup, make_client):
    r = setup.admin.post("/clients/9999/blocks", data={"adult": "1"})
    assert r.status_code in (303, 404)
    anon = make_client("host")
    r = anon.post(f"/clients/{setup.kid_id}/blocks", data={"adult": "1"})
    assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_sperre_wirkt_auf_den_zweiten_client_nicht(setup):
    setup.block(adult=True)
    assert ADULT in folders_in_tree(setup.free, setup.sid)
    conn = setup.db()
    assert cl.get_client(conn, setup.kid_id).block_adult and not any(
        c.block_adult for c in cl.list_clients(conn) if c.id != setup.kid_id)


def test_migration_fuegt_die_spalten_hinzu(tmp_path):
    import sqlite3
    from app.db import DB_FILE
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    old = sqlite3.connect(cfg / DB_FILE)
    old.executescript(
        "CREATE TABLE clients (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, token_hash TEXT NOT NULL UNIQUE, "
        "token_hint TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')), token_created_at TEXT NOT NULL DEFAULT (datetime('now')), "
        "revoked_at TEXT, last_seen_at TEXT); INSERT INTO clients (name, token_hash, token_hint) VALUES ('Alt', 'h', 'abcd');")
    old.commit()
    old.close()
    conn = connect(cfg)
    c = cl.list_clients(conn)[0]
    assert (c.name, c.block_adult, c.block_ecchi) == ("Alt", False, False)
