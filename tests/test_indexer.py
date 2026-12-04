import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import xxhash

from app.config import load_settings
from app.db import connect
from app.host import indexer as idx
from app.host import shares as sh
from app.host.indexer import Indexer
from tests.conftest import PASSWORD


def xxh(data: bytes) -> str:
    return xxhash.xxh3_64(data).hexdigest()


@pytest.fixture
def lib(tmp_path: Path):
    """Datenordner mit zwei Freigaben und ein paar Dateien."""
    data = tmp_path / "data"
    (data / "Animes" / "Serie A").mkdir(parents=True)
    (data / "Filme").mkdir()
    (data / "Animes" / "Serie A" / "e01.mkv").write_bytes(b"episode eins")
    (data / "Animes" / "Serie A" / "e02.mkv").write_bytes(b"episode zwei!")
    (data / "Animes" / "poster.jpg").write_bytes(b"bild")
    (data / "Filme" / "film.mkv").write_bytes(b"ein film")
    return data


@pytest.fixture
def setup(tmp_path: Path, lib: Path):
    config = tmp_path / "config"
    conn = connect(config)
    sh.add_share(conn, lib, "Animes", "Animes")
    sh.add_share(conn, lib, "Filme", "Filme")
    conn.close()

    def make(**kwargs) -> Indexer:
        return Indexer(config, lib, **kwargs)

    return config, lib, make


def rows(config: Path):
    conn = connect(config)
    try:
        return {
            (r["share_id"], r["path"]): r
            for r in conn.execute("SELECT * FROM files").fetchall()
        }
    finally:
        conn.close()


def by_path(config: Path):
    return {path: r for (_, path), r in rows(config).items()}


# --- Scan und Prüfsummen -------------------------------------------------------

def test_erster_scan_findet_alles_und_hasht(setup):
    config, lib, make = setup
    make().run_once()

    files = by_path(config)
    assert set(files) == {"Serie A/e01.mkv", "Serie A/e02.mkv", "poster.jpg", "film.mkv"}
    e01 = files["Serie A/e01.mkv"]
    assert e01["size"] == len(b"episode eins")
    assert e01["mtime_ns"] == (lib / "Animes/Serie A/e01.mkv").stat().st_mtime_ns
    assert e01["hash"] == xxh(b"episode eins")

    conn = connect(config)
    run = idx.last_run(conn)
    assert run["status"] == "ok"
    assert (run["files_seen"], run["new_files"], run["changed_files"], run["removed_files"]) == (4, 4, 0, 0)
    assert run["hashed"] == 4 and run["finished_at"]
    assert idx.totals(conn)["files"] == 4


def test_unveraenderte_dateien_werden_nicht_neu_gehasht(setup, monkeypatch):
    config, _, make = setup
    make().run_once()

    calls = []
    real = idx.hash_file
    monkeypatch.setattr(idx, "hash_file", lambda p, c: calls.append(p) or real(p, c))
    make().run_once()

    assert calls == []
    conn = connect(config)
    run = idx.last_run(conn)
    assert (run["new_files"], run["changed_files"], run["removed_files"], run["hashed"]) == (0, 0, 0, 0)


@pytest.mark.parametrize("how", ["inhalt", "nur_zeit"])
def test_geaenderte_datei_wird_neu_gehasht(setup, how):
    config, lib, make = setup
    make().run_once()
    target = lib / "Animes" / "poster.jpg"
    before = target.stat()

    if how == "inhalt":
        target.write_bytes(b"neues, groesseres bild")
        expected = xxh(b"neues, groesseres bild")
    else:  # gleiche Größe, andere Änderungszeit
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns + 5_000_000_000))
        expected = xxh(b"bild")

    make().run_once()
    row = by_path(config)["poster.jpg"]
    assert row["hash"] == expected
    assert idx.last_run(connect(config))["changed_files"] == 1


def test_neue_und_geloeschte_dateien(setup):
    config, lib, make = setup
    make().run_once()
    (lib / "Filme" / "film.mkv").unlink()
    (lib / "Filme" / "neu.mkv").write_bytes(b"neu")

    make().run_once()
    files = by_path(config)
    assert "film.mkv" not in files and "neu.mkv" in files
    run = idx.last_run(connect(config))
    assert (run["new_files"], run["removed_files"]) == (1, 1)


def test_versteckte_dateien_und_symlinks_werden_uebersprungen(setup, tmp_path):
    config, lib, make = setup
    (lib / "Animes" / ".versteckt.mkv").write_bytes(b"x")
    (lib / "Animes" / ".Papierkorb").mkdir()
    (lib / "Animes" / ".Papierkorb" / "alt.mkv").write_bytes(b"x")
    outside = tmp_path / "ausserhalb"
    outside.mkdir()
    (outside / "geheim.txt").write_text("nicht indexieren")
    os.symlink(outside, lib / "Animes" / "link-ordner")
    os.symlink(outside / "geheim.txt", lib / "Animes" / "link-datei.txt")

    make().run_once()
    assert set(by_path(config)) == {"Serie A/e01.mkv", "Serie A/e02.mkv", "poster.jpg", "film.mkv"}


def test_viele_dateien_in_mehreren_schritten(setup, monkeypatch):
    config, lib, make = setup
    monkeypatch.setattr(idx, "BATCH", 2)
    for i in range(7):
        (lib / "Filme" / f"f{i}.mkv").write_bytes(b"x" * i)
    make().run_once()
    assert len(rows(config)) == 4 + 7
    make().run_once()
    assert len(rows(config)) == 4 + 7


def test_ohne_hashen(setup):
    config, _, make = setup
    make(hash_files=False).run_once()
    files = by_path(config)
    assert len(files) == 4 and all(r["hash"] is None for r in files.values())
    assert idx.last_run(connect(config))["status"] == "ok"

    make(hash_files=True).run_once()  # holt Prüfsummen nach
    assert all(r["hash"] for r in by_path(config).values())


def test_datei_waehrend_des_hashens_geaendert_bleibt_ohne_hash(setup, monkeypatch):
    config, lib, make = setup
    target = lib / "Filme" / "film.mkv"
    real = idx.hash_file

    def hash_and_change(path, cancelled):
        result = real(path, cancelled)
        if path == target:
            target.write_bytes(b"jemand schreibt gerade")
        return result

    monkeypatch.setattr(idx, "hash_file", hash_and_change)
    make().run_once()

    assert by_path(config)["film.mkv"]["hash"] is None
    run = idx.last_run(connect(config))
    assert run["status"] == "fehler" and "nicht geprüft" in run["error"]

    monkeypatch.setattr(idx, "hash_file", real)
    make().run_once()  # nächster Lauf: Datei hat neue Größe -> geändert -> gehasht
    assert by_path(config)["film.mkv"]["hash"] == xxh(b"jemand schreibt gerade")


# --- Schutz vor Datenverlust im Index -------------------------------------------

def test_fehlender_ordner_loescht_nichts(setup):
    config, lib, make = setup
    make().run_once()
    (lib / "Filme").rename(lib / "Filme-weg")

    make().run_once()
    assert "film.mkv" in by_path(config)  # bleibt erhalten
    run = idx.last_run(connect(config))
    assert run["status"] == "fehler" and "Filme" in run["error"]


def test_leerer_ordner_statt_dateien_loescht_nichts(setup):
    """Typischer Fall: Laufwerk nicht eingebunden, Ordner ist leer."""
    config, lib, make = setup
    make().run_once()
    (lib / "Filme" / "film.mkv").unlink()

    make().run_once()
    assert "film.mkv" in by_path(config)
    assert "leer" in idx.last_run(connect(config))["error"]


def test_nicht_lesbarer_unterordner_loescht_nichts(setup, monkeypatch):
    config, lib, make = setup
    make().run_once()
    real_scandir = os.scandir

    def broken(path):
        if str(path).endswith("Serie A"):
            raise PermissionError(13, "Keine Berechtigung")
        return real_scandir(path)

    monkeypatch.setattr(idx.os, "scandir", broken)
    make().run_once()

    assert "Serie A/e01.mkv" in by_path(config)
    assert "nicht lesbar" in idx.last_run(connect(config))["error"]


def test_freigabe_entfernen_loescht_ihre_dateien(setup):
    config, _, make = setup
    make().run_once()
    conn = connect(config)
    animes = next(s for s in sh.list_shares(conn) if s.name == "Animes")
    sh.delete_share(conn, animes.id)
    assert set(by_path(config)) == {"film.mkv"}


# --- Abbrechen und Fortsetzen ----------------------------------------------------

def test_abbrechen_und_fortsetzen(setup, monkeypatch):
    config, _, make = setup
    indexer = make()
    real = idx.hash_file
    count = {"n": 0}

    def cancel_after_first(path, cancelled):
        count["n"] += 1
        digest = real(path, cancelled)
        if count["n"] == 1:
            indexer.cancel()
        return digest

    monkeypatch.setattr(idx, "hash_file", cancel_after_first)
    indexer.run_once()

    hashed = [r for r in by_path(config).values() if r["hash"]]
    assert len(by_path(config)) == 4 and len(hashed) == 1
    assert idx.last_run(connect(config))["status"] == "abgebrochen"

    monkeypatch.setattr(idx, "hash_file", real)
    make().run_once()
    assert all(r["hash"] for r in by_path(config).values())
    assert idx.last_run(connect(config))["status"] == "ok"


def test_abbrechen_im_scan_loescht_nichts(setup, monkeypatch):
    """Ein unvollständiger Scan darf nichts als „verschwunden“ aufräumen."""
    config, lib, make = setup
    make().run_once()
    (lib / "Animes" / "poster.jpg").unlink()
    indexer = make()
    real_iter = idx.iter_files

    def cancel_after_first_file(root, cancelled, on_error):
        for item in real_iter(root, cancelled, on_error):
            indexer.cancel()
            yield item

    monkeypatch.setattr(idx, "iter_files", cancel_after_first_file)
    indexer.run_once()

    assert "poster.jpg" in by_path(config)
    assert idx.last_run(connect(config))["status"] == "abgebrochen"


def test_zweiter_start_waehrend_lauf_wird_abgelehnt(setup, monkeypatch):
    config, _, make = setup
    indexer = make()
    started, release = threading.Event(), threading.Event()
    real = idx.hash_file

    def blocking(path, cancelled):
        started.set()
        release.wait(5)
        return real(path, cancelled)

    monkeypatch.setattr(idx, "hash_file", blocking)
    assert indexer.start() is True
    assert started.wait(5)
    assert indexer.status().running and indexer.status().phase == "hash"
    assert indexer.start() is False
    with pytest.raises(RuntimeError):
        indexer.run_once()
    release.set()
    indexer.wait(10)
    assert not indexer.status().running


def test_neustart_markiert_laufenden_lauf_als_unterbrochen(setup):
    config, _, make = setup
    conn = connect(config)
    conn.execute("INSERT INTO scan_runs (started_at, status) VALUES ('2026-01-01 00:00:00', 'running')")
    conn.commit()
    make().mark_interrupted()
    assert idx.last_run(connect(config))["status"] == "unterbrochen"


# --- Zeitplan ------------------------------------------------------------------

def run_row(config, started: datetime, status: str):
    conn = connect(config)
    conn.execute(
        "INSERT INTO scan_runs (started_at, status) VALUES (?, ?)",
        (idx.format_time(started), status),
    )
    conn.commit()


def test_zeitplan(setup):
    config, _, make = setup
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    indexer = make(interval_hours=6)

    assert indexer.due(now) is False  # noch nie manuell gescannt

    run_row(config, now - timedelta(hours=5), "ok")
    assert indexer.due(now) is False
    run_row(config, now - timedelta(hours=7), "ok")
    assert indexer.due(now) is True

    run_row(config, now - timedelta(minutes=1), "abgebrochen")
    assert indexer.due(now) is False  # vom Benutzer gestoppt: Wunsch respektieren
    run_row(config, now - timedelta(minutes=1), "unterbrochen")
    assert indexer.due(now) is True  # Neustart mitten im Lauf: weitermachen


def test_zeitplan_aus_oder_ohne_freigaben(setup, tmp_path):
    config, _, make = setup
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    run_row(config, now - timedelta(days=30), "ok")
    assert make(interval_hours=0).due(now) is False
    assert make(interval_hours=1).due(now) is True

    leer = Indexer(tmp_path / "andere-config", tmp_path, interval_hours=1)
    assert leer.due(now) is False


def test_scheduler_startet_und_stoppt(setup):
    config, _, make = setup
    indexer = make(interval_hours=1)
    run_row(config, datetime.now(timezone.utc) - timedelta(days=1), "ok")
    indexer.start_scheduler(first_delay=0, tick=0.05)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and idx.last_run(connect(config))["id"] < 2:
        time.sleep(0.05)
    indexer.stop()
    last = idx.last_run(connect(config))
    assert last["id"] >= 2 and last["status"] in ("ok", "unterbrochen")  # automatischer Lauf


# --- Einstellungen ---------------------------------------------------------------

def test_einstellungen_aus_der_umgebung(monkeypatch):
    monkeypatch.setenv("ROLE", "host")
    s = load_settings()
    assert (s.scan_interval_hours, s.hash_files) == (24.0, True)

    monkeypatch.setenv("SCAN_INTERVAL_HOURS", "0,5")
    monkeypatch.setenv("HASH_FILES", "0")
    s = load_settings()
    assert (s.scan_interval_hours, s.hash_files) == (0.5, False)


@pytest.mark.parametrize("name,value", [("SCAN_INTERVAL_HOURS", "oft"), ("SCAN_INTERVAL_HOURS", "-1"), ("HASH_FILES", "vielleicht")])
def test_ungueltige_einstellungen(monkeypatch, name, value):
    monkeypatch.setenv("ROLE", "host")
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError):
        load_settings()


# --- Oberfläche ------------------------------------------------------------------

@pytest.fixture
def web(make_client, data_dir):
    (data_dir / "Animes" / "Serie A" / "e01.mkv").write_bytes(b"x" * 2048)
    c = make_client("host")
    c.post("/login", data={"password": PASSWORD})
    return c


def test_scan_routen_brauchen_login(client):
    for method, path in [("post", "/scan/start"), ("post", "/scan/cancel"), ("get", "/scan/progress")]:
        r = getattr(client, method)(path)
        assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_scan_ohne_freigabe(web):
    web.post("/scan/start")
    assert "Lege zuerst eine Freigabe an" in web.get("/").text


def test_scan_ueber_die_oberflaeche(web):
    assert "Noch nie gescannt" in web.get("/").text
    web.post("/shares", data={"name": "Animes", "path": "Animes"})
    assert "noch nicht gescannt" in web.get("/shares").text

    assert web.post("/scan/start").status_code == 303
    web.app.state.indexer.wait(10)

    page = web.get("/").text
    assert "Scan abgeschlossen" in page and "Scan gestartet" in page
    assert "2,0 KiB" in page
    assert "100 %" in page
    assert "1 Dateien · 2,0 KiB" in web.get("/shares").text


def test_fortschrittskasten_und_abbrechen(web):
    web.post("/shares", data={"name": "Animes", "path": "Animes"})
    idle = web.get("/scan/progress")
    assert idle.status_code == 200 and 'data-running="0"' in idle.text
    assert "<html" not in idle.text  # nur ein Ausschnitt

    web.app.state.indexer._reserve()  # so tun, als läuft ein Scan
    assert 'data-running="1"' in web.get("/scan/progress").text
    assert "Scan abbrechen" in web.get("/").text

    web.post("/scan/start")  # zweiter Start wird abgelehnt
    assert "Es läuft bereits ein Scan" in web.get("/").text

    web.post("/scan/cancel")
    assert "Wird abgebrochen" in web.get("/scan/progress").text


def test_hilfsfilter():
    from app.web import filesize, localtime, number

    assert filesize(0) == "0 B" and filesize(1536) == "1,5 KiB"
    assert filesize(8 * 1024**4) == "8,0 TiB"
    assert number(1234567) == "1.234.567"
    assert localtime(None) == "–"
    os.environ["TZ"] = "Europe/Berlin"
    try:
        assert localtime("2026-01-15 10:30:00") == "15.01.2026 11:30"
    finally:
        del os.environ["TZ"]
