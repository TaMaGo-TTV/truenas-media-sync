"""Sync-Zeitfenster am Client: automatische Syncs nur zu bestimmten Zeiten, Fortsetzen im nächsten Fenster."""

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.client import connection as cm
from app.client import selection as sel_mod
from app.client import sync as sy
from app.client import syncstore as store
from app.client.sync import SyncEngine, SyncError
from app.db import connect
from tests.conftest import PASSWORD
from tests.fakehost import TOKEN, FakeHost

MTIME = 1_700_000_000_000_000_000
BODY = bytes(range(256)) * 8  # 2048 Bytes, bei 100 Bytes je Stück gut 20 Stücke


def at(weekday, hour, minute=0):
    """Ortszeit (UTC) am gewünschten Wochentag. 2026-01-05 ist ein Montag."""
    return datetime(2026, 1, 5 + weekday, hour, minute, tzinfo=timezone.utc)


@pytest.fixture
def env(tmp_path: Path):
    cfg, target = tmp_path / "cfg", tmp_path / "ziel"
    target.mkdir()
    host = FakeHost()
    conn = connect(cfg)
    cm.save_connection(conn, "host:8088", TOKEN)
    engine = SyncEngine(cfg, target, get_transport=host.transport, min_free_bytes=0, retry_delays=(0, 0, 0))
    clock = {"now": at(0, 12)}
    engine._local_now = lambda: clock["now"]
    sel_mod.toggle(conn, 1, "Animes", "")
    sy.save_schedule(conn, "6", "")
    night = sy.parse_sync_window(True, range(7), "01:00", "07:00")
    return type("Env", (), dict(cfg=cfg, target=target, host=host, conn=conn, engine=engine, clock=clock, night=night,
                                last=lambda: store.last_run(conn), run=engine.run_once))


def first_run_done(env):
    """Der erste Sync ist immer von Hand; danach ist der Planer zuständig."""
    env.host.add("a.mkv", b"a" * 50, MTIME)
    env.run("manuell")
    assert env.last()["status"] == "ok"


# --- Einstellung --------------------------------------------------------------------------------------------------------

def test_aus_ist_der_standard(env):
    assert sy.get_sync_window(env.conn) is None


def test_speichern_und_lesen(env):
    sy.set_sync_window(env.conn, env.night)
    w = sy.get_sync_window(env.conn)
    assert (w.days, w.start_min, w.end_min) == (tuple(range(7)), 60, 420)
    sy.set_sync_window(env.conn, None)
    assert sy.get_sync_window(env.conn) is None


@pytest.mark.parametrize("enabled,days,start,end,message", [
    (True, [], "01:00", "07:00", "Wochentag"),
    (True, ["9"], "01:00", "07:00", "Wochentag"),
    (True, ["x"], "01:00", "07:00", "Wochentag"),
    (True, [0], "25:00", "07:00", "Uhrzeit"),
    (True, [0], "01:00", "", "Uhrzeit"),
    (True, [0], "03:00", "03:00", "nicht gleich"),
])
def test_ungueltige_eingaben(enabled, days, start, end, message):
    with pytest.raises(SyncError, match=message):
        sy.parse_sync_window(enabled, days, start, end)


def test_ausgeschaltet_prueft_nichts():
    assert sy.parse_sync_window(False, [], "unsinn", "") is None


def test_beschaedigte_einstellung_gilt_als_aus(env):
    for raw in ("kaputt", "{}", '{"days": [], "start": 60, "end": 420}', '{"days": [1], "start": 60, "end": 60}',
                '{"days": [1], "start": 99999, "end": 60}', "[1, 2]"):
        sy.set_setting(env.conn, "sync_window", raw)
        assert sy.get_sync_window(env.conn) is None, raw


# --- Nächstes offenes Fenster -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("window,after,expected", [
    ("01:00-07:00", at(0, 12), at(1, 1)),        # Montag mittag -> Dienstag 01:00
    ("01:00-07:00", at(0, 3), at(0, 3)),         # schon offen
    ("01:00-07:00", at(0, 0, 30), at(0, 1)),     # kurz davor
    ("01:00-07:00", at(0, 7), at(1, 1)),         # Ende zählt nicht mehr
    ("22:00-06:00", at(0, 12), at(0, 22)),       # über Mitternacht
    ("22:00-06:00", at(1, 3), at(1, 3)),         # nachts, Fenster von Montag her noch offen
])
def test_naechstes_offenes_fenster(window, after, expected):
    start, end = window.split("-")
    w = sy.parse_sync_window(True, range(7), start, end)
    assert sy.next_open(w, after) == expected


def test_naechstes_fenster_nur_an_gewaehlten_tagen():
    w = sy.parse_sync_window(True, [5, 6], "10:00", "12:00")  # Sa, So
    assert sy.next_open(w, at(0, 12)) == at(5, 10)
    assert sy.next_open(w, at(5, 13)) == at(6, 10)


# --- Wann startet der Planer? ---------------------------------------------------------------------------------------------

def test_ohne_zeitfenster_wie_bisher(env):
    first_run_done(env)
    assert env.engine.due(store.utc_now() + timedelta(hours=7)) is True


def test_innerhalb_des_zeitfensters_startet_er(env):
    first_run_done(env)
    sy.set_sync_window(env.conn, env.night)
    env.clock["now"] = at(1, 3)
    assert env.engine.due(store.utc_now() + timedelta(hours=7)) is True


def test_ausserhalb_des_zeitfensters_startet_nichts(env):
    first_run_done(env)
    sy.set_sync_window(env.conn, env.night)
    env.clock["now"] = at(1, 12)
    assert env.engine.due(store.utc_now() + timedelta(hours=7)) is False


def test_der_erste_sync_bleibt_manuell_auch_im_zeitfenster(env):
    sy.set_sync_window(env.conn, env.night)
    env.clock["now"] = at(1, 3)
    assert env.engine.due(store.utc_now() + timedelta(hours=100)) is False  # noch nie gelaufen


def test_pausierter_sync_geht_im_naechsten_fenster_weiter(env):
    first_run_done(env)
    sy.set_sync_window(env.conn, env.night)
    run_id = store.start_run(env.conn, store.format_time(store.utc_now()), "Zeitplan")
    totals = {k: 0 for k in ("planned_files", "planned_bytes", "downloaded_files", "downloaded_bytes", "adopted_files",
                              "conflicts", "skipped_files", "failed_files")}
    store.finish_run(env.conn, run_id, store.PAUSED, totals, None)
    env.clock["now"] = at(1, 12)
    assert env.engine.due() is False  # tagsüber: wartet
    env.clock["now"] = at(1, 2)
    assert env.engine.due() is True  # sofort, nicht erst nach dem Zeitabstand


def test_naechster_start_wird_im_dashboard_angepasst(env):
    sy.set_sync_window(env.conn, env.night)
    run_id = store.start_run(env.conn, "2026-01-05 10:00:00", "manuell")
    store.finish_run(env.conn, run_id, store.OK, {k: 0 for k in ("planned_files", "planned_bytes", "downloaded_files",
        "downloaded_bytes", "adopted_files", "conflicts", "skipped_files", "failed_files")}, None)
    env.clock["now"] = at(0, 12)
    # Abstand 6 h: wäre um 16:00 fällig, aber das Fenster öffnet erst Dienstag 01:00
    assert env.engine.next_run_at(env.conn) == at(1, 1)
    sy.set_sync_window(env.conn, None)
    assert env.engine.next_run_at(env.conn) == datetime(2026, 1, 5, 16, tzinfo=timezone.utc)


# --- Laufender Sync ---------------------------------------------------------------------------------------------------------

def run_with_window_closing(env, reason, close_after=300):
    """Ein Sync läuft, mitten drin geht das Zeitfenster zu. Liefert die Ergebnisse von enforce_window()."""
    env.host.add("gross.mkv", BODY * 4, MTIME + 1)  # 8 KB, bei 100 Byte je Stück gut 80 Stücke
    results = []

    def on_chunk(sent):
        if sent >= close_after and not results:
            env.clock["now"] = at(1, 8)  # 08:00: das Fenster 01:00 bis 07:00 ist zu
            results.append(env.engine.enforce_window())

    env.host.on_chunk = on_chunk
    env.run(reason)
    return results


def test_automatischer_sync_wird_am_ende_des_zeitfensters_angehalten(env):
    sy.set_sync_window(env.conn, env.night)
    env.clock["now"] = at(1, 3)
    results = run_with_window_closing(env, "Zeitplan")
    assert results == [True]
    run = env.last()
    assert run["status"] == "pausiert" and run["error"] is None
    assert not (env.target / "Animes" / "gross.mkv").exists()
    parts = list((env.target / "Animes").glob("*.part"))
    assert len(parts) == 1 and 0 < parts[0].stat().st_size < len(BODY) * 4  # angefangen, nicht fertig


def test_im_naechsten_fenster_geht_es_dort_weiter_wo_es_aufgehoert_hat(env):
    first_run_done(env)
    sy.set_sync_window(env.conn, env.night)
    env.clock["now"] = at(1, 3)
    run_with_window_closing(env, "Zeitplan")
    assert env.last()["status"] == "pausiert"
    env.host.on_chunk = None
    before = len(env.host.file_requests())
    env.clock["now"] = at(2, 2)  # nächste Nacht
    assert env.engine.due() is True
    env.run("Zeitplan")
    assert env.last()["status"] == "ok"
    assert (env.target / "Animes" / "gross.mkv").read_bytes() == BODY * 4
    resumed = env.host.file_requests()[before:]
    assert resumed and resumed[0][2] and resumed[0][2].startswith("bytes=")  # fortgesetzt statt von vorn
    assert not list(env.target.rglob("*.part"))


def test_von_hand_gestarteter_sync_laeuft_durch(env):
    sy.set_sync_window(env.conn, env.night)
    env.clock["now"] = at(1, 12)  # mitten am Tag, außerhalb des Fensters
    results = run_with_window_closing(env, "manuell")
    assert results == [False]
    assert env.last()["status"] == "ok" and (env.target / "Animes" / "gross.mkv").read_bytes() == BODY * 4


def test_ohne_zeitfenster_wird_nichts_angehalten(env):
    env.clock["now"] = at(1, 12)
    results = run_with_window_closing(env, "Zeitplan")
    assert results == [False] and env.last()["status"] == "ok"


def test_innerhalb_des_zeitfensters_wird_nichts_angehalten(env):
    sy.set_sync_window(env.conn, sy.parse_sync_window(True, range(7), "01:00", "23:00"))
    env.clock["now"] = at(1, 3)
    env.host.add("gross.mkv", BODY * 4, MTIME + 1)
    calls = []
    env.host.on_chunk = lambda sent: calls.append(env.engine.enforce_window())
    env.run("Zeitplan")
    assert calls and not any(calls) and env.last()["status"] == "ok"


def test_enforce_ohne_laufenden_sync(env):
    sy.set_sync_window(env.conn, env.night)
    env.clock["now"] = at(1, 12)
    assert env.engine.enforce_window() is False
    assert not env.engine._cancel.is_set()  # nichts angestoßen


def test_nutzerabbruch_bleibt_abgebrochen_nicht_pausiert(env):
    env.host.add("gross.mkv", BODY * 4, MTIME + 1)
    env.host.on_chunk = lambda sent: env.engine.cancel() if sent > 300 else None
    env.run("Zeitplan")
    assert env.last()["status"] == "abgebrochen"


def test_ein_neuer_lauf_beginnt_ohne_altes_pausenzeichen(env):
    sy.set_sync_window(env.conn, env.night)
    env.clock["now"] = at(1, 3)
    run_with_window_closing(env, "Zeitplan")
    assert env.last()["status"] == "pausiert"
    # Danach bricht der Benutzer einen Lauf selbst ab: das ist „abgebrochen“ und nicht „pausiert“
    env.host.on_chunk = lambda sent: env.engine.cancel() if sent > 300 else None
    env.run("manuell")
    assert env.last()["status"] == "abgebrochen"


def test_planer_prueft_das_zeitfenster_regelmaessig(env, monkeypatch):
    calls = []
    monkeypatch.setattr(env.engine, "enforce_window", lambda: calls.append(1) or False)
    monkeypatch.setattr(env.engine, "due", lambda: False)
    env.engine.start_scheduler(first_delay=0, tick=0.01)
    deadline = time.monotonic() + 5
    while len(calls) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    env.engine.stop()
    assert len(calls) >= 3


# --- Seiten -------------------------------------------------------------------------------------------------------------------

@pytest.fixture
def web(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    return c


def test_einstellungen_zeigen_das_zeitfenster(web):
    page = web.get("/settings").text
    assert "Automatische Syncs nur in diesem Zeitfenster" in page
    assert 'name="window_enabled"' in page and 'value="01:00"' in page and 'value="07:00"' in page
    assert "checked" in page and page.count('name="window_days"') == 7


def test_speichern_ueber_die_seite(web):
    r = web.post("/settings/sync", data={"interval": "6", "subdir": "", "window_enabled": "1",
                                         "window_days": ["0", "1", "2"], "window_start": "22:30", "window_end": "06:15"})
    assert r.status_code == 303
    conn = connect(web.app.state.settings.config_dir)
    w = sy.get_sync_window(conn)
    assert (w.days, w.start_min, w.end_min) == ((0, 1, 2), 22 * 60 + 30, 6 * 60 + 15)
    assert w.label == "Mo, Di, Mi 22:30–06:15"
    page = web.get("/settings").text
    assert 'value="22:30"' in page and 'value="06:15"' in page


def test_ausschalten_ueber_die_seite(web):
    web.post("/settings/sync", data={"interval": "6", "subdir": "", "window_enabled": "1", "window_days": ["0"],
                                     "window_start": "01:00", "window_end": "02:00"})
    web.post("/settings/sync", data={"interval": "6", "subdir": ""})  # Haken fehlt = aus
    assert sy.get_sync_window(connect(web.app.state.settings.config_dir)) is None


def test_fehler_speichert_nichts(web):
    conn = connect(web.app.state.settings.config_dir)
    web.post("/settings/sync", data={"interval": "3", "subdir": "alt"})
    r = web.post("/settings/sync", data={"interval": "12", "subdir": "neu", "window_enabled": "1",
                                         "window_days": ["0"], "window_start": "03:00", "window_end": "03:00"})
    assert r.status_code == 303
    assert "nicht gleich" in web.get("/settings").text
    assert sy.get_interval_hours(conn) == 3 and sy.get_subdir(conn) == "alt"  # alles beim Alten
    assert sy.get_sync_window(conn) is None


def test_dashboard_zeigt_zeitfenster_und_pause(web):
    conn = connect(web.app.state.settings.config_dir)
    sy.set_sync_window(conn, sy.parse_sync_window(True, range(7), "01:00", "07:00"))
    run_id = store.start_run(conn, store.format_time(store.utc_now()), "Zeitplan")
    totals = {k: 0 for k in ("planned_files", "planned_bytes", "downloaded_files", "downloaded_bytes", "adopted_files",
                              "conflicts", "skipped_files", "failed_files")}
    store.finish_run(conn, run_id, store.PAUSED, totals, None)
    page = web.get("/sync/progress").text
    assert "Sync pausiert (Zeitfenster zu Ende)" in page and "täglich 01:00–07:00" in page
    assert "dort weiter, wo es aufgehört hat" in page


def test_vorschau_knopf_ist_grammatisch_richtig(web):
    page = web.get("/settings").text
    assert "Vorschau: Was wird beim nächsten Sync umbenannt oder entfernt?" in page
    assert "würde jetzt" not in page
