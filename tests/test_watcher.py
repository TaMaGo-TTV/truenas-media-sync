import sqlite3
import threading
import time
from pathlib import Path

import pytest

from app.config import load_settings
from app.db import connect
from app.host import indexer as idx
from app.host import watcher as wmod
from app.host.indexer import Indexer
from app.host.watcher import ChangeTracker, Watcher
from tests.conftest import PASSWORD
from tests.helpers import by_path, xxh


def wait_for(condition, timeout=15.0, step=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(step)
    return False


@pytest.fixture(autouse=True)
def schnelle_ueberwachung(monkeypatch):
    monkeypatch.setattr(wmod, "DEBOUNCE_MS", 100)
    monkeypatch.setattr(wmod, "RUST_TIMEOUT_MS", 200)
    monkeypatch.setattr(wmod, "POLL_DELAY_MS", 200)


# --- ChangeTracker ---------------------------------------------------------------

class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_tracker_meldet_erst_nach_ruhe():
    clock = Clock()
    t = ChangeTracker(settle_seconds=60, max_wait_seconds=1800, clock=clock)
    assert not t.has_settled() and t.settled() == set()

    t.note([1])
    clock.now += 59
    assert not t.has_settled()
    t.note([1])  # neues Ereignis: Wartezeit beginnt von vorn
    clock.now += 59
    assert not t.has_settled()
    clock.now += 2
    assert t.has_settled() and t.settled() == {1}


def test_tracker_hoechstwartezeit_bei_dauer_upload():
    clock = Clock()
    t = ChangeTracker(settle_seconds=60, max_wait_seconds=300, clock=clock)
    for _ in range(40):  # alle 10 s ein Ereignis, nie 60 s Ruhe
        t.note([1])
        clock.now += 10
    assert t.has_settled()


def test_tracker_take_forget_clear_pending():
    clock = Clock()
    t = ChangeTracker(settle_seconds=10, clock=clock)
    t.note([1, 2])
    clock.now += 5
    t.note([3])
    assert t.pending() == {1: 5, 2: 5, 3: 0}
    clock.now += 6
    assert t.take_settled() == {1, 2}
    assert t.pending() == {3: 6}
    t.forget(3)
    assert t.pending() == {}
    t.note([4])
    t.clear()
    assert t.pending() == {}


# --- Watcher ---------------------------------------------------------------------

@pytest.fixture
def roots(tmp_path: Path):
    a, b = tmp_path / "a", tmp_path / "b"
    (a / "sub").mkdir(parents=True)
    b.mkdir()
    return {1: a.resolve(), 2: b.resolve()}


def make_watcher(roots, **kwargs):
    tracker = ChangeTracker(settle_seconds=0.2)
    w = Watcher(lambda: list(roots.items()), tracker, **kwargs)
    w.start()
    assert wait_for(lambda: w.mode in (wmod.MODE_ACTIVE, wmod.MODE_POLLING))
    time.sleep(0.5)  # Überwachung ist wirklich angelaufen
    return w, tracker


def test_neue_datei_wird_der_richtigen_freigabe_zugeordnet(roots):
    w, tracker = make_watcher(roots)
    try:
        (roots[1] / "sub" / "neu.mkv").write_bytes(b"x")
        assert wait_for(lambda: 1 in tracker.pending())
        assert 2 not in tracker.pending()
        assert w.mode == wmod.MODE_ACTIVE and w.watched == 2
    finally:
        w.stop()


def test_neuer_unterordner_und_datei_darin(roots):
    w, tracker = make_watcher(roots)
    try:
        (roots[2] / "neuer-ordner").mkdir()
        assert wait_for(lambda: 2 in tracker.pending())
        tracker.clear()
        time.sleep(0.5)
        (roots[2] / "neuer-ordner" / "tief.mkv").write_bytes(b"y")
        assert wait_for(lambda: 2 in tracker.pending())
    finally:
        w.stop()


def test_versteckte_dateien_werden_ignoriert(roots):
    w, tracker = make_watcher(roots)
    try:
        (roots[1] / ".versteckt").write_bytes(b"x")
        (roots[1] / ".ordner").mkdir()
        (roots[1] / ".ordner" / "datei").write_bytes(b"x")
        time.sleep(1.5)
        assert tracker.pending() == {}
        (roots[1] / "sichtbar.mkv").write_bytes(b"x")
        assert wait_for(lambda: 1 in tracker.pending())
    finally:
        w.stop()


def test_abfrage_modus(roots):
    w, tracker = make_watcher(roots, force_polling=True)
    try:
        assert w.mode == wmod.MODE_POLLING
        (roots[1] / "neu.mkv").write_bytes(b"x")
        assert wait_for(lambda: 1 in tracker.pending())
    finally:
        w.stop()


def test_wechsel_auf_abfrage_wenn_ueberwachung_nicht_geht(roots, monkeypatch):
    real = wmod.watch
    calls = []

    def failing(*paths, **kwargs):
        calls.append(kwargs.get("force_polling"))
        if not kwargs.get("force_polling"):
            raise OSError("OS file watch limit reached")
        return real(*paths, **kwargs)

    monkeypatch.setattr(wmod, "watch", failing)
    w, tracker = make_watcher(roots)
    try:
        assert w.mode == wmod.MODE_POLLING
        assert "limit" in w.message and calls[:2] == [None, True]
        (roots[2] / "neu.mkv").write_bytes(b"x")
        assert wait_for(lambda: 2 in tracker.pending())
    finally:
        w.stop()


def test_neue_freigabe_nach_refresh(roots):
    current = {1: roots[1]}  # Liste, die sich später ändert
    tracker = ChangeTracker(settle_seconds=0.2)
    w = Watcher(lambda: list(current.items()), tracker)
    w.start()
    try:
        assert wait_for(lambda: w.mode == wmod.MODE_ACTIVE and w.watched == 1)
        current[2] = roots[2]
        w.refresh()
        assert wait_for(lambda: w.watched == 2)
        time.sleep(0.5)
        (roots[2] / "neu.mkv").write_bytes(b"x")
        assert wait_for(lambda: 2 in tracker.pending())
    finally:
        w.stop()


def test_ohne_freigaben(tmp_path):
    tracker = ChangeTracker()
    w = Watcher(lambda: [], tracker)
    w.start()
    try:
        assert wait_for(lambda: w.mode == wmod.MODE_NO_SHARES)
    finally:
        w.stop()
    assert w.mode == wmod.MODE_STOPPED


# --- Zusammenspiel mit dem Indexer --------------------------------------------------

def ids(config):
    conn = connect(config)
    return {s.name: s.id for s in idx.shares_mod.list_shares(conn)}


def test_vor_dem_ersten_scan_startet_nichts_automatisch(setup):
    config, lib, make = setup
    indexer = make(settle_seconds=0)
    indexer.tracker.note(ids(config).values())
    indexer._auto_tick(0.0)
    assert not indexer.status().running
    assert indexer.tracker.pending() == {}  # verworfen, der erste Scan ist manuell
    assert idx.last_run(connect(config)) is None


def test_auto_tick_scannt_nur_betroffene_freigabe(setup):
    config, lib, make = setup
    make().run_once()
    (lib / "Filme" / "neu.mkv").write_bytes(b"neuer film")
    (lib / "Animes" / "unbemerkt.mkv").write_bytes(b"wird noch nicht gesehen")

    indexer = make(settle_seconds=0)
    indexer.tracker.note([ids(config)["Filme"]])
    indexer._auto_tick(time.monotonic())
    indexer.wait(10)

    files = by_path(config)
    assert files["neu.mkv"]["hash"] == xxh(b"neuer film")
    assert "unbemerkt.mkv" not in files  # Animes wurde nicht gescannt
    run = idx.last_run(connect(config))
    assert run["reason"] == "Änderung in: Filme" and run["status"] == "ok"


def test_auto_tick_wartet_auf_ruhe(setup):
    config, lib, make = setup
    make().run_once()
    indexer = make(settle_seconds=3600)
    indexer.tracker.note([ids(config)["Filme"]])
    indexer._auto_tick(time.monotonic())
    assert not indexer.status().running
    assert indexer.tracker.pending()  # bleibt vorgemerkt


def test_nach_manuellem_abbruch_pause(setup):
    config, lib, make = setup
    make().run_once()
    indexer = make(settle_seconds=0)
    indexer.cancel()
    indexer.tracker.note([ids(config)["Filme"]])
    indexer._auto_tick(time.monotonic())
    assert not indexer.status().running and indexer.tracker.pending()

    indexer._auto_tick(time.monotonic() + idx.PAUSE_AFTER_CANCEL + 1,
                       now=time.monotonic() + idx.PAUSE_AFTER_CANCEL + 1)
    indexer.wait(10)
    assert idx.last_run(connect(config))["reason"].startswith("Änderung in")


def test_faellige_zeitplan_scans_tragen_den_grund(setup):
    config, lib, make = setup
    conn = connect(config)
    conn.execute("INSERT INTO scan_runs (started_at, status) VALUES ('2020-01-01 00:00:00', 'ok')")
    conn.commit()
    indexer = make(interval_hours=1)
    indexer._auto_tick(-1000.0, now=0.0)
    indexer.wait(10)
    assert idx.last_run(connect(config))["reason"] == "Zeitplan"


def test_ausgeschaltete_erkennung(setup):
    config, lib, make = setup
    make().run_once()
    indexer = make(watch_changes=False, settle_seconds=0)
    indexer.tracker.note([ids(config)["Filme"]])
    indexer._auto_tick(time.monotonic())
    assert not indexer.status().running
    indexer.start_scheduler(first_delay=0)
    assert indexer.watcher is None
    indexer.stop()


def test_aenderung_waehrend_des_laufs_wird_gleich_nachgescannt(setup, monkeypatch):
    config, lib, make = setup
    indexer = make(settle_seconds=0)
    names = ids(config)
    real = idx.hash_file
    fired = []

    def hook(path, cancelled):
        if not fired:
            fired.append(path)
            (lib / "Filme" / "waehrend-des-scans.mkv").write_bytes(b"gerade hochgeladen")
            indexer.tracker.note([names["Filme"]])
        return real(path, cancelled)

    monkeypatch.setattr(idx, "hash_file", hook)
    indexer.run_once(share_ids={names["Animes"]})  # nur Animes angefordert

    files = by_path(config)
    assert files["waehrend-des-scans.mkv"]["hash"] == xxh(b"gerade hochgeladen")
    assert all(r["hash"] for r in files.values())  # auch das unterbrochene Hashen ging weiter
    assert idx.last_run(connect(config))["status"] == "ok"


def test_ende_zu_ende_neue_datei_landet_von_selbst_im_index(setup):
    config, lib, make = setup
    make().run_once()  # erster Scan ist manuell

    indexer = make(settle_seconds=0.5, interval_hours=0)
    indexer.start_scheduler(first_delay=0, tick=0.1)
    try:
        assert wait_for(lambda: indexer.watcher.mode == wmod.MODE_ACTIVE)
        time.sleep(0.5)
        (lib / "Animes" / "Serie A" / "e03.mkv").write_bytes(b"episode drei")
        assert wait_for(lambda: "Serie A/e03.mkv" in by_path(config), timeout=20)
        assert wait_for(lambda: by_path(config)["Serie A/e03.mkv"]["hash"] == xxh(b"episode drei"))
        indexer.wait(10)
        assert idx.last_run(connect(config))["reason"] == "Änderung in: Animes"

        (lib / "Animes" / "poster.jpg").unlink()
        assert wait_for(lambda: "poster.jpg" not in by_path(config), timeout=20)
    finally:
        indexer.stop()


def test_watch_status(setup):
    config, lib, make = setup
    indexer = make(settle_seconds=30)
    conn = connect(config)
    status = indexer.watch_status(conn)
    assert status["mode"] == "inaktiv" and status["pending"] == []
    indexer.tracker.note([ids(config)["Animes"]])
    assert indexer.watch_status(conn)["pending"][0]["name"] == "Animes"


# --- Datenbank und Einstellungen ----------------------------------------------------

def test_alte_datenbank_bekommt_neue_spalte(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    old = sqlite3.connect(cfg / "app.db")
    old.executescript(
        """
        CREATE TABLE scan_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL,
          finished_at TEXT, status TEXT NOT NULL, files_seen INTEGER NOT NULL DEFAULT 0,
          new_files INTEGER NOT NULL DEFAULT 0, changed_files INTEGER NOT NULL DEFAULT 0,
          removed_files INTEGER NOT NULL DEFAULT 0, hashed INTEGER NOT NULL DEFAULT 0, error TEXT);
        INSERT INTO scan_runs (started_at, status) VALUES ('2026-01-01 00:00:00', 'ok');
        """
    )
    old.commit()
    old.close()

    conn = connect(cfg)
    run = idx.last_run(conn)
    assert run["status"] == "ok" and run["reason"] is None
    connect(cfg)  # zweites Öffnen darf nicht an der vorhandenen Spalte scheitern


def test_einstellungen_der_erkennung(monkeypatch):
    monkeypatch.setenv("ROLE", "host")
    s = load_settings()
    assert (s.watch_changes, s.watch_settle_seconds) == (True, 60.0)
    monkeypatch.setenv("WATCH_CHANGES", "0")
    monkeypatch.setenv("WATCH_SETTLE_SECONDS", "120")
    s = load_settings()
    assert (s.watch_changes, s.watch_settle_seconds) == (False, 120.0)
    monkeypatch.setenv("WATCH_SETTLE_SECONDS", "bald")
    with pytest.raises(RuntimeError):
        load_settings()


# --- Oberfläche ------------------------------------------------------------------

def test_dashboard_zeigt_erkennung_und_wartende_aenderung(make_client, data_dir):
    c = make_client("host")
    c.post("/login", data={"password": PASSWORD})
    c.post("/shares", data={"name": "Animes", "path": "Animes"})
    page = c.get("/").text
    assert "Neue Dateien erkennen" in page and "inaktiv" in page  # Test-App ohne Serverstart

    share_id = next(iter(ids(c.app.state.settings.config_dir).values()))
    c.app.state.indexer.tracker.note([share_id])
    assert "Änderung in „Animes“" in c.get("/").text


def test_freigabe_aendern_startet_ueberwachung_neu(make_client, data_dir):
    c = make_client("host")
    c.post("/login", data={"password": PASSWORD})
    calls = []
    c.app.state.indexer.refresh_watcher = lambda: calls.append(1)
    c.post("/shares", data={"name": "Animes", "path": "Animes"})
    share_id = next(iter(ids(c.app.state.settings.config_dir).values()))
    c.post(f"/shares/{share_id}/delete")
    assert len(calls) == 2


def test_serverstart_und_ende_mit_ueberwachung(make_client, data_dir):
    """Beim echten Start (mit Lifespan) laufen Zeitplan und Überwachung und enden sauber."""
    from fastapi.testclient import TestClient

    c = make_client("host")
    with TestClient(c.app) as live:
        indexer = live.app.state.indexer
        assert wait_for(lambda: indexer.watcher is not None)
        assert indexer._scheduler.is_alive()
    assert not indexer._scheduler.is_alive()
    assert indexer.watcher.mode == wmod.MODE_STOPPED
