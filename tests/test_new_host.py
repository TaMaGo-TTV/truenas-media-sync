"""Phase 3, Host: Zeitpunkt „zum ersten Mal gesehen“ (added_at) und GET /api/new."""

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import connect
from app.host import clients as cl
from app.host import shares as sh
from tests.conftest import PASSWORD

OLD = time.time() - 3600


def age(path: Path) -> None:
    os.utime(path, (OLD, OLD))


def put(root: Path, rel: str, content: bytes = b"inhalt") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)
    age(p)
    return p


@pytest.fixture
def host(make_client, data_dir: Path):
    """Host mit Freigabe „Animes“, schon einmal gescannt (Ausgangslage). Client „Papa“ darf Animes, „Mama“ nichts."""
    put(data_dir, "Animes/Alt/S01/e01.mkv")
    admin = make_client("host")
    admin.post("/login", data={"password": PASSWORD})
    admin.post("/shares", data={"name": "Animes", "path": "Animes"})
    admin.post("/shares", data={"name": "Filme", "path": "Filme IRL"})
    admin.app.state.indexer.run_once()  # Ausgangslage: nichts davon ist „neu“
    conn = connect(admin.app.state.settings.config_dir)
    ids = {s.name: s.id for s in sh.list_shares(conn)}
    _, token = cl.create_client(conn, "Papa", [ids["Animes"]])
    _, token2 = cl.create_client(conn, "Mama", [])
    conn.close()

    def api(tok):
        c = TestClient(admin.app, follow_redirects=False)
        c.headers.update({"Authorization": f"Bearer {tok}"})
        return c

    return type("H", (), dict(admin=admin, api=api(token), api_mama=api(token2), ids=ids, data=data_dir,
                              db=lambda: connect(admin.app.state.settings.config_dir), scan=admin.app.state.indexer.run_once))


def neu(api, **params):
    r = api.get("/api/new", params=params)
    assert r.status_code == 200
    return r.json()


def test_ausgangslage_ist_nicht_neu(host):
    assert neu(host.api)["files"] == []
    conn = host.db()
    assert conn.execute("SELECT COUNT(*) FROM files WHERE added_at IS NOT NULL").fetchone()[0] == 0


def test_neue_datei_wird_mit_zeit_erkannt(host):
    put(host.data, "Animes/Neu/S01/e01.mkv", b"abc")
    put(host.data, "Animes/Alt/S01/e02.mkv", b"zweite")
    host.scan()
    files = neu(host.api)["files"]
    assert {f["path"] for f in files} == {"Neu/S01/e01.mkv", "Alt/S01/e02.mkv"}
    f = next(f for f in files if f["path"] == "Neu/S01/e01.mkv")
    assert f["share_name"] == "Animes" and f["size"] == 3 and f["share_id"] == host.ids["Animes"]
    added = datetime.strptime(f["added_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    assert abs((datetime.now(timezone.utc) - added).total_seconds()) < 60


def test_geaenderte_datei_ist_nicht_neu_und_behaelt_ihre_zeit(host):
    put(host.data, "Animes/Neu/e.mkv", b"v1")
    host.scan()
    before = neu(host.api)["files"][0]["added_at"]
    time.sleep(1.1)
    put(host.data, "Animes/Neu/e.mkv", b"version zwei")
    put(host.data, "Animes/Alt/S01/e01.mkv", b"geaendert")  # alte Datei geändert: bleibt unneu
    host.scan()
    files = neu(host.api)["files"]
    assert [f["path"] for f in files] == ["Neu/e.mkv"] and files[0]["added_at"] == before


def test_erster_scan_einer_neuen_freigabe_ist_ausgangslage(host):
    put(host.data, "Extra/Film.mkv")
    host.admin.post("/shares", data={"name": "Extra", "path": "Extra"})
    host.scan()
    conn = host.db()
    extra = conn.execute("SELECT id FROM shares WHERE name = 'Extra'").fetchone()["id"]
    assert conn.execute("SELECT COUNT(*) FROM files WHERE share_id = ? AND added_at IS NOT NULL", (extra,)).fetchone()[0] == 0


def test_zweiter_scan_der_freigabe_zaehlt(host):
    put(host.data, "Extra/Film.mkv")
    host.admin.post("/shares", data={"name": "Extra", "path": "Extra"})
    host.scan()
    put(host.data, "Extra/Film2.mkv")
    host.scan()
    conn = host.db()
    extra = conn.execute("SELECT id FROM shares WHERE name = 'Extra'").fetchone()["id"]
    rows = conn.execute("SELECT path, added_at FROM files WHERE share_id = ?", (extra,)).fetchall()
    assert {r["path"]: r["added_at"] is not None for r in rows} == {"Film.mkv": False, "Film2.mkv": True}


def test_abgebrochener_erster_scan_bleibt_ausgangslage(host):
    put(host.data, "Extra/A.mkv")
    host.admin.post("/shares", data={"name": "Extra", "path": "Extra"})
    conn = host.db()
    extra = conn.execute("SELECT id FROM shares WHERE name = 'Extra'").fetchone()["id"]
    idx = host.admin.app.state.indexer
    real = idx._flush
    calls = {"n": 0}

    def flush_then_cancel(*args, **kwargs):
        real(*args, **kwargs)
        calls["n"] += 1
        idx._cancel.set()

    idx._flush = flush_then_cancel
    host.scan()
    idx._flush = real
    idx._cancel.clear()
    put(host.data, "Extra/B.mkv")
    host.scan()  # ist noch der erste VOLLSTÄNDIGE Scan der Freigabe
    rows = conn.execute("SELECT path, added_at FROM files WHERE share_id = ?", (extra,)).fetchall()
    assert rows and all(r["added_at"] is None for r in rows)


def test_nur_erlaubte_freigaben(host):
    put(host.data, "Animes/Neu/e.mkv")
    put(host.data, "Filme IRL/Geheim.mkv")
    host.scan()
    host.scan()
    assert [f["share_name"] for f in neu(host.api)["files"]] == ["Animes"]
    assert neu(host.api_mama)["files"] == []


def test_zeitraum_und_grenzen(host):
    put(host.data, "Animes/Neu/e.mkv")
    host.scan()
    conn = host.db()
    conn.execute("UPDATE files SET added_at = ? WHERE path = 'Neu/e.mkv'",
                 ((datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S"),))
    conn.commit()
    assert neu(host.api, days=7)["files"] == []
    assert len(neu(host.api, days=30)["files"]) == 1
    assert neu(host.api, days=0)["days"] == 1 and neu(host.api, days=100000)["days"] == 90
    assert neu(host.api, days=-3)["days"] == 1


def test_noch_nicht_fertige_dateien_fehlen(host):
    p = host.data / "Animes" / "Frisch.mkv"
    p.write_bytes(b"gerade geschrieben")  # Änderungszeit = jetzt: nicht fertig
    host.scan()
    assert neu(host.api)["files"] == []


def test_neueste_zuerst_und_begrenzung(host):
    for i in range(5):
        put(host.data, f"Animes/Neu/e{i}.mkv")
    host.scan()
    conn = host.db()
    for i in range(5):
        conn.execute("UPDATE files SET added_at = ? WHERE path = ?", (f"2099-12-0{i + 1} 10:00:00", f"Neu/e{i}.mkv"))
    conn.commit()
    body = neu(host.api, days=90, limit=3)
    assert [f["path"] for f in body["files"]] == ["Neu/e4.mkv", "Neu/e3.mkv", "Neu/e2.mkv"]
    assert body["truncated"] is True
    assert neu(host.api, days=90)["truncated"] is False


def test_neu_braucht_token(host, make_client):
    c = TestClient(host.admin.app, follow_redirects=False)
    assert c.get("/api/new").status_code == 401
    assert c.get("/api/new", headers={"Authorization": "Bearer falsch"}).status_code == 401


def test_migration_alter_datenbank(tmp_path):
    import sqlite3
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    from app.db import DB_FILE
    old = sqlite3.connect(cfg / DB_FILE)
    old.executescript(
        "CREATE TABLE shares (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, path TEXT NOT NULL UNIQUE,"
        " created_at TEXT NOT NULL DEFAULT (datetime('now')));"
        "CREATE TABLE files (id INTEGER PRIMARY KEY AUTOINCREMENT, share_id INTEGER NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL,"
        " mtime_ns INTEGER NOT NULL, hash TEXT, seen_run INTEGER NOT NULL, UNIQUE (share_id, path));"
        "INSERT INTO shares (name, path) VALUES ('A', 'A'); INSERT INTO files (share_id, path, size, mtime_ns, seen_run) VALUES (1, 'x', 1, 1, 1);"
    )
    old.commit()
    old.close()
    conn = connect(cfg)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(files)")}
    assert "added_at" in cols
    assert conn.execute("SELECT added_at FROM files").fetchone()[0] is None  # alte Dateien sind nicht „neu“
