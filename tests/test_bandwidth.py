"""Bandbreitenlimit mit Zeitfenstern (Host)."""

import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import connect
from app.host import bandwidth as bw
from app.host import clients as cl
from app.host import shares as sh
from app.host.bandwidth import BandwidthError, MB
from app.main import create_app
from tests.conftest import PASSWORD


def at(weekday, hour, minute=0):
    """Ein Zeitpunkt am gewünschten Wochentag (0 = Montag). 2026-01-05 ist ein Montag."""
    return datetime(2026, 1, 5 + weekday, hour, minute, tzinfo=timezone.utc)


# --- Eingaben -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("", 0), (None, 0), ("0", 0), ("  ", 0), ("0,0", 0),
    ("2", 2 * MB), ("2,5", int(2.5 * MB)), ("2.5", int(2.5 * MB)), (" 6 ", 6 * MB), ("0,05", int(0.05 * MB)),
])
def test_limit_lesen(text, expected):
    assert bw.parse_limit(text) == expected


@pytest.mark.parametrize("text", ["abc", "-1", "0,01", "100001", "nan", "inf", "2 MB", "1e400"])
def test_ungueltiges_limit(text):
    with pytest.raises(BandwidthError):
        bw.parse_limit(text)


@pytest.mark.parametrize("text,expected", [("00:00", 0), ("22:30", 1350), ("6:05", 365), ("23:59", 1439)])
def test_uhrzeit_lesen(text, expected):
    assert bw.parse_time(text) == expected


@pytest.mark.parametrize("text", ["", "24:00", "12:60", "abc", "12", "12:30:00", "-1:00", "22.30"])
def test_ungueltige_uhrzeit(text):
    with pytest.raises(BandwidthError):
        bw.parse_time(text)


def test_anzeige():
    assert bw.to_mbs(int(2.5 * MB)) == "2,5" and bw.to_mbs(6 * MB) == "6" and bw.to_mbs(int(0.05 * MB)) == "0,05"
    assert bw.to_mbit(6 * MB) == "50"  # 6 MB/s ≈ 50 Mbit/s


# --- Zeitfenster ---------------------------------------------------------------------------------------------------

def win(days, start, end, limit=MB, id=1):
    return bw.Window(id, tuple(days), bw.parse_time(start), bw.parse_time(end), limit)


def test_fenster_am_tag():
    w = win(range(7), "08:00", "18:00")
    assert w.matches(at(2, 8, 0)) and w.matches(at(2, 17, 59))
    assert not w.matches(at(2, 18, 0)) and not w.matches(at(2, 7, 59))  # Ende gilt nicht mehr


def test_fenster_nur_an_bestimmten_tagen():
    w = win((0, 1, 2, 3, 4), "08:00", "18:00")
    assert w.matches(at(4, 12)) and not w.matches(at(5, 12)) and not w.matches(at(6, 12))


def test_fenster_ueber_mitternacht_gilt_ab_dem_starttag():
    w = win((4,), "22:00", "06:00")  # nur Freitag-Nacht
    assert w.matches(at(4, 22)) and w.matches(at(4, 23, 59))  # Freitagabend
    assert w.matches(at(5, 0)) and w.matches(at(5, 5, 59))  # Samstag früh gehört noch dazu
    assert not w.matches(at(5, 6)) and not w.matches(at(5, 22))  # Samstagabend nicht
    assert not w.matches(at(4, 5))  # Freitag früh gehört zur Nacht von Donnerstag


def test_fenster_ueber_mitternacht_sonntag_auf_montag():
    w = win((6,), "22:00", "06:00")
    assert w.matches(at(6, 23)) and w.matches(at(0, 3)) and not w.matches(at(0, 22))


def test_bezeichnungen():
    assert win(range(7), "22:00", "06:00").label == "täglich 22:00–06:00"
    assert win((0, 1, 2, 3, 4), "08:00", "18:00").label == "Mo–Fr 08:00–18:00"
    assert win((5, 6), "08:00", "18:00").label == "Sa–So 08:00–18:00"
    assert win((0, 2), "08:00", "18:00").label == "Mo, Mi 08:00–18:00"


def test_aktives_limit():
    windows = [win(range(7), "22:00", "06:00", 0, id=1), win(range(7), "08:00", "18:00", 2 * MB, id=2)]
    night = bw.active_limit(3 * MB, windows, at(1, 23))
    assert night.limit_bps is None and "22:00–06:00" in night.source  # unbegrenzt im Fenster
    day = bw.active_limit(3 * MB, windows, at(1, 10))
    assert day.limit_bps == 2 * MB
    other = bw.active_limit(3 * MB, windows, at(1, 19))
    assert other.limit_bps == 3 * MB and other.source == "Standard"
    assert bw.active_limit(0, [], at(1, 19)).limit_bps is None


def test_bei_ueberschneidung_gilt_das_erste():
    windows = [win(range(7), "08:00", "18:00", MB, id=1), win(range(7), "10:00", "12:00", 5 * MB, id=2)]
    assert bw.active_limit(0, windows, at(0, 11)).limit_bps == MB


def test_ortszeit_folgt_tz(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Berlin")
    assert bw.local_now().utcoffset() in (timedelta(hours=1), timedelta(hours=2))
    monkeypatch.setenv("TZ", "Kein/Gueltig")
    assert bw.local_now().utcoffset() == timedelta(0)


# --- Speicherung -------------------------------------------------------------------------------------------------

@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "cfg")
    yield c
    c.close()


def test_standardlimit_speichern(conn):
    assert bw.get_default(conn) == 0
    assert bw.set_default(conn, "4") == 4 * MB and bw.get_default(conn) == 4 * MB
    assert bw.set_default(conn, "") == 0 and bw.get_default(conn) == 0
    with pytest.raises(BandwidthError):
        bw.set_default(conn, "viel")
    assert bw.get_default(conn) == 0


def test_fenster_anlegen_und_entfernen(conn):
    w = bw.add_window(conn, ["4", "0", "0"], "22:00", "06:00", "10")
    assert w.days == (0, 4) and (w.start_min, w.end_min, w.limit_bps) == (1320, 360, 10 * MB)
    assert bw.list_windows(conn) == [w]
    assert bw.remove_window(conn, w.id) is True and bw.remove_window(conn, w.id) is False
    assert bw.list_windows(conn) == []


@pytest.mark.parametrize("days,start,end,limit,message", [
    ([], "22:00", "06:00", "1", "Wochentag"),
    (["7"], "22:00", "06:00", "1", "Wochentag"),
    (["x"], "22:00", "06:00", "1", "Wochentag"),
    (["0"], "22:00", "22:00", "1", "nicht gleich"),
    (["0"], "25:00", "06:00", "1", "Uhrzeit"),
    (["0"], "22:00", "06:00", "abc", "Zahl"),
])
def test_ungueltige_fenster(conn, days, start, end, limit, message):
    with pytest.raises(BandwidthError, match=message):
        bw.add_window(conn, days, start, end, limit)
    assert bw.list_windows(conn) == []


def test_hoechstzahl_an_fenstern(conn):
    for _ in range(bw.MAX_WINDOWS):
        bw.add_window(conn, [0], "01:00", "02:00", "1")
    with pytest.raises(BandwidthError, match="Mehr als"):
        bw.add_window(conn, [0], "01:00", "02:00", "1")


# --- Einstellung lesen (zwischengespeichert) ----------------------------------------------------------------------

def test_policy_liest_und_merkt_sich_die_einstellung(tmp_path):
    conn = connect(tmp_path / "cfg")
    ticks = [0.0]
    policy = bw.Policy(tmp_path / "cfg", now=lambda: at(1, 12), clock=lambda: ticks[0])
    assert policy.current().limit_bps is None
    bw.set_default(conn, "3")
    assert policy.current().limit_bps is None  # noch aus dem Zwischenspeicher
    ticks[0] += bw.POLICY_TTL + 1
    assert policy.current().limit_bps == 3 * MB
    bw.set_default(conn, "1")
    policy.invalidate()
    assert policy.current().limit_bps == 1 * MB
    conn.close()


def test_policy_folgt_der_uhr(tmp_path):
    conn = connect(tmp_path / "cfg")
    bw.add_window(conn, range(7), "22:00", "06:00", "")
    bw.set_default(conn, "2")
    clock = {"now": at(1, 12)}
    policy = bw.Policy(tmp_path / "cfg", now=lambda: clock["now"])
    assert policy.current().limit_bps == 2 * MB
    clock["now"] = at(1, 23)
    assert policy.current().limit_bps is None
    conn.close()


# --- Bremse -------------------------------------------------------------------------------------------------------

class FakePolicy:
    def __init__(self, limit):
        self.limit = limit

    def current(self):
        return bw.Active(self.limit, "Standard")


def make_throttle(limit):
    ticks = [100.0]
    policy = FakePolicy(limit)
    return bw.Throttle(policy, clock=lambda: ticks[0]), policy, ticks


def test_ohne_limit_keine_wartezeit():
    t, _, _ = make_throttle(None)
    assert [t.reserve(MB) for _ in range(5)] == [0.0] * 5


def test_blocke_werden_nacheinander_eingeplant():
    t, _, _ = make_throttle(MB)  # 1 MB/s
    delays = [t.reserve(MB // 4) for _ in range(4)]
    assert delays == pytest.approx([0.0, 0.25, 0.5, 0.75])


def test_mehrere_downloads_teilen_sich_das_limit():
    t, _, _ = make_throttle(MB)
    a = [t.reserve(MB // 4) for _ in range(2)]
    b = [t.reserve(MB // 4) for _ in range(2)]
    assert a + b == pytest.approx([0.0, 0.25, 0.5, 0.75])  # zusammen 1 MB/s, nicht je Download


def test_pause_wird_nicht_aufgespart():
    t, _, ticks = make_throttle(MB)
    t.reserve(MB // 4)
    ticks[0] += 60  # lange nichts gesendet
    assert t.reserve(MB // 4) == 0.0
    assert t.reserve(MB // 4) == pytest.approx(0.25)  # kein Stoß mit aufgesparter Menge


def test_limit_wird_laufend_neu_gelesen():
    t, policy, _ = make_throttle(MB)
    t.reserve(MB // 4)
    assert t.reserve(MB // 4) == pytest.approx(0.25)
    policy.limit = None  # Limit aufgehoben: sofort keine Wartezeit mehr
    assert t.reserve(MB // 4) == 0.0
    policy.limit = 4 * MB  # und wieder an, ohne alte Warteschlange
    assert t.reserve(MB // 4) == 0.0
    assert t.reserve(MB // 4) == pytest.approx(0.0625)


def test_gesendet_pro_sekunde():
    t, _, ticks = make_throttle(None)
    for _ in range(5):
        t.reserve(MB)
        ticks[0] += 1
    assert t.speed() == pytest.approx(MB * 4 / bw.SPEED_WINDOW, rel=0.3)
    ticks[0] += 60
    assert t.speed() == 0


# --- Echte Downloads ----------------------------------------------------------------------------------------------

SIZE = 256 * 1024  # 4 Blöcke zu je 64 KiB


@pytest.fixture
def host(tmp_path, monkeypatch):
    data = tmp_path / "data"
    f = data / "Animes" / "e01.mkv"
    f.parent.mkdir(parents=True)
    f.write_bytes(bytes(i % 251 for i in range(SIZE)))
    os.utime(f, (time.time() - 3600,) * 2)
    settings = Settings(role="host", config_dir=tmp_path / "cfg", data_dir=data, admin_password=PASSWORD,
                        watch_changes=False, scan_interval_hours=0)
    app = create_app(settings)
    conn = connect(settings.config_dir)
    share = sh.add_share(conn, data, "Animes", "Animes")
    _, token = cl.create_client(conn, "Papa", [share.id])
    app.state.indexer.run_once()
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(bw.anyio, "sleep", fake_sleep)
    api = TestClient(app, follow_redirects=False)
    api.headers.update({"Authorization": f"Bearer {token}"})
    admin = TestClient(app, follow_redirects=False)
    admin.post("/login", data={"password": PASSWORD})
    return type("H", (), dict(app=app, api=api, admin=admin, conn=conn, share=share.id, sleeps=sleeps, data=f))


def download(host, **kw):
    return host.api.get("/api/file", params={"share": host.share, "path": "e01.mkv"}, **kw)


def test_ohne_limit_wird_nicht_gewartet(host):
    r = download(host)
    assert r.status_code == 200 and r.content == host.data.read_bytes() and host.sleeps == []


def test_mit_limit_wird_gebremst_und_die_datei_bleibt_heil(host):
    bw.set_default(host.conn, "1")  # 1 MB/s
    host.app.state.policy.invalidate()
    r = download(host)
    assert r.status_code == 200 and r.content == host.data.read_bytes()
    # Die Attrappe schläft nicht wirklich, daher wächst die Warteschlange: Block 2, 3, 4 warten 1, 2, 3 Blöcke lang.
    block = 64 * 1024 / MB
    assert host.sleeps == pytest.approx([block, 2 * block, 3 * block], rel=0.2)


def test_range_funktioniert_gebremst(host):
    bw.set_default(host.conn, "1")
    host.app.state.policy.invalidate()
    r = download(host, headers={"Range": "bytes=1000-70000"})
    assert r.status_code == 206 and r.content == host.data.read_bytes()[1000:70001]
    assert r.headers["content-range"] == f"bytes 1000-70000/{SIZE}"
    assert sum(host.sleeps) > 0


def test_head_wird_nicht_gebremst(host):
    bw.set_default(host.conn, "1")
    host.app.state.policy.invalidate()
    r = host.api.head("/api/file", params={"share": host.share, "path": "e01.mkv"})
    assert r.status_code == 200 and r.headers["content-length"] == str(SIZE) and host.sleeps == []


def test_zeitfenster_gilt_beim_download(host):
    bw.add_window(host.conn, range(7), "00:00", "23:59", "1")
    bw.add_window(host.conn, range(7), "23:59", "00:00", "")
    host.app.state.policy.invalidate()
    host.app.state.policy._now = lambda: at(2, 12)
    download(host)
    assert sum(host.sleeps) > 0
    host.sleeps.clear()
    host.app.state.policy._now = lambda: at(2, 23, 59)
    host.app.state.policy.invalidate()
    download(host)
    assert host.sleeps == []


def test_aenderung_wirkt_sofort(host):
    bw.set_default(host.conn, "1")
    host.app.state.policy.invalidate()
    download(host)
    assert host.sleeps
    host.admin.post("/settings/bandwidth", data={"limit": ""})
    host.sleeps.clear()
    download(host)
    assert host.sleeps == []


def test_geschwindigkeitstest_ist_ausgenommen(host):
    bw.set_default(host.conn, "0,05")
    host.app.state.policy.invalidate()
    r = host.api.get("/api/speedtest", params={"size": 200_000})
    assert r.status_code == 200 and len(r.content) == 200_000 and host.sleeps == []


# --- Seite --------------------------------------------------------------------------------------------------------

def test_seite_ohne_limit(host):
    page = host.admin.get("/settings")
    assert page.status_code == 200 and "unbegrenzt" in page.text and "Noch kein Zeitfenster" in page.text
    assert 'href="/settings"' in host.admin.get("/").text  # im Menü


def test_standardlimit_ueber_die_seite(host):
    r = host.admin.post("/settings/bandwidth", data={"limit": "2,5"})
    assert r.status_code == 303
    page = host.admin.get("/settings")
    assert "höchstens 2,5 MB/s" in page.text and "Standardlimit gespeichert: 2,5 MB/s." in page.text
    assert bw.get_default(host.conn) == int(2.5 * MB)
    assert host.app.state.policy.current().limit_bps == int(2.5 * MB)  # gleich gültig, nicht erst nach Ablauf


def test_ungueltiges_standardlimit_zeigt_fehler(host):
    r = host.admin.post("/settings/bandwidth", data={"limit": "schnell"})
    assert r.status_code == 400 and "Zahl in MB/s" in r.text and 'value="schnell"' in r.text
    assert bw.get_default(host.conn) == 0


def test_zeitfenster_ueber_die_seite(host):
    r = host.admin.post("/settings/bandwidth/windows",
                        data={"days": ["0", "1", "2", "3", "4"], "start": "08:00", "end": "18:00", "limit": "2"})
    assert r.status_code == 303
    page = host.admin.get("/settings")
    assert "Mo–Fr 08:00–18:00" in page.text and "höchstens 2 MB/s" in page.text
    (w,) = bw.list_windows(host.conn)
    assert host.admin.post(f"/settings/bandwidth/windows/{w.id}/delete").status_code == 303
    assert bw.list_windows(host.conn) == []


def test_fehler_bei_zeitfenster_behaelt_die_eingaben(host):
    r = host.admin.post("/settings/bandwidth/windows",
                        data={"days": ["1"], "start": "22:00", "end": "22:00", "limit": "3"})
    assert r.status_code == 400 and "nicht gleich" in r.text
    assert 'value="22:00"' in r.text and 'value="3"' in r.text
    assert bw.list_windows(host.conn) == []


def test_ohne_wochentag_wird_abgelehnt(host):
    r = host.admin.post("/settings/bandwidth/windows", data={"start": "08:00", "end": "18:00", "limit": "2"})
    assert r.status_code == 400 and "Wochentag" in r.text


def test_einstellungen_brauchen_anmeldung(host):
    anonymous = TestClient(host.app, follow_redirects=False)
    assert anonymous.get("/settings").status_code == 303
    assert anonymous.post("/settings/bandwidth", data={"limit": "1"}).status_code == 303
    assert bw.get_default(host.conn) == 0


def test_einstellungen_nicht_aus_dem_internet(host):
    r = host.admin.post("/settings/bandwidth", data={"limit": "1"}, headers={"X-Forwarded-For": "203.0.113.9"})
    assert r.status_code == 404 and bw.get_default(host.conn) == 0
    assert host.admin.get("/settings", headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 404


def test_client_rolle_hat_keine_host_einstellungen(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    page = c.get("/settings")
    assert page.status_code == 200 and "Bandbreite" not in page.text
