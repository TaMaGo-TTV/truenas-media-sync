import errno
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.client import connection as cm
from app.client import rules as rules_mod
from app.client import selection as sel_mod
from app.client import sync as sy
from app.client import syncstore as store
from app.client.sync import SyncEngine, SyncError, UnsafePath
from app.db import connect
from tests.fakehost import TOKEN, FakeHost, xxh

MTIME = 1_700_000_000_000_000_000
BODY = bytes(range(256)) * 8  # 2048 Bytes


@pytest.fixture
def env(tmp_path: Path):
    cfg, target = tmp_path / "cfg", tmp_path / "ziel"
    target.mkdir()
    host = FakeHost()
    conn = connect(cfg)
    cm.save_connection(conn, "host:8088", TOKEN)
    engine = SyncEngine(cfg, target, get_transport=host.transport, min_free_bytes=0, retry_delays=(0, 0, 0))

    def select(path="", share=1, name="Animes"):
        sel_mod.toggle(conn, share, name, path)

    def events(kind=None):
        rows = conn.execute("SELECT * FROM sync_events ORDER BY id").fetchall()
        return [(r["kind"], r["path"], r["message"]) for r in rows if kind is None or r["kind"] == kind]

    def last():
        return store.last_run(conn)

    return type("Env", (), dict(cfg=cfg, target=target, host=host, conn=conn, engine=engine,
                                select=select, events=events, last=last, run=engine.run_once))


def dest(env, rel, share="Animes"):
    return env.target / share / rel


def no_parts(env):
    return not list(env.target.rglob("*.part"))


# --- Grundablauf --------------------------------------------------------------------

def test_neue_dateien_werden_geladen(env):
    env.host.add("Serien/A/e01.mkv", BODY, MTIME)
    env.host.add("Serien/A/e02.mkv", b"zwei", MTIME + 5)
    env.select("Serien")
    env.run()

    assert dest(env, "Serien/A/e01.mkv").read_bytes() == BODY
    assert dest(env, "Serien/A/e02.mkv").read_bytes() == b"zwei"
    assert os.stat(dest(env, "Serien/A/e01.mkv")).st_mtime_ns == MTIME  # Änderungszeit vom Host
    assert no_parts(env)
    run = env.last()
    assert run["status"] == "ok" and run["reason"] == "manuell"
    assert (run["planned_files"], run["downloaded_files"], run["downloaded_bytes"]) == (2, 2, len(BODY) + 4)
    assert [e[0] for e in env.events()] == ["geladen", "geladen"]
    assert store.get_local(env.conn, 1, "Serien/A/e01.mkv") == store.FileState(len(BODY), MTIME, xxh(BODY))
    assert store.get_download(env.conn, 1, "Serien/A/e01.mkv") is None


def test_zweiter_lauf_ist_aktuell_und_laedt_nichts(env):
    env.host.add("Serien/a.mkv", BODY, MTIME)
    env.select("Serien")
    env.run()
    before = len(env.host.file_requests())
    env.run()
    assert len(env.host.file_requests()) == before
    run = env.last()
    assert (run["status"], run["planned_files"], run["downloaded_files"]) == ("ok", 0, 0)


def test_nur_ausgewaehlt_und_gefiltert(env):
    env.host.add("Serien/Serie/e01.mkv", b"a")
    env.host.add("Serien/Serie/e01.nfo", b"b")
    env.host.add("Serien/Serie/Extras/t.mkv", b"c")
    env.host.add("Serien/Serie 2/e01.mkv", b"d")  # nicht gewählt (ähnlicher Name)
    env.host.add("Filme/f.mkv", b"e")  # nicht gewählt
    env.select("Serien/Serie")
    rules_mod.add_rule(env.conn, "exclude", "*.nfo")
    rules_mod.add_rule(env.conn, "exclude", "*/Extras/*")
    env.run()
    got = sorted(str(p.relative_to(env.target)) for p in env.target.rglob("*") if p.is_file())
    assert got == ["Animes/Serien/Serie/e01.mkv"]


def test_ganze_freigabe_und_mehrere_freigaben(env):
    env.host.shares[2] = {"name": "Filme IRL", "files": {}}
    env.host.add("a.mkv", b"a")
    env.host.add("film.mkv", b"f", share=2)
    env.select("", 1, "Animes")
    env.select("", 2, "Filme IRL")
    env.run()
    assert (env.target / "Animes" / "a.mkv").read_bytes() == b"a"
    assert (env.target / "Filme IRL" / "film.mkv").read_bytes() == b"f"


def test_geaendert_auf_dem_host_wird_neu_geladen(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.host.add("S/b.mkv", b"bleibt", MTIME)
    env.select("S")
    env.run()
    env.host.change("S/a.mkv", BODY + b"neu", MTIME + 10)
    env.host.log.clear()
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY + b"neu"
    assert [p["path"] for _, p, _ in env.host.file_requests()] == ["S/a.mkv"]
    assert ("geladen", "S/a.mkv", "auf dem Host geändert") in env.events()


def test_lokal_geloescht_oder_veraendert_wird_wiederhergestellt(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.host.add("S/b.mkv", BODY, MTIME)
    env.select("S")
    env.run()
    dest(env, "S/a.mkv").unlink()
    dest(env, "S/b.mkv").write_bytes(b"abgeschnitten")
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY and dest(env, "S/b.mkv").read_bytes() == BODY
    reasons = {e[1]: e[2] for e in env.events("geladen")[2:]}
    assert reasons == {"S/a.mkv": "lokal fehlt", "S/b.mkv": "lokal verändert"}


def test_lokal_geaenderter_inhalt_gleicher_groesse_bleibt_unbemerkt(env):
    """Bewusst: Es wird nicht jede Datei bei jedem Lauf neu gelesen, geprüft wird die Größe."""
    env.host.add("S/a.mkv", b"abcd", MTIME)
    env.select("S")
    env.run()
    dest(env, "S/a.mkv").write_bytes(b"XXXX")
    env.host.log.clear()
    env.run()
    assert env.host.file_requests() == []


# --- Vorhandene lokale Dateien: übernehmen oder in Ruhe lassen ------------------------------

def test_gleiche_vorhandene_datei_wird_uebernommen(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    dest(env, "S/a.mkv").parent.mkdir(parents=True)
    dest(env, "S/a.mkv").write_bytes(BODY)
    env.run()
    assert env.host.file_requests() == []
    run = env.last()
    assert (run["adopted_files"], run["downloaded_files"], run["conflicts"]) == (1, 0, 0)
    assert store.get_local(env.conn, 1, "S/a.mkv") is not None
    env.run()  # beim nächsten Mal nichts mehr zu tun
    assert env.last()["planned_files"] == 0


@pytest.mark.parametrize("local,message", [
    (b"kurz", "andere Datei mit diesem Namen (4 statt 2048 Bytes)"), (b"X" * 2048, "gleich große, aber andere"),
])
def test_andere_vorhandene_datei_wird_nie_ueberschrieben(env, local, message):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    dest(env, "S/a.mkv").parent.mkdir(parents=True)
    dest(env, "S/a.mkv").write_bytes(local)
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == local
    assert env.host.file_requests() == []
    assert env.last()["conflicts"] == 1 and env.last()["status"] == "ok"
    assert message in env.events("konflikt")[0][2]
    # Der Benutzer löst den Konflikt durch Löschen: dann wird die Host-Version geladen.
    dest(env, "S/a.mkv").unlink()
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY


def test_vorhandene_datei_ohne_pruefsumme_beim_host(env):
    env.host.add("S/a.mkv", b"abcd", MTIME, hash=None)
    env.select("S")
    dest(env, "S/a.mkv").parent.mkdir(parents=True)
    dest(env, "S/a.mkv").write_bytes(b"abcd")
    env.run()
    assert env.last()["adopted_files"] == 1 and env.host.file_requests() == []


def test_vorhandene_datei_anderer_groesse_ohne_pruefsumme_ist_konflikt(env):
    """Ohne Prüfsumme entscheidet allein die Größe: eine andere Größe darf nie übernommen werden."""
    env.host.add("S/a.mkv", b"abcd", MTIME, hash=None)
    env.select("S")
    dest(env, "S/a.mkv").parent.mkdir(parents=True)
    dest(env, "S/a.mkv").write_bytes(b"ganz anders")
    env.run()
    assert env.last()["conflicts"] == 1 and env.last()["adopted_files"] == 0
    assert dest(env, "S/a.mkv").read_bytes() == b"ganz anders"


def test_ordner_an_stelle_der_datei_ist_konflikt(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    dest(env, "S/a.mkv").mkdir(parents=True)
    env.run()
    assert env.last()["conflicts"] == 1 and dest(env, "S/a.mkv").is_dir()


# --- Fortsetzen ----------------------------------------------------------------------

def test_verbindungsabbruch_wird_fortgesetzt(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    env.host.fail_after = [700]  # erster Abruf stirbt nach 700 Bytes
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY and no_parts(env)
    ranges = [r for _, _, r in env.host.file_requests()]
    assert ranges == [None, "bytes=700-"]
    assert env.last()["status"] == "ok" and env.last()["failed_files"] == 0


def test_mehrere_abbrueche_hintereinander(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    env.host.fail_after = [300, 300, 300]
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY
    assert [r for _, _, r in env.host.file_requests()] == [None, "bytes=300-", "bytes=600-", "bytes=900-"]


def test_dauerhaft_kaputte_verbindung_gibt_auf_und_laesst_die_teildatei(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    env.host.fail_after = [100, 0, 0, 0, 0]
    env.run()
    assert not dest(env, "S/a.mkv").exists()
    assert dest(env, "S/a.mkv.part").stat().st_size == 100
    run = env.last()
    assert run["status"] == "fehler" and run["failed_files"] == 1
    assert "Teildatei bleibt" in env.events("fehler")[0][2]


def test_abbruch_durch_benutzer_und_fortsetzen_im_naechsten_lauf(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    env.host.on_chunk = lambda sent: env.engine.cancel() if sent >= 500 else None
    env.run()
    assert env.last()["status"] == "abgebrochen"
    part = dest(env, "S/a.mkv.part")
    assert not dest(env, "S/a.mkv").exists() and 500 <= part.stat().st_size < len(BODY)
    resumed_at = part.stat().st_size

    env.host.on_chunk = None
    env.host.log.clear()
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY and no_parts(env)
    assert [r for _, _, r in env.host.file_requests()] == [f"bytes={resumed_at}-"]


def test_teildatei_einer_alten_version_wird_nicht_fortgesetzt(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    env.host.on_chunk = lambda sent: env.engine.cancel() if sent >= 500 else None
    env.run()
    env.host.on_chunk = None
    new = bytes(reversed(BODY))
    env.host.change("S/a.mkv", new, MTIME + 99)  # die Datei auf dem Host ist inzwischen eine andere
    env.host.log.clear()
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == new
    assert [r for _, _, r in env.host.file_requests()] == [None]  # von vorn, ohne Range


def test_teildatei_ohne_eintrag_wird_verworfen(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    dest(env, "S/a.mkv").parent.mkdir(parents=True)
    dest(env, "S/a.mkv.part").write_bytes(b"irgendwas Fremdes")
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY
    assert [r for _, _, r in env.host.file_requests()] == [None]


def test_host_ignoriert_range(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    env.host.on_chunk = lambda sent: env.engine.cancel() if sent >= 500 else None
    env.run()
    env.host.on_chunk = None
    env.host.ignore_range = True
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY and no_parts(env)


def test_teildatei_war_schon_vollstaendig(env):
    """Der Lauf endete direkt vor dem Umbenennen: Host antwortet 416, die Datei wird geprüft und übernommen."""
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    part = dest(env, "S/a.mkv.part")
    part.parent.mkdir(parents=True)
    part.write_bytes(BODY)
    store.put_download(env.conn, 1, "S/a.mkv", store.FileState(len(BODY), MTIME, xxh(BODY)))
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY and no_parts(env)
    assert [r for _, _, r in env.host.file_requests()] == [f"bytes={len(BODY)}-"]


def test_zu_grosse_teildatei_wird_verworfen(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    part = dest(env, "S/a.mkv.part")
    part.parent.mkdir(parents=True)
    part.write_bytes(BODY + b"mehr")
    store.put_download(env.conn, 1, "S/a.mkv", store.FileState(len(BODY), MTIME, xxh(BODY)))
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY
    assert [r for _, _, r in env.host.file_requests()] == [None]


# --- Fehler beim Host ----------------------------------------------------------------

def test_datei_beim_host_weg_oder_geaendert_wird_uebersprungen(env):
    env.host.add("S/weg.mkv", b"x", MTIME)
    env.host.add("S/neu.mkv", b"y", MTIME)
    env.host.add("S/ok.mkv", b"z", MTIME)
    env.select("S")
    env.host.statuses = {"S/weg.mkv": [404], "S/neu.mkv": [409]}
    env.run()
    assert dest(env, "S/ok.mkv").read_bytes() == b"z"
    assert not dest(env, "S/weg.mkv").exists() and not dest(env, "S/neu.mkv").exists()
    run = env.last()
    assert (run["status"], run["skipped_files"], run["failed_files"], run["downloaded_files"]) == ("ok", 2, 0, 1)
    assert {e[1] for e in env.events("übersprungen")} == {"S/weg.mkv", "S/neu.mkv"}
    env.run()  # beim nächsten Mal klappt es
    assert dest(env, "S/weg.mkv").read_bytes() == b"x"


def test_datei_auf_dem_host_geaendert_seit_der_liste(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    env.host.shares[1]["files"]["S/a.mkv"]["mtime_ns"] = MTIME + 1  # Liste kennt die alte Zeit nicht mehr
    # Die Liste wird neu geholt, daher: Antwort-Kopf lügt gegenüber der Liste
    original = env.host._file

    def lying(request, params):
        response = original(request, params)
        response.headers["x-file-mtime-ns"] = "42"
        return response

    env.host._file = lying
    env.run()
    assert not dest(env, "S/a.mkv").exists() and env.last()["skipped_files"] == 1


def test_falscher_token_beendet_den_lauf(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.host.add("S/b.mkv", BODY, MTIME)
    env.select("S")
    env.host.statuses = {"S/a.mkv": [401]}
    env.run()
    run = env.last()
    assert run["status"] == "fehler" and "lehnt den Token ab" in run["error"]
    assert not dest(env, "S/b.mkv").exists()  # es wurde nicht weitergemacht


def test_vorubergehende_serverfehler_werden_wiederholt(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    env.host.statuses = {"S/a.mkv": [503, 429, 200]}
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY and env.last()["status"] == "ok"


def test_dauerhafter_serverfehler_bricht_nach_drei_dateien_ab(env):
    for i in range(6):
        env.host.add(f"S/f{i}.mkv", b"x" * 10, MTIME)
        env.host.statuses[f"S/f{i}.mkv"] = [500] * 10
    env.select("S")
    env.run()
    run = env.last()
    assert run["status"] == "fehler" and run["failed_files"] == 3 and "3 Dateien in Folge" in run["error"]
    assert len(env.host.file_requests()) == 3 * 4  # je Datei 1 Versuch + 3 Wiederholungen


def test_host_nicht_erreichbar_beim_plan(env):
    import httpx

    def boom(request):
        raise httpx.ConnectError("[Errno 111] Connection refused")

    env.engine._get_transport = lambda: httpx.MockTransport(boom)
    env.select("S")
    env.run()
    run = env.last()
    assert run["status"] == "fehler" and "abgelehnt" in run["error"]


# --- Integrität ------------------------------------------------------------------------

def test_falsche_pruefsumme_wird_einmal_neu_geladen(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    env.host.corrupt = [True, False]  # erster Abruf kommt beschädigt an
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY and no_parts(env)
    assert len(env.host.file_requests()) == 2 and env.last()["status"] == "ok"


def test_dauerhaft_falsche_pruefsumme_wird_nicht_uebernommen(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    env.host.corrupt = [True, True]
    env.run()
    assert not dest(env, "S/a.mkv").exists() and no_parts(env)
    assert store.get_local(env.conn, 1, "S/a.mkv") is None
    assert env.last()["failed_files"] == 1 and "Prüfsumme" in env.events("fehler")[0][2]


def test_ohne_pruefsumme_beim_host_wird_die_groesse_geprueft(env):
    env.host.add("S/a.mkv", BODY, MTIME, hash=None)
    env.select("S")
    env.run()
    assert dest(env, "S/a.mkv").read_bytes() == BODY


def test_zu_viele_daten(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    original = env.host._file

    def too_long(request, params):
        import httpx
        r = original(request, params)
        return httpx.Response(200, headers=dict(r.headers), content=BODY + b"zuviel")

    env.host._file = too_long
    env.run()
    assert not dest(env, "S/a.mkv").exists() and env.last()["failed_files"] == 1


# --- Sicherheit: dem Host wird nicht vertraut -----------------------------------------------

@pytest.mark.parametrize("bad", [
    "../ausserhalb.txt", "S/../../ausserhalb.txt", "/etc/cron.d/boese", "S/./a.mkv", "S//a.mkv",
    "S\\..\\x.mkv", "", "S/a\x00.mkv", "S/datei.mkv.part",
])
def test_unsichere_pfade_vom_host_werden_nie_geschrieben(env, bad, tmp_path):
    env.host.add(bad, b"boese")
    env.host.add("S/gut.mkv", b"gut")
    env.select("")
    env.run()
    assert dest(env, "S/gut.mkv").read_bytes() == b"gut"
    written = {str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file() and "cfg" not in p.parts}
    assert written == {"ziel/Animes/S/gut.mkv"}, written
    assert env.last()["failed_files"] == 1
    assert "Übersprungen" in env.events("fehler")[0][2]


def test_verknuepfung_im_ziel_fuehrt_nicht_hinaus(env, tmp_path):
    outside = tmp_path / "draussen"
    outside.mkdir()
    (env.target / "Animes").symlink_to(outside)  # jemand hat den Freigabe-Ordner umgeleitet
    env.host.add("S/a.mkv", b"x")
    env.select("S")
    env.run()
    assert list(outside.rglob("*")) == [] and env.last()["failed_files"] == 1


def test_verknuepfung_als_datei_wird_nicht_beschrieben(env, tmp_path):
    secret = tmp_path / "geheim.txt"
    secret.write_text("wichtig")
    env.host.add("S/a.mkv", b"x")
    env.select("S")
    dest(env, "S/a.mkv").parent.mkdir(parents=True)
    dest(env, "S/a.mkv").symlink_to(secret)
    env.run()
    assert secret.read_text() == "wichtig" and env.last()["failed_files"] == 1


@pytest.mark.parametrize("name,expected", [
    ("Animes", "Animes"), ("Filme IRL", "Filme IRL"), ("a/b", "a_b"), ("..", "Freigabe"),
    ("../x", ".._x".strip(".")), ("", "Freigabe"), ("a\\b", "a_b"), (" .versteckt ", "versteckt"),
])
def test_namen_der_freigabeordner(name, expected):
    assert sy.share_dir_name(name) == expected
    assert "/" not in sy.share_dir_name(name)


def test_safe_dest_direkt(tmp_path):
    with pytest.raises(UnsafePath):
        sy.safe_dest(tmp_path, "A", "../x")
    assert sy.safe_dest(tmp_path, "A", "x/y.mkv") == tmp_path.resolve() / "A" / "x" / "y.mkv"


# --- Speicher und Voraussetzungen --------------------------------------------------------

def test_zu_wenig_platz_beendet_den_lauf_ohne_zu_schreiben(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    env.engine._disk_free = lambda path: 1000
    env.run()
    run = env.last()
    assert run["status"] == "fehler" and "Zu wenig freier Speicherplatz" in run["error"]
    assert env.host.file_requests() == [] and not dest(env, "S/a.mkv").exists()


def test_reserve_wird_beruecksichtigt(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    env.engine.min_free_bytes = 10_000
    env.engine._disk_free = lambda path: len(BODY) + 5_000  # reicht für die Datei, aber nicht für die Reserve
    env.run()
    assert "Reserve" in env.last()["error"]


def test_platte_voll_waehrend_des_schreibens(env, monkeypatch):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")

    def full(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(sy.os, "fsync", full)
    env.run()
    assert "voll" in env.last()["error"]


@pytest.mark.parametrize("prepare,message", [
    (lambda e: cm.delete_connection(e.conn), "kein Host eingetragen"),
    (lambda e: None, "kein Ordner ausgewählt"),
])
def test_voraussetzungen(env, prepare, message):
    prepare(env)
    env.run()
    run = env.last()
    assert run["status"] == "fehler" and message in run["error"]


def test_zielordner_nicht_eingebunden(env, tmp_path):
    env.select("S")
    engine = SyncEngine(env.cfg, tmp_path / "gibt-es-nicht", get_transport=env.host.transport)
    engine.run_once()
    assert "nicht vorhanden" in env.last()["error"]


def test_zielordner_nicht_beschreibbar(env):
    env.host.add("S/a.mkv", b"x")
    env.select("S")
    env.target.chmod(0o500)
    try:
        if os.access(env.target, os.W_OK):
            pytest.skip("läuft als root: Rechte werden nicht erzwungen")
        env.run()
        assert "nicht geschrieben werden" in env.last()["error"]
    finally:
        env.target.chmod(0o700)


def test_unterordner_im_ziel(env):
    env.host.add("S/a.mkv", b"x")
    env.select("S")
    sy.save_schedule(env.conn, "0", "Medien/Sync")
    env.run()
    assert (env.target / "Medien" / "Sync" / "Animes" / "S" / "a.mkv").read_bytes() == b"x"


@pytest.mark.parametrize("interval,subdir", [("abc", ""), ("-1", ""), ("1000", ""), ("6", "../draussen"), ("6", "/etc")])
def test_ungueltige_zeitplan_einstellungen(env, interval, subdir):
    with pytest.raises(SyncError):
        sy.save_schedule(env.conn, interval, subdir)


def test_zeitplan_speichern_und_loeschen(env):
    sy.save_schedule(env.conn, "6", "Medien")
    assert (sy.get_interval_hours(env.conn), sy.get_subdir(env.conn)) == (6.0, "Medien")
    sy.save_schedule(env.conn, "0", "")
    assert (sy.get_interval_hours(env.conn), sy.get_subdir(env.conn)) == (0.0, "")


# --- Fortschritt, Protokoll, Zeitplan -------------------------------------------------------

def test_fortschritt_waehrend_des_laufs(env):
    for i in range(3):
        env.host.add(f"S/f{i}.mkv", b"x" * 1000, MTIME)
    env.select("S")
    seen = []

    def spy(sent):
        p = env.engine.status()
        seen.append((p.running, p.phase, p.planned_files, p.planned_bytes, p.done_files, p.current))

    env.host.on_chunk = spy
    env.run()
    assert seen and all(s[:4] == (True, "download", 3, 3000) for s in seen)
    assert {s[5] for s in seen} == {"S/f0.mkv", "S/f1.mkv", "S/f2.mkv"}
    assert max(s[4] for s in seen) == 2  # zuletzt: zwei Dateien fertig, die dritte läuft
    after = env.engine.status()
    assert not after.running and after.phase == ""


def test_zweiter_start_waehrend_des_laufs_wird_abgelehnt(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    inside = []
    env.host.on_chunk = lambda sent: inside.append((env.engine.start(), env.engine.status().running))
    env.run()
    assert inside and all(started is False and running for started, running in inside)
    assert env.conn.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0] == 1
    env.host.on_chunk = None
    with pytest.raises(RuntimeError):
        env.engine._reserve("blockiert")  # reserviert...
        env.engine.run_once()  # ...und der zweite Lauf wird abgelehnt
    env.engine._update(running=False)
    assert env.engine.start() is True  # nach dem Ende geht es wieder
    env.engine.wait(10)


def test_im_hintergrund_starten_und_warten(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    assert env.engine.start("Zeitplan") is True
    env.engine.wait(10)
    assert dest(env, "S/a.mkv").exists() and env.last()["reason"] == "Zeitplan"


def test_protokoll_wird_begrenzt(env):
    for i in range(30):
        store.add_event(env.conn, 1, "info", "geladen", f"p{i}", "x")
    store.prune_events(env.conn, keep=10)
    rows = store.recent_events(env.conn, "alle", 100)
    assert len(rows) == 10 and rows[0]["path"] == "p29"


def test_protokoll_filter(env):
    store.add_event(env.conn, 1, "info", "geladen", "a", "")
    store.add_event(env.conn, 1, "warn", "konflikt", "b", "")
    store.add_event(env.conn, 1, "error", "fehler", "c", "")
    assert [r["path"] for r in store.recent_events(env.conn, "probleme")] == ["c", "b"]
    assert [r["path"] for r in store.recent_events(env.conn, "geladen")] == ["a"]
    assert len(store.recent_events(env.conn, "unsinn")) == 3


def now():
    return datetime.now(timezone.utc)


def add_run(env, started, status):
    env.conn.execute("INSERT INTO sync_runs (started_at, status) VALUES (?, ?)", (store.format_time(started), status))
    env.conn.commit()


def test_zeitplan_faelligkeit(env):
    env.select("S")
    n = now()
    assert env.engine.due(n) is False  # kein Intervall eingestellt
    sy.save_schedule(env.conn, "6", "")
    assert env.engine.due(n) is False  # noch nie manuell synchronisiert
    add_run(env, n - timedelta(hours=5), "ok")
    assert env.engine.due(n) is False
    add_run(env, n - timedelta(hours=7), "ok")
    assert env.engine.due(n) is True
    add_run(env, n - timedelta(minutes=5), "abgebrochen")
    assert env.engine.due(n) is False  # Benutzer hat gestoppt
    add_run(env, n - timedelta(minutes=5), "unterbrochen")
    assert env.engine.due(n) is True  # Neustart mitten im Lauf: weitermachen
    add_run(env, n - timedelta(hours=9), "fehler")
    assert env.engine.due(n) is True  # nach einem Fehler beim nächsten Intervall wieder versuchen


def test_zeitplan_ohne_host_oder_auswahl(env):
    sy.save_schedule(env.conn, "1", "")
    add_run(env, now() - timedelta(days=1), "ok")
    assert env.engine.due() is False  # keine Auswahl
    env.select("S")
    assert env.engine.due() is True
    cm.delete_connection(env.conn)
    assert env.engine.due() is False


def test_naechster_lauf(env):
    assert env.engine.next_run_at(env.conn) is None
    sy.save_schedule(env.conn, "6", "")
    assert env.engine.next_run_at(env.conn) is None  # noch kein Lauf
    started = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    add_run(env, started, "ok")
    assert env.engine.next_run_at(env.conn) == started + timedelta(hours=6)


def test_neustart_markiert_laufenden_sync_als_unterbrochen(env):
    add_run(env, now(), "running")
    env.engine.mark_interrupted()
    assert env.last()["status"] == "unterbrochen"


def test_scheduler_startet_faelligen_sync(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    sy.save_schedule(env.conn, "1", "")
    add_run(env, now() - timedelta(hours=3), "ok")
    env.engine.start_scheduler(first_delay=0, tick=0.05)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not dest(env, "S/a.mkv").exists():
        time.sleep(0.05)
    env.engine.stop()
    assert dest(env, "S/a.mkv").read_bytes() == BODY
    assert env.last()["reason"] == "Zeitplan"


def test_beenden_waehrend_des_syncs_ist_unterbrochen(env):
    env.host.add("S/a.mkv", BODY, MTIME)
    env.select("S")
    started = threading.Event()
    env.host.on_chunk = lambda sent: started.set() or time.sleep(0.05)
    env.engine.start()
    assert started.wait(10)
    env.engine.stop()
    assert env.last()["status"] == "unterbrochen"
