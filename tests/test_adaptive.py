"""Anpassung der Sendegeschwindigkeit an die Auslastung der Leitung (Fritz!Box)."""

import os
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import connect
from app.host import adaptive as ad
from app.host import bandwidth as bw
from app.host import clients as cl
from app.host import shares as sh
from app.host.bandwidth import MB, BandwidthError
from app.main import create_app
from tests.conftest import PASSWORD

# Echte Antwort einer Fritz!Box (DSL, Upload 45,3 Mbit/s), im Leerlauf und unter Last, gekürzt auf das Wesentliche.
REAL = """<?xml version="1.0"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
<s:Body>
<u:GetAddonInfosResponse xmlns:u="urn:schemas-upnp-org:service:WANCommonInterfaceConfig:1">
<NewByteSendRate>138926</NewByteSendRate>
<NewByteReceiveRate>979506</NewByteReceiveRate>
<NewTotalBytesSent>1564272425</NewTotalBytesSent>
<NewTotalBytesReceived>2797309064</NewTotalBytesReceived>
<NewX_AVM_DE_TotalBytesSent64>280737146665</NewX_AVM_DE_TotalBytesSent64>
<NewX_AVM_DE_TotalBytesReceived64>913330375816</NewX_AVM_DE_TotalBytesReceived64>
<NewX_AVM_DE_WANAccessType>DSL</NewX_AVM_DE_WANAccessType>
<NewX_AVM_DE_Layer1UpstreamMaxBitRate64>45295000</NewX_AVM_DE_Layer1UpstreamMaxBitRate64>
<NewX_AVM_DE_Layer1DownstreamMaxBitRate64>283131000</NewX_AVM_DE_Layer1DownstreamMaxBitRate64>
</u:GetAddonInfosResponse>
</s:Body>
</s:Envelope>"""
OLD_BOX = """<u:GetAddonInfosResponse><NewTotalBytesSent>4294967000</NewTotalBytesSent>
<NewLayer1UpstreamMaxBitRate>8000000</NewLayer1UpstreamMaxBitRate></u:GetAddonInfosResponse>"""

LINE = 45_295_000 // 8  # Byte/s


# --- Antwort lesen ------------------------------------------------------------------------------------------------

def test_echte_antwort():
    info = ad.parse_line_info(REAL)
    assert info.sent_bytes == 280737146665 and info.wrap is None and info.line_up_bps == LINE


def test_aeltere_box_mit_32_bit_zaehler():
    info = ad.parse_line_info(OLD_BOX)
    assert info.sent_bytes == 4294967000 and info.wrap == 2**32 and info.line_up_bps == 1_000_000


@pytest.mark.parametrize("text", ["", "<html>Fritz</html>", "<NewTotalBytesSent>abc</NewTotalBytesSent>"])
def test_antwort_ohne_zaehler(text):
    with pytest.raises(ad.FritzError, match="Zähler"):
        ad.parse_line_info(text)


def test_antwort_ohne_leitungsgeschwindigkeit():
    info = ad.parse_line_info("<NewX_AVM_DE_TotalBytesSent64>5</NewX_AVM_DE_TotalBytesSent64>")
    assert info.line_up_bps is None


# --- Abfrage -------------------------------------------------------------------------------------------------------

def transport(status=200, body=REAL, seen=None, error=None):
    def respond(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if error:
            raise error
        return httpx.Response(status, text=body)
    return httpx.MockTransport(respond)


def test_abfrage_sendet_die_richtige_anfrage():
    seen = []
    info = ad.fetch_line_info("192.168.178.1", transport(seen=seen))
    assert info.line_up_bps == LINE
    (req,) = seen
    assert req.method == "POST" and str(req.url) == "http://192.168.178.1:49000/igdupnp/control/WANCommonIFC1"
    assert req.headers["soapaction"] == ad.SOAP_ACTION and b"GetAddonInfos" in req.content


@pytest.mark.parametrize("kwargs,message", [
    ({"status": 404, "body": ""}, "UPnP"),
    ({"status": 500, "body": ""}, "HTTP 500"),
    ({"error": httpx.ConnectError("x")}, "nicht erreichbar"),
    ({"error": httpx.ConnectTimeout("x")}, "Zeitüberschreitung"),
])
def test_abfrage_fehler_sind_verstaendlich(kwargs, message):
    with pytest.raises(ad.FritzError, match=message):
        ad.fetch_line_info("192.168.178.1", transport(**kwargs))


# --- Eingaben ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [("192.168.178.1", "192.168.178.1"), (" FRITZ.BOX ", "fritz.box"), ("10.0.0.1", "10.0.0.1")])
def test_fritzbox_adresse(text, expected):
    assert ad.parse_host(text) == expected


@pytest.mark.parametrize("text", [
    "", "8.8.8.8", "203.0.113.5", "example.org", "http://192.168.178.1", "192.168.178.1:49000", "192.168.178.1/x",
    "::1", "fe80::1", "192.168.178.1 ", "fritz.box.evil.org", "169.254.169.254x", "100.64.0.1/8",
])
def test_ungueltige_fritzbox_adresse(text):
    if text == "192.168.178.1 ":
        assert ad.parse_host(text) == "192.168.178.1"  # Leerzeichen am Rand sind harmlos
        return
    with pytest.raises(BandwidthError):
        ad.parse_host(text)


@pytest.mark.parametrize("text,expected", [("", 15), ("15", 15), (" 20 % ", 20), ("0", 0), ("90", 90)])
def test_reserve(text, expected):
    assert ad.parse_reserve(text) == expected


@pytest.mark.parametrize("text", ["91", "-1", "abc", "1,5"])
def test_ungueltige_reserve(text):
    with pytest.raises(BandwidthError):
        ad.parse_reserve(text)


def test_mindestgeschwindigkeit():
    assert ad.parse_floor("") == ad.DEFAULT_FLOOR_BPS and ad.parse_floor("0") == ad.DEFAULT_FLOOR_BPS
    assert ad.parse_floor("1,5") == int(1.5 * MB)
    with pytest.raises(BandwidthError):
        ad.parse_floor("0,01")


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "cfg")
    yield c
    c.close()


def test_einstellungen_speichern_und_lesen(conn):
    assert ad.load_settings(conn) == ad.Settings()
    saved = ad.save_settings(conn, True, "192.168.178.1", "5,5", "20", "1")
    assert saved == ad.Settings(True, "192.168.178.1", int(5.5 * MB), 20, MB)
    assert ad.load_settings(conn) == saved
    off = ad.save_settings(conn, False, "fritz.box", "", "", "")
    assert off == ad.Settings(False, "fritz.box", 0, 15, ad.DEFAULT_FLOOR_BPS)


def test_ungueltiges_wird_nicht_gespeichert(conn):
    ad.save_settings(conn, True, "192.168.178.1", "", "15", "")
    with pytest.raises(BandwidthError):
        ad.save_settings(conn, True, "8.8.8.8", "", "15", "")
    assert ad.load_settings(conn).host == "192.168.178.1"


def test_beschaedigte_werte_in_der_datenbank_sind_unschaedlich(conn):
    for key, value in [("adaptive_host", "8.8.8.8"), ("adaptive_reserve_pct", "999"), ("adaptive_floor_bps", "1"),
                       ("adaptive_capacity_bps", "-5"), ("adaptive_enabled", "1")]:
        conn.execute("INSERT INTO host_settings VALUES (?, ?)", (key, value))
    s = ad.load_settings(conn)
    assert s.enabled and s.host == ad.DEFAULT_HOST and s.reserve_pct == 90
    assert s.floor_bps == bw.MIN_LIMIT_BPS and s.capacity_bps == 0


# --- Rechnen --------------------------------------------------------------------------------------------------------

def test_erlaubtes_tempo():
    # Leitung 5,66 MB/s, 15 % Reserve: Budget 4,81 MB/s. Niemand sonst sendet: Sync darf (Budget / Aufschlag).
    assert ad.target_bps(LINE, 15, 0, MB // 2) == int(LINE * 0.85 / ad.OVERHEAD)
    # Plex-Stream mit 1,5 MB/s: der Sync bekommt den Rest
    assert ad.target_bps(LINE, 15, 1.5 * MB, MB // 2) == int((LINE * 0.85 - 1.5 * MB) / ad.OVERHEAD)
    # andere füllen die Leitung: Mindestgeschwindigkeit
    assert ad.target_bps(LINE, 15, LINE, MB // 2) == MB // 2
    assert ad.target_bps(LINE, 15, 10 * LINE, MB // 2) == MB // 2


def test_ohne_reserve_darf_die_ganze_leitung_genutzt_werden():
    assert ad.target_bps(1000 * 1000, 0, 0, 100) == int(1000 * 1000 / ad.OVERHEAD)


def test_anstieg_gilt_sofort_abfall_nur_langsam():
    assert ad.smooth_other(0, 3 * MB) == 3 * MB
    assert ad.smooth_other(3 * MB, 5 * MB) == 5 * MB
    fallen = ad.smooth_other(4 * MB, 0)
    assert 0 < fallen < 4 * MB and fallen == pytest.approx(4 * MB * ad.DECAY_KEEP)
    value = 4 * MB
    for _ in range(12):
        value = ad.smooth_other(value, 0)
    assert value < 0.05 * 4 * MB  # nach einigen Messungen ist es wieder frei


# --- Messen (mit Attrappe und eigener Uhr) -----------------------------------------------------------------------------

class FakeThrottle:
    total_bytes = 0


class Rig:
    """Fritz!Box-Zähler und Uhr zum Steuern."""

    def __init__(self, tmp_path, **settings):
        self.conn = connect(tmp_path / "cfg")
        values = dict(enabled=True, host="192.168.178.1", capacity="", reserve="15", floor="0,5")
        values.update(settings)
        ad.save_settings(self.conn, values["enabled"], values["host"], values["capacity"], values["reserve"], values["floor"])
        self.now = 1000.0
        self.counter = 10_000_000_000
        self.line = LINE
        self.wrap = None
        self.fail = None
        self.throttle = FakeThrottle()
        self.monitor = ad.Monitor(tmp_path / "cfg", self.throttle, fetch=self.fetch, clock=lambda: self.now)

    def fetch(self, host):
        if self.fail:
            raise ad.FritzError(self.fail)
        counter = self.counter % self.wrap if self.wrap else self.counter  # ältere Boxen: Zähler läuft über
        return ad.LineInfo(counter, self.wrap, self.line)

    def step(self, seconds=2.0, total=0.0, own=0.0):
        """`seconds` vergehen; auf der Leitung gehen `total` Byte/s raus, davon sendet Media Sync (ohne Aufschlag) `own`."""
        self.now += seconds
        self.counter += int(total * seconds)
        self.throttle.total_bytes += int(own * seconds)
        self.monitor.poll_once()
        return self.monitor.cap_bps()


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_erste_messung_ergibt_noch_nichts_dann_mindestgeschwindigkeit(rig):
    assert rig.step() == rig.monitor.settings.floor_bps  # nur ein Zählerstand, noch kein Unterschied
    assert rig.monitor.snapshot()["ok"] is False


def test_niemand_sonst_sendet(rig):
    rig.step()
    cap = rig.step(total=0)
    assert cap == ad.target_bps(LINE, 15, 0, MB // 2)
    assert rig.monitor.snapshot()["ok"] is True


def test_anderer_upload_senkt_das_tempo_sofort(rig):
    rig.step()
    free = rig.step(total=0)
    busy = rig.step(total=2 * MB)  # jemand streamt mit 2 MB/s
    assert busy < free
    assert busy == ad.target_bps(LINE, 15, 2 * MB, MB // 2)
    assert rig.monitor.snapshot()["other"] == pytest.approx(2 * MB, rel=0.01)


def test_eigener_upload_zaehlt_nicht_als_fremd(rig):
    rig.step()
    # Media Sync sendet 3 MB/s Nutzdaten, auf der Leitung sind es wegen der Köpfe 5 % mehr, sonst nichts
    cap = rig.step(total=3 * MB * ad.OVERHEAD, own=3 * MB)
    assert cap == ad.target_bps(LINE, 15, 0, MB // 2)
    assert rig.monitor.snapshot()["other"] == pytest.approx(0, abs=1000)


def test_regelkreis_pendelt_sich_ein(rig):
    """Andere senden gleichbleibend 2 MB/s, Media Sync hält sich an das erlaubte Tempo: das Ergebnis bleibt stabil."""
    rig.step()
    cap = rig.step(total=2 * MB)
    for _ in range(10):
        new = rig.step(total=2 * MB + cap * ad.OVERHEAD, own=cap)
        assert new == pytest.approx(cap, rel=0.02)
        cap = new
    assert cap == pytest.approx((LINE * 0.85 - 2 * MB) / ad.OVERHEAD, rel=0.02)


def test_volle_leitung_drueckt_das_tempo_bis_zur_mindestgeschwindigkeit(rig):
    rig.step()
    own = 4 * MB
    caps = []
    for _ in range(40):
        # Die anderen senden 5 MB/s (mehr als das Budget von 4,6 MB/s): die Leitung ist voll, Media Sync wird
        # verdrängt, bis es auf der Mindestgeschwindigkeit angekommen ist
        total = min(LINE, 5 * MB + own * ad.OVERHEAD)
        cap = rig.step(total=total, own=own)
        caps.append(cap)
        own = min(own, cap)
    assert caps[-1] == MB // 2 and min(caps) >= MB // 2


def test_nach_dem_streamen_steigt_das_tempo_langsam_wieder(rig):
    rig.step()
    rig.step(total=3 * MB)
    low = rig.step(total=3 * MB)
    steps = [rig.step(total=0) for _ in range(8)]
    assert steps[0] > low and steps == sorted(steps)  # steigt stetig
    assert steps[0] < steps[-1] and steps[-1] == pytest.approx(ad.target_bps(LINE, 15, 0, MB // 2), rel=0.1)


def test_leitung_von_hand_eingetragen(tmp_path):
    rig = Rig(tmp_path, capacity="3")
    rig.step()
    assert rig.step(total=0) == ad.target_bps(3 * MB, 15, 0, MB // 2)


def test_ohne_angabe_der_leitung_hilft_nur_die_eingabe(tmp_path):
    rig = Rig(tmp_path)
    rig.line = None
    rig.step()
    assert rig.step(total=0) == MB // 2
    assert "Leitung" in rig.monitor.snapshot()["error"]


def test_zaehler_ruecksetzung_wird_uebersprungen(rig):
    rig.step()
    good = rig.step(total=MB)
    rig.counter = 1000  # Fritz!Box neu gestartet
    assert rig.step(total=0) == good  # keine Fantasiezahl, die letzte gute Messung bleibt
    assert rig.step(total=MB) == good


def test_32_bit_zaehler_laeuft_ueber(tmp_path):
    rig = Rig(tmp_path)
    rig.wrap = 2**32
    rig.counter = 2**32 - 1_000_000
    rig.step(total=0)
    cap = rig.step(total=2 * MB)  # die Fritz!Box meldet jetzt einen kleinen Wert, weil der Zähler übergelaufen ist
    assert rig.monitor._prev[1] < 10_000_000  # der gemeldete Zähler ist wirklich übergelaufen
    assert cap == ad.target_bps(LINE, 15, 2 * MB, MB // 2)


def test_zu_kurze_abstaende_werden_zusammengelegt(rig):
    rig.step()
    rig.counter += 5_000_000
    rig.now += 0.2
    rig.monitor.poll_once()
    assert rig.monitor.snapshot()["ok"] is False  # noch keine Rechnung, Zähler wird nicht verbraucht
    cap = rig.step(seconds=1.8, total=0)
    assert rig.monitor.snapshot()["other"] == pytest.approx(5_000_000 / 2.0, rel=0.01)
    assert cap is not None


def test_fritzbox_faellt_aus_dann_mindestgeschwindigkeit_nach_karenzzeit(rig):
    rig.step()
    good = rig.step(total=0)
    rig.fail = "Die Fritz!Box ist nicht erreichbar."
    assert rig.step() == good  # kurze Störung: die letzte Messung gilt weiter
    assert rig.step(seconds=ad.STALE_AFTER) == MB // 2  # lange Störung: vorsichtig sein
    snap = rig.monitor.snapshot()
    assert snap["ok"] is False and "nicht erreichbar" in snap["error"]
    rig.fail = None
    rig.step()
    assert rig.step(total=0) == good  # erholt sich von selbst
    assert rig.monitor.snapshot()["error"] is None


def test_ausgeschaltet_gibt_es_keine_grenze(tmp_path):
    rig = Rig(tmp_path, enabled=False)
    assert rig.step(total=5 * MB) is None
    ad.save_settings(rig.conn, True, "192.168.178.1", "", "15", "")
    rig.step()
    assert rig.step(total=0) is not None
    ad.save_settings(rig.conn, False, "192.168.178.1", "", "15", "")
    assert rig.step(total=0) is None  # sofort wieder frei


def test_adresswechsel_beginnt_die_messung_neu(rig):
    rig.step()
    rig.step(total=3 * MB)
    ad.save_settings(rig.conn, True, "fritz.box", "", "15", "")
    assert rig.step(total=0) == MB // 2  # neue Fritz!Box: erst wieder messen
    assert rig.monitor.snapshot()["host"] == "fritz.box"


def wait_for(condition, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not condition():
        time.sleep(0.01)


def test_hintergrunddienst_laeuft_und_stoppt(rig, monkeypatch):
    calls = []
    monkeypatch.setattr(ad, "POLL_SECONDS", 0.01)
    rig.monitor.poll_once = lambda: calls.append(1)
    rig.monitor.start()
    wait_for(lambda: len(calls) >= 3)
    rig.monitor.stop()
    count = len(calls)
    assert count >= 3
    time.sleep(0.1)
    assert len(calls) == count and rig.monitor._thread is None


def test_hintergrunddienst_ueberlebt_fehler(rig, monkeypatch):
    calls = []
    monkeypatch.setattr(ad, "POLL_SECONDS", 0.01)

    def boom():
        calls.append(1)
        raise RuntimeError("kaputt")

    rig.monitor.poll_once = boom
    rig.monitor.start()
    wait_for(lambda: len(calls) >= 3)  # nach dem Fehler läuft es weiter
    rig.monitor.stop()
    assert len(calls) >= 3


# --- Zusammenspiel mit dem festen Limit ----------------------------------------------------------------------------------

class FixedPolicy:
    def __init__(self, limit):
        self.limit = limit

    def current(self):
        return bw.Active(self.limit, "Standard")


class FixedCap:
    def __init__(self, cap):
        self.cap = cap

    def cap_bps(self):
        return self.cap


@pytest.mark.parametrize("fixed,cap,expected,adaptive", [
    (None, None, None, False),
    (4 * MB, None, 4 * MB, False),
    (None, 2 * MB, 2 * MB, True),
    (4 * MB, 2 * MB, 2 * MB, True),
    (1 * MB, 2 * MB, 1 * MB, False),  # das feste Limit ist niedriger: es bleibt die Obergrenze
])
def test_niedrigeres_limit_gilt(fixed, cap, expected, adaptive):
    t = bw.Throttle(FixedPolicy(fixed), adaptive=FixedCap(cap))
    active = t.effective()
    assert active.limit_bps == expected and active.adaptive is adaptive


def test_throttle_zaehlt_gesendete_bytes_und_bremst_nach_dem_angepassten_limit():
    ticks = [100.0]
    t = bw.Throttle(FixedPolicy(None), clock=lambda: ticks[0], adaptive=FixedCap(MB))
    delays = [t.reserve(MB // 4) for _ in range(3)]
    assert delays == pytest.approx([0.0, 0.25, 0.5]) and t.total_bytes == 3 * (MB // 4)


# --- Seite --------------------------------------------------------------------------------------------------------------

@pytest.fixture
def host(tmp_path):
    data = tmp_path / "data"
    f = data / "Animes" / "e01.mkv"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"x" * 1000)
    os.utime(f, (time.time() - 3600,) * 2)
    settings = Settings(role="host", config_dir=tmp_path / "cfg", data_dir=data, admin_password=PASSWORD,
                        watch_changes=False, scan_interval_hours=0)
    app = create_app(settings)
    conn = connect(settings.config_dir)
    sh.add_share(conn, data, "Animes", "Animes")
    app.state.monitor.fetch = lambda address: ad.parse_line_info(REAL)
    admin = TestClient(app, follow_redirects=False)
    admin.post("/login", data={"password": PASSWORD})
    return type("H", (), dict(app=app, admin=admin, conn=conn))


def test_seite_ohne_anpassung(host):
    page = host.admin.get("/settings")
    assert page.status_code == 200 and "Anpassung an die Auslastung der Leitung" in page.text
    assert "Anpassung einschalten" in page.text and "nicht verfügbar" not in page.text


def test_einschalten_ueber_die_seite(host):
    r = host.admin.post("/settings/adaptive", data={"enabled": "1", "host": "192.168.178.1", "reserve": "20",
                                                   "floor": "1", "capacity": ""})
    assert r.status_code == 303
    s = ad.load_settings(host.conn)
    assert s == ad.Settings(True, "192.168.178.1", 0, 20, MB)
    page = host.admin.get("/settings")
    assert "Anpassung an die Auslastung ist eingeschaltet" in page.text
    assert "checked" in page.text and ("misst" in page.text or "verbunden" in page.text)
    assert 'value="20"' in page.text and 'value="1"' in page.text


def test_hinweis_nach_dem_speichern(host):
    host.admin.post("/settings/adaptive", data={"enabled": "1", "host": "192.168.178.1"})
    assert "ist eingeschaltet" in host.admin.get("/settings").text
    host.admin.post("/settings/adaptive", data={"host": "192.168.178.1"})
    assert "ist ausgeschaltet" in host.admin.get("/settings").text
    assert not ad.load_settings(host.conn).enabled


def test_fehler_bei_ungueltiger_adresse(host):
    r = host.admin.post("/settings/adaptive", data={"enabled": "1", "host": "8.8.8.8", "reserve": "20"})
    assert r.status_code == 400 and "Heimnetz" in r.text and 'value="8.8.8.8"' in r.text
    assert not ad.load_settings(host.conn).enabled


def test_verbindung_testen(host):
    host.admin.post("/settings/adaptive/test", data={"host": "192.168.178.1"})
    page = host.admin.get("/settings").text
    assert "192.168.178.1 antwortet" in page and "45 Mbit/s" in page and "261,5 GB" in page  # Adresse bleibt heil


def test_verbindung_testen_fehler(host):
    def fail(address):
        raise ad.FritzError("Die Fritz!Box unter 192.168.178.1 ist nicht erreichbar.")

    host.app.state.monitor.fetch = fail
    host.admin.post("/settings/adaptive/test", data={"host": "192.168.178.1"})
    assert "nicht erreichbar" in host.admin.get("/settings").text
    host.admin.post("/settings/adaptive/test", data={"host": "http://böse.example"})
    assert "Heimnetz" in host.admin.get("/settings").text


def test_testen_fragt_nur_erlaubte_adressen_ab(host):
    asked = []
    host.app.state.monitor.fetch = lambda address: asked.append(address) or ad.parse_line_info(REAL)
    host.admin.post("/settings/adaptive/test", data={"host": "169.254.169.254"})  # Link-local ist erlaubt
    host.admin.post("/settings/adaptive/test", data={"host": "8.8.8.8"})
    host.admin.post("/settings/adaptive/test", data={"host": "example.org"})
    assert asked == ["169.254.169.254"]


def test_seite_zeigt_messwerte_und_aktuelles_limit(host):
    host.admin.post("/settings/adaptive", data={"enabled": "1", "host": "192.168.178.1"})
    monitor = host.app.state.monitor
    start = ad.parse_line_info(REAL).sent_bytes
    step = [0]
    monitor.fetch = lambda address: ad.LineInfo(start + step[0], None, LINE)
    monitor.poll_once()
    step[0] = 2 * MB * 2
    time.sleep(0.6)
    monitor.poll_once()
    page = host.admin.get("/settings").text
    assert "Upload insgesamt" in page and "von anderen" in page and "darf derzeit höchstens" in page
    assert "Angepasst an die Auslastung" in page and "höchstens" in page


def test_seite_zeigt_fehler_der_fritzbox(host):
    host.admin.post("/settings/adaptive", data={"enabled": "1", "host": "192.168.178.1"})

    def fail(address):
        raise ad.FritzError("Die Fritz!Box antwortet mit HTTP 404.")

    host.app.state.monitor.fetch = fail
    host.app.state.monitor.poll_once()
    page = host.admin.get("/settings").text
    assert "nicht verfügbar" in page and "HTTP 404" in page and "Mindestgeschwindigkeit" in page


def test_einstellungen_brauchen_anmeldung_und_nicht_aus_dem_internet(host):
    anon = TestClient(host.app, follow_redirects=False)
    assert anon.post("/settings/adaptive", data={"enabled": "1", "host": "192.168.178.1"}).status_code == 303
    assert anon.post("/settings/adaptive/test", data={"host": "192.168.178.1"}).status_code == 303
    r = host.admin.post("/settings/adaptive", data={"enabled": "1", "host": "192.168.178.1"},
                        headers={"X-Forwarded-For": "203.0.113.9"})
    assert r.status_code == 404 and not ad.load_settings(host.conn).enabled


def test_client_rolle_hat_keine_anpassung(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    assert c.post("/settings/adaptive", data={"enabled": "1"}).status_code in (404, 405)
    assert not hasattr(c.app.state, "monitor")
