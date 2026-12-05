"""Benachrichtigungen aufs Handy (ntfy, Telegram)."""

import json
import os
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import notify
from app.client import connection as cm
from app.client import selection as sel_mod
from app.client import sync as sy
from app.client.sync import SyncEngine
from app.config import Settings
from app.db import connect
from app.host import clients as cl
from app.host import shares as sh
from app.host.indexer import Indexer
from app.main import create_app
from app.notify import Notifier, NotifyError
from tests.conftest import PASSWORD
from tests.fakehost import TOKEN, FakeHost

TG_TOKEN = "123456789:AAEhBP0av18-fakefakefakefakefakefake"
NTFY_TOKEN = "tk_geheimeszugangstokenxyz"
PUBLIC = "203.0.113.9"
OTHER = "198.51.100.7"
CLIENT_EVENTS = {"sync_error", "deletions_paused"}
HOST_EVENTS = {"rejected", "scan_error"}


def recorder(status=200, body=None, error=None, statuses=None):
    """Attrappe für ntfy/Telegram: merkt sich alle Anfragen."""
    sent = []
    queue = list(statuses or [])

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if error is not None:
            raise error
        code = queue.pop(0) if queue else status
        return httpx.Response(code, json=body if body is not None else {"ok": code == 200})

    return sent, httpx.MockTransport(respond)


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "cfg")
    yield c
    c.close()


def setup_ntfy(conn, role="client", events=None, **kw):
    values = dict(provider="ntfy", ntfy_url="", ntfy_topic="mein-thema", ntfy_token="", tg_token="", tg_chat="", name="",
                  sync_done="aenderungen")
    values.update(kw)
    return notify.save_config(conn, role, values["provider"], values["ntfy_url"], values["ntfy_topic"], values["ntfy_token"],
                              values["tg_token"], values["tg_chat"], values["name"], values["sync_done"],
                              events if events is not None else {k for k, _ in notify.EVENTS[role]})


def setup_telegram(conn, role="client", **kw):
    values = dict(provider="telegram", ntfy_url="", ntfy_topic="", ntfy_token="", tg_token=TG_TOKEN, tg_chat="123456",
                  name="", sync_done="aenderungen")
    values.update(kw)
    return notify.save_config(conn, role, values["provider"], values["ntfy_url"], values["ntfy_topic"], values["ntfy_token"],
                              values["tg_token"], values["tg_chat"], values["name"], values["sync_done"],
                              {k for k, _ in notify.EVENTS[role]})


# --- Einstellungen -------------------------------------------------------------------------------------------------

def test_standard_ist_aus(conn):
    c = notify.load_config(conn)
    assert c.provider == "aus" and not c.ready and not c.wants("sync_error") and c.sync_done == "aenderungen"


def test_ntfy_speichern_und_lesen(conn):
    c = setup_ntfy(conn, ntfy_url="https://ntfy.example.org/", ntfy_token=NTFY_TOKEN, name="Papa")
    assert (c.provider, c.ntfy_url, c.ntfy_topic, c.ntfy_token, c.name) == ("ntfy", "https://ntfy.example.org", "mein-thema", NTFY_TOKEN, "Papa")
    assert c.ready and c.wants("sync_error") and c.wants("sync_done")
    assert notify.load_config(conn) == c


def test_telegram_speichern(conn):
    c = setup_telegram(conn)
    assert c.provider == "telegram" and c.tg_token == TG_TOKEN and c.tg_chat == "123456" and c.ready


def test_leeres_token_feld_behaelt_das_gespeicherte(conn):
    setup_ntfy(conn, ntfy_token=NTFY_TOKEN)
    setup_ntfy(conn, ntfy_token="", ntfy_topic="anderes-thema")
    c = notify.load_config(conn)
    assert c.ntfy_token == NTFY_TOKEN and c.ntfy_topic == "anderes-thema"
    setup_telegram(conn)
    setup_telegram(conn, tg_token="", tg_chat="@meinkanal")
    assert notify.load_config(conn).tg_token == TG_TOKEN


@pytest.mark.parametrize("kwargs,message", [
    ({"provider": "morse"}, "Dienst"),
    ({"ntfy_topic": ""}, "Thema"),
    ({"ntfy_topic": "mit leerzeichen"}, "Thema"),
    ({"ntfy_topic": "x" * 65}, "Thema"),
    ({"ntfy_topic": "äöü"}, "Thema"),
    ({"ntfy_url": "ftp://x.org"}, "https://"),
    ({"ntfy_url": "ntfy.sh"}, "https://"),
    ({"ntfy_url": "https://user:pw@ntfy.sh"}, "https://"),
    ({"ntfy_url": "https://ntfy.sh/?a=b"}, "https://"),
    ({"ntfy_url": "https://ntfy.sh:99999"}, "Port"),
    ({"ntfy_url": "https://nt fy.sh"}, "ungültig"),
    ({"ntfy_token": "zu kurz"}, "Zugangs-Token"),
    ({"name": "N" * 41}, "Name"),
    ({"sync_done": "manchmal"}, "fertiger Sync"),
])
def test_ungueltige_ntfy_eingaben(conn, kwargs, message):
    setup_ntfy(conn, ntfy_topic="bleibt-so")
    with pytest.raises(NotifyError, match=message):
        setup_ntfy(conn, **kwargs)
    assert notify.load_config(conn).ntfy_topic == "bleibt-so"  # nichts halb gespeichert


@pytest.mark.parametrize("kwargs,message", [
    ({"tg_token": "kein-token"}, "Bot-Token"),
    ({"tg_token": ""}, "Bot-Token"),
    ({"tg_chat": ""}, "Chat-ID"),
    ({"tg_chat": "abc"}, "Chat-ID"),
    ({"tg_chat": "@x"}, "Chat-ID"),
])
def test_ungueltige_telegram_eingaben(conn, kwargs, message):
    with pytest.raises(NotifyError, match=message):
        setup_telegram(conn, **kwargs)
    assert notify.load_config(conn).provider == "aus"


@pytest.mark.parametrize("chat", ["123456", "-100123456789", "@meinkanal"])
def test_gueltige_chat_ids(conn, chat):
    assert setup_telegram(conn, tg_chat=chat).tg_chat == chat


def test_eingaben_des_nicht_gewaehlten_dienstes_werden_nicht_geprueft(conn):
    c = setup_ntfy(conn, tg_chat="kaputt", tg_token="auch-kaputt")  # Telegram ist nicht aktiv
    assert c.provider == "ntfy"


def test_ereignisse_je_rolle_getrennt(conn):
    setup_ntfy(conn, role="client", events={"sync_error"})  # deletions_paused aus
    setup_ntfy(conn, role="host", events={"rejected"})  # scan_error aus
    c = notify.load_config(conn)
    assert c.events == {"sync_error": True, "deletions_paused": False, "rejected": True, "scan_error": False}
    # Speichern auf der Client-Seite lässt die Host-Auswahl in Ruhe (gemeinsamer Betrieb ROLE=both)
    setup_ntfy(conn, role="client", events={"sync_error", "deletions_paused"})
    c = notify.load_config(conn)
    assert c.events["deletions_paused"] is True and c.events["rejected"] is True and c.events["scan_error"] is False


def test_sync_fertig_hat_eine_eigene_auswahl(conn):
    setup_ntfy(conn, sync_done="aus")
    assert not notify.load_config(conn).wants("sync_done")
    setup_ntfy(conn, sync_done="immer")
    assert notify.load_config(conn).wants("sync_done")


def test_dienst_aus_meldet_nichts(conn):
    setup_ntfy(conn)
    notify.reset_config(conn)
    assert not notify.load_config(conn).wants("sync_error")


def test_alles_loeschen_entfernt_auch_die_tokens(conn):
    setup_ntfy(conn, ntfy_token=NTFY_TOKEN)
    notify.reset_config(conn)
    assert conn.execute("SELECT COUNT(*) FROM notify_settings").fetchone()[0] == 0
    assert notify.load_config(conn) == notify.load_config(connect(Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent))


def test_beschaedigte_werte_fallen_auf_sicheres_zurueck(conn):
    for key, value in [("provider", "unsinn"), ("sync_done", "unsinn")]:
        conn.execute("INSERT INTO notify_settings VALUES (?, ?)", (key, value))
    c = notify.load_config(conn)
    assert c.provider == "aus" and c.sync_done == "aenderungen"


def test_zufaelliges_thema():
    topics = {notify.random_topic() for _ in range(20)}
    assert len(topics) == 20 and all(notify.TOPIC_RE.match(t) and len(t) > 12 for t in topics)


# --- Senden --------------------------------------------------------------------------------------------------------------

def test_ntfy_nachricht(conn):
    config = setup_ntfy(conn, ntfy_token=NTFY_TOKEN, ntfy_url="https://ntfy.example.org/sub")
    sent, transport = recorder()
    ok, text = notify.deliver(config, "Titel mit Umlauten ä", "Text", 4, ("warning",), transport)
    assert ok and text == "Gesendet."
    (req,) = sent
    assert req.method == "POST" and str(req.url) == "https://ntfy.example.org/sub"
    assert req.headers["authorization"] == f"Bearer {NTFY_TOKEN}"
    assert json.loads(req.content) == {"topic": "mein-thema", "title": "Titel mit Umlauten ä", "message": "Text",
                                       "priority": 4, "tags": ["warning"]}


def test_ntfy_ohne_token_ohne_kopfzeile(conn):
    sent, transport = recorder()
    notify.deliver(setup_ntfy(conn), "T", "M", transport=transport)
    assert "authorization" not in sent[0].headers and str(sent[0].url) == "https://ntfy.sh"


def test_telegram_nachricht(conn):
    config = setup_telegram(conn, tg_chat="-100123")
    sent, transport = recorder()
    ok, _ = notify.deliver(config, "Titel", "Text", transport=transport)
    assert ok
    (req,) = sent
    assert str(req.url) == f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    assert json.loads(req.content) == {"chat_id": "-100123", "text": "Titel\nText", "disable_web_page_preview": True}


@pytest.mark.parametrize("status,message", [
    (401, "Zugang"), (403, "Zugang"), (429, "zu viele"), (500, "HTTP 500"), (404, "HTTP 404"),
])
def test_ntfy_fehlerantworten(conn, status, message):
    ok, text = notify.deliver(setup_ntfy(conn), "T", "M", transport=recorder(status)[1])
    assert not ok and message in text


@pytest.mark.parametrize("status,body,message", [
    (401, {}, "lehnt das Bot-Token ab"), (403, {}, "darf in diesen Chat nicht"), (429, {}, "zu viele"),
    (400, {"description": "Bad Request: chat not found"}, "findet diesen Chat nicht"), (400, {"description": "x"}, "HTTP 400"),
    (502, {}, "HTTP 502"),
])
def test_telegram_fehlerantworten(conn, status, body, message):
    ok, text = notify.deliver(setup_telegram(conn), "T", "M", transport=recorder(status, body)[1])
    assert not ok and message in text


@pytest.mark.parametrize("error,message", [
    (httpx.ConnectTimeout("x"), "Zeitüberschreitung"), (httpx.ConnectError("x"), "nicht erreichbar"),
    (httpx.ReadError("x"), "nicht erreichbar"),
])
def test_netzwerkfehler(conn, error, message):
    for config in (setup_ntfy(conn), setup_telegram(conn)):
        ok, text = notify.deliver(config, "T", "M", transport=recorder(error=error)[1])
        assert not ok and message in text


def test_tokens_stehen_in_keiner_fehlermeldung(conn):
    texts = []
    for status in (400, 401, 403, 404, 429, 500):
        for config in (setup_ntfy(conn, ntfy_token=NTFY_TOKEN), setup_telegram(conn)):
            texts.append(notify.deliver(config, "T", "M", transport=recorder(status, {"description": TG_TOKEN})[1])[1])
    for error in (httpx.ConnectError(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"), httpx.ReadTimeout(TG_TOKEN)):
        texts.append(notify.deliver(setup_telegram(conn), "T", "M", transport=recorder(error=error)[1])[1])
    assert texts and not any(TG_TOKEN in t or NTFY_TOKEN in t or "AAEh" in t for t in texts)


def test_weiterleitungen_werden_nicht_verfolgt(conn):
    """Ein umgeleiteter Dienst darf das Token nicht an eine andere Adresse mitnehmen."""
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(307, headers={"Location": "https://boese.example/abfangen"})

    ok, text = notify.deliver(setup_ntfy(conn, ntfy_token=NTFY_TOKEN), "T", "M", transport=httpx.MockTransport(respond))
    assert not ok and len(sent) == 1 and str(sent[0].url) == "https://ntfy.sh"  # nie bei der anderen Adresse


# --- Nachrichten zum Sync -----------------------------------------------------------------------------------------------

TOTALS = dict(downloaded_files=0, downloaded_bytes=0, moved_files=0, removed_files=0, conflicts=0, failed_files=0,
              paused_files=0)


def messages(status="ok", mode="aenderungen", error=None, **changes):
    return notify.sync_messages(status, {**TOTALS, **changes}, error, mode)


def test_fertig_mit_aenderungen():
    (m,) = messages(downloaded_files=3, downloaded_bytes=5 * 1024**3, moved_files=2, removed_files=1, conflicts=1)
    assert m[0] == "sync_done" and m[1] == "Sync fertig"
    assert m[2] == "3 Dateien geladen (5,0 GB), 2 umbenannt, 1 entfernt, 1 Konflikt."


def test_fertig_ohne_aenderungen_je_nach_einstellung():
    assert messages() == []
    assert messages(mode="aus", downloaded_files=5) == []
    (m,) = messages(mode="immer")
    assert m[0] == "sync_done" and "nichts zu tun" in m[2]


def test_einzahl():
    (m,) = messages(downloaded_files=1, downloaded_bytes=1024)
    assert m[2].startswith("1 Datei geladen (1,0 KB)")


def test_fehler_mit_text():
    (m,) = messages("fehler", error="Der Host lehnt den Token ab.", downloaded_files=2, downloaded_bytes=2048)
    assert m[0] == "sync_error" and "lehnt den Token ab" in m[2] and "Bis dahin: 2 Dateien geladen" in m[2] and m[3] == 4


def test_fehler_ohne_text_nennt_die_zahl():
    (m,) = messages("fehler", failed_files=3)
    assert m[0] == "sync_error" and "3 Dateien konnten nicht geladen werden" in m[2]


def test_fehler_wird_immer_gemeldet_auch_wenn_fertig_aus_ist():
    assert [m[0] for m in messages("fehler", mode="aus", error="x")] == ["sync_error"]


@pytest.mark.parametrize("status", ["abgebrochen", "pausiert", "unterbrochen", "running", ""])
def test_andere_zustaende_schweigen(status):
    assert messages(status, error="x", downloaded_files=9, paused_files=0) == []


def test_pausierte_loeschungen():
    ms = messages(paused_files=12, downloaded_files=1)
    assert [m[0] for m in ms] == ["sync_done", "deletions_paused"]
    assert "12 Dateien fehlen auf dem Host" in ms[1][2] and "NICHT entfernt" in ms[1][2]


def test_lange_fehlertexte_werden_gekuerzt():
    (m,) = messages("fehler", error="x" * 5000)
    assert len(m[2]) <= 500


def test_nachrichten_enthalten_keine_dateinamen():
    for m in messages(downloaded_files=1) + messages("fehler", error="Fehler", failed_files=1):
        assert "/" not in m[2] and ".mkv" not in m[2]


# --- Notifier ------------------------------------------------------------------------------------------------------------

def make_notifier(tmp_path, role="client", **kw):
    n = Notifier(tmp_path / "cfg", role, **kw)
    n.inline = True
    return n


def test_nichts_ohne_dienst(tmp_path):
    n = make_notifier(tmp_path)
    sent, n.transport = recorder()
    assert n.send("sync_error", "Titel", "Text") is False and sent == []


def test_ereignis_abgeschaltet(tmp_path):
    conn = connect(tmp_path / "cfg")
    setup_ntfy(conn, events={"sync_error"})
    n = make_notifier(tmp_path)
    sent, n.transport = recorder()
    assert n.send("deletions_paused", "T", "M") is False and sent == []
    assert n.send("sync_error", "T", "M") is True and len(sent) == 1


def test_unvollstaendige_angaben_senden_nichts(tmp_path):
    conn = connect(tmp_path / "cfg")
    conn.execute("INSERT INTO notify_settings VALUES ('provider', 'ntfy')")  # Thema fehlt
    conn.commit()
    n = make_notifier(tmp_path)
    sent, n.transport = recorder()
    assert n.send("sync_error", "T", "M") is False and sent == []


def test_titel_enthaelt_den_namen(tmp_path):
    conn = connect(tmp_path / "cfg")
    setup_ntfy(conn, name="Papas Server")
    n = make_notifier(tmp_path)
    sent, n.transport = recorder()
    n.send("sync_error", "Sync mit Fehlern", "Text")
    assert json.loads(sent[0].content)["title"] == "Papas Server · Sync mit Fehlern"


def test_standardname_je_rolle(tmp_path):
    conn = connect(tmp_path / "cfg")
    setup_ntfy(conn)
    for role, expected in (("client", "Media Sync Client"), ("host", "Media Sync Host")):
        n = make_notifier(tmp_path, role=role)
        sent, n.transport = recorder()
        n.send("sync_error", "T", "M")
        assert json.loads(sent[0].content)["title"].startswith(expected)


def test_ergebnis_wird_gemerkt(tmp_path):
    conn = connect(tmp_path / "cfg")
    setup_ntfy(conn)
    n = make_notifier(tmp_path)
    n.transport = recorder(401)[1]
    n.send("sync_error", "T", "M")
    last = notify.get_last_result(conn)
    assert last["ok"] is False and "Zugang" in last["text"] and last["event"] == "sync_error"
    n.transport = recorder()[1]
    n.send("sync_error", "T", "M")
    assert notify.get_last_result(conn)["ok"] is True


def test_sperrzeit_je_ereignis_und_schluessel():
    clock = {"t": 0.0}
    n = Notifier(Path("/nirgends"), "host", clock=lambda: clock["t"])
    assert n._allowed("rejected", "a", 3600, 0) is True
    assert n._allowed("rejected", "a", 3600, 0) is False  # gleicher Vorfall
    assert n._allowed("rejected", "b", 3600, 0) is True  # anderer Vorfall
    clock["t"] = 3601
    assert n._allowed("rejected", "a", 3600, 0) is True  # nach einer Stunde wieder


def test_hoechstzahl_je_stunde():
    clock = {"t": 0.0}
    n = Notifier(Path("/nirgends"), "host", clock=lambda: clock["t"])
    assert [n._allowed("rejected", str(i), 0, 3) for i in range(5)] == [True, True, True, False, False]
    clock["t"] = 3601
    assert n._allowed("rejected", "neu", 0, 3) is True


def test_wiederholung_bei_vorubergehenden_fehlern(tmp_path):
    conn = connect(tmp_path / "cfg")
    setup_ntfy(conn)
    pauses = []
    n = make_notifier(tmp_path, sleep=pauses.append)
    sent, n.transport = recorder(statuses=[500, 503, 200])
    n.send("sync_error", "T", "M")
    assert len(sent) == 3 and pauses == list(notify.RETRY_DELAYS)
    assert notify.get_last_result(conn)["ok"] is True


def test_keine_wiederholung_bei_falschen_zugangsdaten(tmp_path):
    conn = connect(tmp_path / "cfg")
    setup_ntfy(conn)
    pauses = []
    n = make_notifier(tmp_path, sleep=pauses.append)
    sent, n.transport = recorder(401)
    n.send("sync_error", "T", "M")
    assert len(sent) == 1 and pauses == []


def test_gibt_nach_drei_versuchen_auf(tmp_path):
    conn = connect(tmp_path / "cfg")
    setup_ntfy(conn)
    n = make_notifier(tmp_path, sleep=lambda s: None)
    sent, n.transport = recorder(error=httpx.ConnectError("x"))
    n.send("sync_error", "T", "M")
    assert len(sent) == 3 and notify.get_last_result(conn)["ok"] is False


def test_versand_im_hintergrund_blockiert_nicht(tmp_path):
    conn = connect(tmp_path / "cfg")
    setup_ntfy(conn)
    n = Notifier(tmp_path / "cfg", "client")
    started = []

    def slow(request):
        started.append(time.monotonic())
        time.sleep(0.3)
        return httpx.Response(200, json={})

    n.transport = httpx.MockTransport(slow)
    t0 = time.monotonic()
    assert n.send("sync_error", "T", "M") is True
    assert time.monotonic() - t0 < 0.2  # kehrt sofort zurück
    deadline = time.monotonic() + 5
    while notify.get_last_result(conn) is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert notify.get_last_result(conn)["ok"] is True and len(started) == 1


def test_testnachricht(tmp_path):
    conn = connect(tmp_path / "cfg")
    n = make_notifier(tmp_path)
    assert n.send_test()[0] is False and "kein Dienst" in n.send_test()[1]
    conn.execute("INSERT INTO notify_settings VALUES ('provider', 'ntfy')")
    conn.commit()
    assert "noch nicht vollständig" in n.send_test()[1]
    setup_ntfy(conn)
    sent, n.transport = recorder()
    assert n.send_test() == (True, "Gesendet.") and "Test" in json.loads(sent[0].content)["title"]
    n.transport = recorder(401)[1]
    ok, text = n.send_test()
    assert not ok and "Zugang" in text


def test_ein_defekter_notifier_stoert_nicht(tmp_path):
    n = Notifier(tmp_path / "gibt-es-nicht" / "x" / "cfg", "client")
    n.inline = True
    # Konfigurationsordner nicht schreibbar/vorhanden: send darf nur False liefern, nie eine Ausnahme
    assert n.send("sync_error", "T", "M") in (True, False)


# --- Einbindung: Client-Sync ----------------------------------------------------------------------------------------------

@pytest.fixture
def sync_env(tmp_path):
    cfg, target = tmp_path / "cfg", tmp_path / "ziel"
    target.mkdir()
    host = FakeHost()
    conn = connect(cfg)
    cm.save_connection(conn, "host:8088", TOKEN)
    sel_mod.toggle(conn, 1, "Animes", "")
    notifier = Notifier(cfg, "client")
    notifier.inline = True
    sent, notifier.transport = recorder()
    engine = SyncEngine(cfg, target, get_transport=host.transport, min_free_bytes=0, retry_delays=(0, 0, 0), notifier=notifier)
    return type("S", (), dict(cfg=cfg, conn=conn, host=host, engine=engine, sent=sent, notifier=notifier, target=target))


def bodies(env):
    return [json.loads(r.content) for r in env.sent]


def test_fertiger_sync_wird_gemeldet(sync_env):
    setup_ntfy(sync_env.conn)
    sync_env.host.add("a.mkv", b"x" * 100, 1_700_000_000_000_000_000)
    sync_env.engine.run_once()
    (m,) = bodies(sync_env)
    assert m["title"].endswith("Sync fertig") and "1 Datei geladen" in m["message"]


def test_sync_ohne_aenderungen_schweigt_ausser_bei_immer(sync_env):
    setup_ntfy(sync_env.conn)
    sync_env.host.add("a.mkv", b"x" * 100, 1_700_000_000_000_000_000)
    sync_env.engine.run_once()
    sync_env.sent.clear()
    sync_env.engine.run_once()  # nichts Neues
    assert sync_env.sent == []
    setup_ntfy(sync_env.conn, sync_done="immer")
    sync_env.engine.run_once()
    assert "nichts zu tun" in bodies(sync_env)[0]["message"]


def test_sync_fehler_wird_gemeldet(sync_env):
    setup_ntfy(sync_env.conn, sync_done="aus")
    sync_env.host.add("a.mkv", b"x", 1)
    sync_env.host.statuses["a.mkv"] = [401]  # der Host lehnt den Token ab
    sync_env.engine.run_once()
    (m,) = bodies(sync_env)
    assert m["title"].endswith("Sync mit Fehlern") and "lehnt den Token ab" in m["message"] and m["priority"] == 4


def test_unerreichbarer_host_wird_gemeldet(sync_env):
    setup_ntfy(sync_env.conn)
    sync_env.engine._get_transport = lambda: recorder(error=httpx.ConnectError("x"))[1]
    sync_env.engine.run_once()
    (m,) = bodies(sync_env)
    assert m["title"].endswith("Sync mit Fehlern")


def test_abbruch_durch_den_benutzer_schweigt(sync_env):
    setup_ntfy(sync_env.conn)
    sync_env.host.add("a.mkv", b"x" * 1000, 1)
    sync_env.host.on_chunk = lambda sent: sync_env.engine.cancel()
    sync_env.engine.run_once()
    assert sync_env.sent == []


def test_pausierte_loeschungen_werden_gemeldet(sync_env):
    setup_ntfy(sync_env.conn)
    sy.save_delete_settings(sync_env.conn, "loeschen", "", "")
    for i in range(30):
        sync_env.host.add(f"S/e{i:02d}.mkv", bytes([i]) * 20, 1_700_000_000_000_000_000 + i)
    sync_env.engine.run_once()
    sync_env.sent.clear()
    for i in range(15):
        sync_env.host.remove(f"S/e{i:02d}.mkv")
    sync_env.engine.run_once()
    titles = [m["title"] for m in bodies(sync_env)]
    assert any(t.endswith("Löschungen pausiert") for t in titles)


def test_ereignis_abgeschaltet_wird_nicht_gemeldet(sync_env):
    setup_ntfy(sync_env.conn, events=set())
    sync_env.host.add("a.mkv", b"x", 1)
    sync_env.host.statuses["a.mkv"] = [401]
    sync_env.engine.run_once()
    assert sync_env.sent == []


def test_defekter_dienst_stoert_den_sync_nicht(sync_env):
    setup_ntfy(sync_env.conn)
    sync_env.notifier.transport = recorder(error=httpx.ConnectError("x"))[1]
    sync_env.notifier._sleep = lambda s: None
    sync_env.host.add("a.mkv", b"x" * 100, 1_700_000_000_000_000_000)
    sync_env.engine.run_once()
    assert store_status(sync_env) == "ok" and (sync_env.target / "Animes" / "a.mkv").exists()


def store_status(env):
    from app.client import syncstore as store
    return store.last_run(env.conn)["status"]


def test_sync_ohne_notifier_laeuft_wie_immer(tmp_path):
    host = FakeHost()
    conn = connect(tmp_path / "cfg")
    cm.save_connection(conn, "host:8088", TOKEN)
    sel_mod.toggle(conn, 1, "Animes", "")
    (tmp_path / "ziel").mkdir()
    host.add("a.mkv", b"x", 1)
    SyncEngine(tmp_path / "cfg", tmp_path / "ziel", get_transport=host.transport, min_free_bytes=0).run_once()
    assert (tmp_path / "ziel" / "Animes" / "a.mkv").exists()


# --- Einbindung: Host -------------------------------------------------------------------------------------------------------

@pytest.fixture
def host(tmp_path):
    data = tmp_path / "data"
    f = data / "Animes" / "Serie" / "e01.mkv"
    f.parent.mkdir(parents=True)
    f.write_bytes(os.urandom(2000))
    os.utime(f, (time.time() - 3600,) * 2)
    settings = Settings(role="host", config_dir=tmp_path / "cfg", data_dir=data, admin_password=PASSWORD,
                        watch_changes=False, scan_interval_hours=0)
    app = create_app(settings)
    conn = connect(settings.config_dir)
    share = sh.add_share(conn, data, "Animes", "Animes")
    client, token = cl.create_client(conn, "Papa", [share.id])
    app.state.indexer.run_once()
    app.state.notifier.inline = True
    sent, app.state.notifier.transport = recorder()
    setup_ntfy(conn, role="host")
    api = TestClient(app, follow_redirects=False)
    admin = TestClient(app, follow_redirects=False)
    admin.post("/login", data={"password": PASSWORD})
    return type("H", (), dict(app=app, api=api, admin=admin, conn=conn, token=token, client=client, sent=sent, data=data))


def get(host, ip=PUBLIC, token=None, path="/api/me"):
    return host.api.get(path, headers={"X-Forwarded-For": ip, "Authorization": f"Bearer {token or host.token}"})


def host_bodies(host):
    return [json.loads(r.content) for r in host.sent]


def test_falscher_token_wird_einmal_gemeldet(host):
    for _ in range(4):
        assert get(host, token="tms_falsch").status_code == 401
    (m,) = host_bodies(host)
    assert m["title"].endswith("Zugriff abgewiesen") and PUBLIC in m["message"] and "Token ungültig" in m["message"]
    assert "tms_falsch" not in json.dumps(m)  # nie das, was der Absender als Token geschickt hat


def test_anderer_absender_wird_extra_gemeldet(host):
    get(host, token="tms_falsch")
    get(host, ip=OTHER, token="tms_falsch")
    assert len(host_bodies(host)) == 2


def test_falscher_standort_nennt_den_client(host):
    cl.add_location(host.conn, host.client.id, PUBLIC)
    assert get(host, ip=OTHER).status_code == 403
    (m,) = host_bodies(host)
    assert "Client „Papa“" in m["message"] and OTHER in m["message"] and "Standort nicht erlaubt" in m["message"]


def test_sperre_wird_gemeldet(host):
    for _ in range(11):
        get(host, token="tms_falsch")
    titles = [m["title"] for m in host_bodies(host)]
    assert any(t.endswith("Zugriff gesperrt") for t in titles) and any(t.endswith("Zugriff abgewiesen") for t in titles)


def test_viele_absender_ergeben_hoechstens_sechs_nachrichten_pro_stunde(host):
    for i in range(20):
        get(host, ip=f"198.51.100.{i + 1}", token="tms_falsch")
    assert len(host_bodies(host)) == 6


def test_erfolgreiche_zugriffe_schweigen(host):
    assert get(host).status_code == 200 and get(host, path="/api/manifest").status_code == 200
    assert host.sent == []


def test_fehlender_token_schweigt(host):
    host.api.get("/api/me", headers={"X-Forwarded-For": PUBLIC})
    assert host.sent == []


def test_abgeschaltetes_ereignis_schweigt(host):
    setup_ntfy(host.conn, role="host", events={"scan_error"})
    get(host, token="tms_falsch")
    assert host.sent == []


def test_defekter_dienst_stoert_die_antwort_nicht(host):
    host.app.state.notifier.transport = recorder(error=httpx.ConnectError("x"))[1]
    host.app.state.notifier._sleep = lambda s: None
    assert get(host, token="tms_falsch").status_code == 401


def test_fehlgeschlagener_scan_wird_gemeldet(host):
    import shutil
    shutil.rmtree(host.data / "Animes")  # Freigabe plötzlich weg (z. B. Datenträger nicht eingehängt)
    host.app.state.indexer.run_once()
    ms = host_bodies(host)
    assert ms and ms[0]["title"].endswith("Scan fehlgeschlagen") and ms[0]["priority"] == 4
    host.app.state.indexer.run_once()
    assert len(host_bodies(host)) == len(ms)  # nicht bei jedem Scan neu (Sperrzeit 6 Stunden)


def test_erfolgreicher_scan_schweigt(host):
    host.app.state.indexer.run_once()
    assert host.sent == []


# --- Seiten --------------------------------------------------------------------------------------------------------------------

@pytest.fixture
def client_web(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    sent, c.app.state.notifier.transport = recorder()
    c.app.state.notifier.inline = True
    c.sent = sent
    return c


FORM = {"provider": "ntfy", "ntfy_url": "https://ntfy.example.org", "ntfy_topic": "mein-thema", "ntfy_token": NTFY_TOKEN,
        "name": "Papa", "sync_done": "immer", "events": ["sync_error"]}


def saved(c):
    return notify.load_config(connect(c.app.state.settings.config_dir))


def test_bereich_in_den_einstellungen_beider_rollen(client_web, host):
    for page in (client_web.get("/settings").text, host.admin.get("/settings").text):
        assert "Benachrichtigungen" in page and "Testnachricht senden" in page and "@BotFather" in page
    assert "Wenn ein Sync fertig ist" in client_web.get("/settings").text
    assert "Wenn ein Sync fertig ist" not in host.admin.get("/settings").text
    assert "falscher Token, falscher Standort" in host.admin.get("/settings").text
    assert "falscher Token" not in client_web.get("/settings").text


def test_zufaelliges_thema_als_vorschlag(client_web):
    page = client_web.get("/settings").text
    assert "Vorschlag, zufällig" in page and 'value="mediasync-' in page
    client_web.post("/settings/notifications", data=FORM)
    page = client_web.get("/settings").text
    assert "Vorschlag, zufällig" not in page and 'value="mein-thema"' in page


def test_speichern_ueber_die_seite(client_web):
    r = client_web.post("/settings/notifications", data=FORM)
    assert r.status_code == 303 and r.headers["location"] == "/settings#benachrichtigungen"
    c = saved(client_web)
    assert (c.provider, c.ntfy_topic, c.ntfy_token, c.name, c.sync_done) == ("ntfy", "mein-thema", NTFY_TOKEN, "Papa", "immer")
    assert c.events["sync_error"] is True and c.events["deletions_paused"] is False
    assert "Benachrichtigungen gespeichert" in client_web.get("/settings").text


def test_tokens_werden_nie_angezeigt(client_web):
    client_web.post("/settings/notifications", data=FORM)
    page = client_web.get("/settings").text
    assert NTFY_TOKEN not in page and "gespeichert (…" + NTFY_TOKEN[-4:] + ")" in page
    client_web.post("/settings/notifications", data={"provider": "telegram", "tg_token": TG_TOKEN, "tg_chat": "42"})
    page = client_web.get("/settings").text
    assert TG_TOKEN not in page and "AAEh" not in page and f"(…{TG_TOKEN[-4:]}" in page


def test_leeres_tokenfeld_behaelt_das_token_ueber_die_seite(client_web):
    client_web.post("/settings/notifications", data=FORM)
    client_web.post("/settings/notifications", data={**FORM, "ntfy_token": ""})
    assert saved(client_web).ntfy_token == NTFY_TOKEN


def test_fehler_bei_der_eingabe_zeigt_meldung_und_behaelt_die_eingaben(client_web):
    r = client_web.post("/settings/notifications", data={**FORM, "ntfy_topic": "falsch mit leerzeichen", "name": "Papa"})
    assert r.status_code == 303
    page = client_web.get("/settings").text
    assert "Das Thema darf nur aus Buchstaben" in page
    assert 'value="falsch mit leerzeichen"' in page and 'value="Papa"' in page  # nichts muss neu getippt werden
    assert NTFY_TOKEN not in page
    assert saved(client_web).provider == "aus"
    assert 'value="falsch mit leerzeichen"' not in client_web.get("/settings").text  # nur einmal


def test_events_der_anderen_rolle_werden_nicht_angenommen(client_web):
    client_web.post("/settings/notifications", data={**FORM, "events": ["sync_error", "rejected", "scan_error"]})
    c = saved(client_web)
    assert c.events["rejected"] is True and c.events["scan_error"] is True  # unverändert (Standard: an), nicht aus dem Formular


def test_testnachricht_ueber_die_seite(client_web):
    client_web.post("/settings/notifications", data=FORM)
    r = client_web.post("/settings/notifications/test")
    assert r.status_code == 303
    assert "Testnachricht gesendet" in client_web.get("/settings").text
    assert len(client_web.sent) == 1 and "Test" in json.loads(client_web.sent[0].content)["title"]
    assert "angekommen" in client_web.get("/settings").text


def test_testnachricht_fehler_wird_erklaert(client_web):
    client_web.post("/settings/notifications", data=FORM)
    client_web.app.state.notifier.transport = recorder(401)[1]
    client_web.post("/settings/notifications/test")
    page = client_web.get("/settings").text
    assert "Testnachricht fehlgeschlagen" in page and "Zugangs-Token" in page and NTFY_TOKEN not in page


def test_testnachricht_ohne_einstellung(client_web):
    client_web.post("/settings/notifications/test")
    assert "kein Dienst eingerichtet" in client_web.get("/settings").text


def test_alles_loeschen_ueber_die_seite(client_web):
    client_web.post("/settings/notifications", data=FORM)
    assert "Alles zu Benachrichtigungen löschen" in client_web.get("/settings").text
    client_web.post("/settings/notifications/reset")
    assert saved(client_web) == notify.Config(events=saved(client_web).events) and saved(client_web).ntfy_token == ""
    assert "Alles zu Benachrichtigungen löschen" not in client_web.get("/settings").text


def test_ohne_anmeldung_geht_nichts(make_client):
    c = make_client("client")
    for path in ("/settings/notifications", "/settings/notifications/test", "/settings/notifications/reset"):
        assert c.post(path, data=FORM).status_code == 303
    assert saved(c).provider == "aus"


def test_nicht_aus_dem_internet(client_web):
    r = client_web.post("/settings/notifications", data=FORM, headers={"X-Forwarded-For": PUBLIC})
    assert r.status_code == 404 and saved(client_web).provider == "aus"


def test_im_gemeinsamen_betrieb_teilen_sich_beide_die_einstellung(tmp_path):
    data, target = tmp_path / "d", tmp_path / "t"
    data.mkdir()
    target.mkdir()
    app = create_app(Settings(role="both", config_dir=tmp_path / "cfg", data_dir=data, target_dir=target,
                              admin_password=PASSWORD, watch_changes=False, scan_interval_hours=0))
    c = TestClient(app, follow_redirects=False)
    c.post("/login", data={"password": PASSWORD})
    c.post("/settings/notifications", data={**FORM, "events": ["rejected"]})  # als Host (Standard)
    c.post("/switch/client")
    page = c.get("/settings").text
    assert 'value="mein-thema"' in page and "Wenn ein Sync fertig ist" in page
    c.post("/settings/notifications", data={**FORM, "events": ["sync_error", "deletions_paused"]})
    config = notify.load_config(connect(tmp_path / "cfg"))
    assert config.events == {"sync_error": True, "deletions_paused": True, "rejected": True, "scan_error": False}


def test_notifier_gibt_es_in_beiden_rollen(make_client):
    for role in ("host", "client"):
        assert make_client(role).app.state.notifier.role == role
