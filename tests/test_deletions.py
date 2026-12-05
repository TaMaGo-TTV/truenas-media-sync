"""Auf dem Host gelöschte und umbenannte Dateien: Papierkorb, Schutz bei vielen Löschungen, Umbenennungen erkennen."""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.client import connection as cm
from app.client import selection as sel_mod
from app.client import sync as sy
from app.client import syncstore as store
from app.client.sync import SyncEngine
from app.db import connect
from tests.conftest import PASSWORD
from tests.fakehost import TOKEN, FakeHost, xxh

MTIME = 1_700_000_000_000_000_000
BODY = bytes(range(256)) * 8


@pytest.fixture
def env(tmp_path: Path):
    cfg, target = tmp_path / "cfg", tmp_path / "ziel"
    target.mkdir()
    host = FakeHost()
    conn = connect(cfg)
    cm.save_connection(conn, "host:8088", TOKEN)
    engine = SyncEngine(cfg, target, get_transport=host.transport, min_free_bytes=0, retry_delays=(0, 0, 0))

    def events(kind=None):
        rows = conn.execute("SELECT * FROM sync_events ORDER BY id").fetchall()
        return [(r["kind"], r["path"], r["message"]) for r in rows if kind is None or r["kind"] == kind]

    def mode(name, days="", pct=""):
        sy.save_delete_settings(conn, name, days, pct)

    sel_mod.toggle(conn, 1, "Animes", "")  # die ganze Freigabe
    return type("Env", (), dict(cfg=cfg, target=target, host=host, conn=conn, engine=engine, events=events, mode=mode,
                                last=lambda: store.last_run(conn), run=engine.run_once))


def local(env, rel):
    return env.target / "Animes" / rel


def trash(env, rel):
    return env.target / ".papierkorb" / store.utc_now().strftime("%Y-%m-%d") / "Animes" / rel


def populate(env, count, folder="Serien/S00", size=64):
    for i in range(count):
        env.host.add(f"{folder}/e{i:02d}.mkv", bytes([i]) * size + str(i).encode(), MTIME + i)
    env.run()
    assert env.last()["downloaded_files"] == count


# --- Einstellungen und Bausteine -----------------------------------------------------------------------------------------

def test_standard_ist_behalten_30_tage_20_prozent(env):
    s = sy.get_delete_settings(env.conn)
    assert (s.mode, s.trash_days, s.pause_pct) == ("behalten", 30, 20)


def test_einstellungen_speichern(env):
    s = sy.save_delete_settings(env.conn, "papierkorb", "14", "50")
    assert (s.mode, s.trash_days, s.pause_pct) == ("papierkorb", 14, 50)
    assert sy.get_delete_settings(env.conn) == s
    s = sy.save_delete_settings(env.conn, "loeschen", "", "")  # leer = Standardwerte
    assert (s.mode, s.trash_days, s.pause_pct) == ("loeschen", 30, 20)
    assert sy.save_delete_settings(env.conn, "behalten", "30", "20").mode == "behalten"


@pytest.mark.parametrize("mode,days,pct,message", [
    ("unsinn", "30", "20", "drei Möglichkeiten"), ("papierkorb", "0", "20", "Aufbewahrung"),
    ("papierkorb", "abc", "20", "ganze Zahl"), ("papierkorb", "30", "0", "zwischen 1 und 100"),
    ("papierkorb", "30", "101", "zwischen 1 und 100"), ("papierkorb", "99999", "20", "zwischen"),
])
def test_ungueltige_einstellungen(env, mode, days, pct, message):
    sy.save_delete_settings(env.conn, "papierkorb", "10", "30")
    with pytest.raises(sy.SyncError, match=message):
        sy.save_delete_settings(env.conn, mode, days, pct)
    assert sy.get_delete_settings(env.conn).trash_days == 10  # nichts halb gespeichert


def test_beschaedigte_einstellungen_fallen_auf_sicheres_zurueck(env):
    for key, value in [("delete_mode", "alles-weg"), ("trash_days", "x"), ("delete_pause_pct", "-5")]:
        sy.set_setting(env.conn, key, value)
    s = sy.get_delete_settings(env.conn)
    assert s.mode == "behalten" and s.trash_days == 30 and s.pause_pct == 20


@pytest.mark.parametrize("count,registered,pct,expected", [
    (9, 9, 20, False),      # unter dem Mindestwert: bei winzigen Mengen nie
    (10, 10, 20, True),     # alles weg
    (20, 100, 20, False),   # genau 20 %: noch erlaubt
    (21, 100, 20, True),    # mehr als 20 %: Pause
    (10, 100, 20, False), (10, 40, 20, True), (50, 100, 50, False), (51, 100, 50, True),
    (10, 0, 20, True),      # nichts bekannt: lieber nichts löschen
])
def test_schutz_bei_vielen_loeschungen(count, registered, pct, expected):
    assert sy.should_pause(count, registered, pct) is expected


def item(path, size=100, hash="h", mtime=MTIME, reason="neu", action="download"):
    return sy.Item(1, "Animes", path, size, mtime, hash, action, reason, Path("/x") / path)


def row(path, size=100, hash="h", mtime=MTIME):
    return store.LocalFile(path, store.FileState(size, mtime, hash))


def test_zuordnung_nach_groesse_und_pruefsumme():
    new = [item("S01/a.mkv", hash="A"), item("S01/b.mkv", hash="B")]
    rest = sy.match_renames(new, [row("S00/a.mkv", hash="A"), row("S00/b.mkv", hash="B"), row("S00/c.mkv", hash="C")])
    assert [(i.action, i.source) for i in new] == [("move", "S00/a.mkv"), ("move", "S00/b.mkv")]
    assert [r.path for r in rest] == ["S00/c.mkv"]


def test_gleiche_pruefsumme_aber_andere_groesse_ist_keine_umbenennung():
    new = [item("n.mkv", size=100, hash="A")]
    rest = sy.match_renames(new, [row("o.mkv", size=101, hash="A")])
    assert new[0].action == "download" and len(rest) == 1


def test_andere_pruefsumme_ist_keine_umbenennung_auch_bei_gleicher_zeit():
    new = [item("n.mkv", hash="A")]
    rest = sy.match_renames(new, [row("o.mkv", hash="B")])  # gleiche Größe, gleiche Zeit, aber anderer Inhalt
    assert new[0].action == "download" and len(rest) == 1


def test_ohne_pruefsumme_zaehlt_groesse_und_aenderungszeit():
    new = [item("n.mkv", hash=None, mtime=5)]
    assert sy.match_renames(new, [row("o.mkv", hash="A", mtime=5)]) == [] and new[0].action == "move"
    new = [item("n.mkv", hash=None, mtime=5)]
    rest = sy.match_renames(new, [row("o.mkv", hash="A", mtime=6)])
    assert new[0].action == "download" and len(rest) == 1
    new = [item("n.mkv", hash="A", mtime=5)]
    assert sy.match_renames(new, [row("o.mkv", hash=None, mtime=5)]) == [] and new[0].action == "move"


def test_jede_lokale_datei_nur_einmal_zugeordnet():
    new = [item("n1.mkv", hash="A"), item("n2.mkv", hash="A")]  # zwei neue Dateien mit gleichem Inhalt
    rest = sy.match_renames(new, [row("o.mkv", hash="A")])
    assert sorted(i.action for i in new) == ["download", "move"] and rest == []


def test_bevorzugt_gleichen_dateinamen():
    new = [item("S01/x.mkv", hash="A")]
    sy.match_renames(new, [row("S00/a.mkv", hash="A"), row("S00/x.mkv", hash="A")])
    assert new[0].source == "S00/x.mkv"


def test_nur_neue_dateien_kommen_in_frage():
    new = [item("n.mkv", hash="A", reason="auf dem Host geändert"), item("m.mkv", hash="A", action="check", reason="x")]
    rest = sy.match_renames(new, [row("o.mkv", hash="A")])
    assert [i.action for i in new] == ["download", "check"] and len(rest) == 1


def test_leere_ordner_werden_aufgeraeumt_aber_nie_die_wurzel(tmp_path):
    root = tmp_path / "Animes"
    (root / "a" / "b").mkdir(parents=True)
    sy._prune_empty_dirs(root / "a" / "b", root)
    assert root.is_dir() and not (root / "a").exists()
    (root / "c" / "d").mkdir(parents=True)
    (root / "c" / "datei").write_text("x")
    sy._prune_empty_dirs(root / "c" / "d", root)
    assert (root / "c").is_dir() and not (root / "c" / "d").exists()  # nicht leer: bleibt
    sy._prune_empty_dirs(tmp_path, root)  # außerhalb der Wurzel: nichts
    assert tmp_path.is_dir()


def test_aufraeumen_bleibt_in_der_freigabe(tmp_path):
    root = tmp_path / "Animes"
    root.mkdir()
    outside = tmp_path / "leer"
    outside.mkdir()
    sy._prune_empty_dirs(outside, root)
    assert outside.is_dir()  # liegt nicht unter der Freigabe: nicht angefasst


def test_papierkorb_nur_echte_tagesordner(tmp_path):
    bin_ = tmp_path / ".papierkorb"
    bin_.mkdir()
    outside = tmp_path / "ausserhalb"
    outside.mkdir()
    (outside / "wichtig").write_text("x")
    (bin_ / "2020-01-01").symlink_to(outside)  # ein Tagesordner, der in Wahrheit eine Verknüpfung ist
    (bin_ / "2020-01-02").write_text("eine Datei, kein Ordner")
    assert sy.purge_trash(bin_, 1, datetime(2026, 1, 1, tzinfo=timezone.utc)) == 0
    assert (outside / "wichtig").exists() and (bin_ / "2020-01-02").exists()


def test_papierkorb_leeren_nur_alte_tage(tmp_path):
    bin_ = tmp_path / ".papierkorb"
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)
    for name in ("2026-12-01", "2026-11-30", "2026-11-01", "2020-01-01", "kein-datum"):
        (bin_ / name).mkdir(parents=True)
        (bin_ / name / "f").write_text("x")
    (bin_ / "lose-datei").write_text("x")
    assert sy.purge_trash(bin_, 30, now) == 3  # älter als 30 Tage: 2026-11-30, 2026-11-01, 2020-01-01
    assert sorted(p.name for p in bin_.iterdir()) == ["2026-12-01", "kein-datum", "lose-datei"]
    assert sy.purge_trash(tmp_path / "gibt-es-nicht", 30, now) == 0


def test_papierkorb_verknuepfung_wird_nicht_verfolgt(tmp_path):
    outside = tmp_path / "ausserhalb"
    (outside / "2000-01-01").mkdir(parents=True)
    bin_ = tmp_path / ".papierkorb"
    bin_.symlink_to(outside)
    assert sy.purge_trash(bin_, 1, datetime(2026, 1, 1, tzinfo=timezone.utc)) == 0
    assert (outside / "2000-01-01").is_dir()


# --- Löschen auf dem Host ---------------------------------------------------------------------------------------------------

def test_behalten_ist_der_standard(env):
    populate(env, 3)
    env.host.remove("Serien/S00/e01.mkv")
    env.run()
    assert local(env, "Serien/S00/e01.mkv").exists()  # bleibt liegen
    assert env.events("entfernt") == [] and env.last()["removed_files"] == 0
    assert not (env.target / ".papierkorb").exists()
    env.run()
    assert env.last()["planned_files"] == 0 and env.last()["status"] == "ok"


def test_in_den_papierkorb(env):
    env.mode("papierkorb")
    populate(env, 3)
    content = local(env, "Serien/S00/e01.mkv").read_bytes()
    env.host.remove("Serien/S00/e01.mkv")
    env.run()
    assert not local(env, "Serien/S00/e01.mkv").exists()
    assert trash(env, "Serien/S00/e01.mkv").read_bytes() == content
    assert local(env, "Serien/S00/e00.mkv").exists() and local(env, "Serien/S00/e02.mkv").exists()
    assert store.get_local(env.conn, 1, "Serien/S00/e01.mkv") is None
    assert env.last()["removed_files"] == 1 and env.last()["status"] == "ok"
    assert [e[0] for e in env.events("entfernt")] == ["entfernt"] and "Papierkorb" in env.events("entfernt")[0][2]
    env.run()
    assert env.last()["removed_files"] == 0  # nichts mehr zu tun


def test_sofort_loeschen(env):
    env.mode("loeschen")
    populate(env, 3)
    env.host.remove("Serien/S00/e00.mkv")
    env.run()
    assert not local(env, "Serien/S00/e00.mkv").exists()
    assert not (env.target / ".papierkorb").exists()
    assert env.last()["removed_files"] == 1


def test_leerer_ordner_verschwindet_die_freigabe_bleibt(env):
    env.mode("loeschen")
    env.host.add("Einzel/ordner/nur.mkv", b"x", MTIME)
    env.run()
    env.host.remove("Einzel/ordner/nur.mkv")
    env.run()
    assert not (env.target / "Animes" / "Einzel").exists() and (env.target / "Animes").is_dir()


def test_gleicher_pfad_zweimal_am_selben_tag_im_papierkorb(env):
    env.mode("papierkorb")
    env.host.add("a.mkv", b"erste", MTIME)
    env.run()
    env.host.remove("a.mkv")
    env.run()
    env.host.add("a.mkv", b"zweite", MTIME + 1)
    env.run()
    env.host.remove("a.mkv")
    env.run()
    assert trash(env, "a.mkv").read_bytes() == b"erste" and trash(env, "a.mkv.1").read_bytes() == b"zweite"


def test_lokal_veraenderte_datei_wird_nicht_entfernt(env):
    env.mode("loeschen")
    populate(env, 2)
    local(env, "Serien/S00/e00.mkv").write_bytes(b"ich habe das bearbeitet und es ist laenger")
    env.host.remove("Serien/S00/e00.mkv")
    env.run()
    assert local(env, "Serien/S00/e00.mkv").read_bytes().startswith(b"ich habe")
    assert env.last()["removed_files"] == 0
    assert "lokal aber verändert" in env.events("übersprungen")[0][2]
    assert store.get_local(env.conn, 1, "Serien/S00/e00.mkv") is None  # wird nicht mehr verwaltet, keine Wiederholung
    env.run()
    assert len(env.events("übersprungen")) == 1


def test_lokal_schon_weg_wird_still_vergessen(env):
    env.mode("loeschen")
    populate(env, 2)
    local(env, "Serien/S00/e00.mkv").unlink()
    env.host.remove("Serien/S00/e00.mkv")
    env.run()
    assert store.get_local(env.conn, 1, "Serien/S00/e00.mkv") is None
    assert env.last()["removed_files"] == 0 and env.last()["status"] == "ok"


def test_eigene_dateien_im_ziel_bleiben_unberuehrt(env):
    env.mode("loeschen")
    populate(env, 3)
    mine = local(env, "Serien/S00/meine-notizen.txt")
    mine.write_text("privat")
    env.host.remove("Serien/S00/e00.mkv")
    env.host.remove("Serien/S00/e01.mkv")
    env.host.remove("Serien/S00/e02.mkv")
    env.run(confirm_deletions=True)
    assert mine.read_text() == "privat" and mine.parent.is_dir()  # der Ordner ist nicht leer, bleibt


def test_abgewaehlter_ordner_loest_nichts_aus(env):
    """Wer einen Ordner abwählt, will ihn nicht mehr synchronisieren, aber nichts verlieren, auch wenn er beim Host weg ist."""
    env.mode("loeschen")
    populate(env, 3)
    sel_mod.toggle(env.conn, 1, "Animes", "")  # Auswahl "ganze Freigabe" wieder entfernen
    sel_mod.toggle(env.conn, 1, "Animes", "Anderer")
    for i in range(3):
        env.host.remove(f"Serien/S00/e{i:02d}.mkv")
    env.run()
    assert all(local(env, f"Serien/S00/e{i:02d}.mkv").exists() for i in range(3))
    assert env.last()["removed_files"] == 0


def test_neue_regel_loest_nichts_aus(env):
    from app.client import rules as rules_mod
    env.mode("loeschen")
    populate(env, 3)
    rules_mod.add_rule(env.conn, "exclude", "*.mkv")
    for i in range(3):
        env.host.remove(f"Serien/S00/e{i:02d}.mkv")
    env.run()
    assert all(local(env, f"Serien/S00/e{i:02d}.mkv").exists() for i in range(3))
    assert env.last()["removed_files"] == 0


def test_noch_nicht_fertige_datei_gilt_nicht_als_geloescht(env):
    env.mode("loeschen")
    populate(env, 3)
    env.host.pending.add((1, "Serien/S00/e01.mkv"))  # wird auf dem Host gerade verändert
    env.run()
    assert local(env, "Serien/S00/e01.mkv").exists() and env.last()["removed_files"] == 0
    env.host.pending.clear()
    env.run()
    assert local(env, "Serien/S00/e01.mkv").exists()


def test_unfertige_datei_wird_nicht_geladen_bevor_sie_fertig_ist(env):
    populate(env, 2)
    env.host.add("Serien/S00/neu.mkv", b"noch im upload", MTIME)
    env.host.pending.add((1, "Serien/S00/neu.mkv"))
    env.host.change("Serien/S00/e00.mkv", b"gerade geaendert", MTIME + 5)
    env.host.pending.add((1, "Serien/S00/e00.mkv"))
    before = len(env.host.file_requests())
    env.run()
    assert len(env.host.file_requests()) == before and env.last()["planned_files"] == 0
    assert not local(env, "Serien/S00/neu.mkv").exists()
    env.host.pending.clear()
    env.run()
    assert local(env, "Serien/S00/neu.mkv").read_bytes() == b"noch im upload"
    assert local(env, "Serien/S00/e00.mkv").read_bytes() == b"gerade geaendert"


def test_umbenennung_waehrend_der_host_noch_rechnet(env):
    """Nach dem Umbenennen ist der neue Pfad beim Host erst „in Arbeit“ (Prüfsumme). Bis dahin nichts wegräumen."""
    env.mode("loeschen")
    populate(env, 3)
    before = len(env.host.file_requests())
    for i in range(3):
        env.host.rename(f"Serien/S00/e{i:02d}.mkv", f"Serien/S01/e{i:02d}.mkv")
        env.host.pending.add((1, f"Serien/S01/e{i:02d}.mkv"))
    env.run()
    assert all(local(env, f"Serien/S00/e{i:02d}.mkv").exists() for i in range(3))  # nichts entfernt
    assert env.last()["removed_files"] == 0 and len(env.host.file_requests()) == before
    env.host.pending.clear()  # der Host ist fertig
    env.run()
    assert env.last()["moved_files"] == 3 and env.last()["downloaded_files"] == 0
    assert all(local(env, f"Serien/S01/e{i:02d}.mkv").exists() for i in range(3))
    assert not local(env, "Serien/S00").exists()


def test_andere_unfertige_datei_haelt_eine_echte_loeschung_nicht_auf(env):
    env.mode("loeschen")
    populate(env, 3)
    env.host.remove("Serien/S00/e00.mkv")
    env.host.add("ganz/anders.mkv", b"x" * 7, MTIME + 123456)  # andere Größe und Zeit, in Arbeit
    env.host.pending.add((1, "ganz/anders.mkv"))
    env.run()
    assert not local(env, "Serien/S00/e00.mkv").exists() and env.last()["removed_files"] == 1


def test_veraenderte_datei_wird_ersetzt_nicht_entfernt(env):
    env.mode("papierkorb")
    populate(env, 2)
    env.host.change("Serien/S00/e00.mkv", b"neue version", MTIME + 999)
    env.run()
    assert local(env, "Serien/S00/e00.mkv").read_bytes() == b"neue version"
    assert env.last()["removed_files"] == 0 and env.last()["downloaded_files"] == 1


def test_datei_taucht_wieder_auf(env):
    env.mode("papierkorb")
    populate(env, 2)
    original = local(env, "Serien/S00/e00.mkv").read_bytes()
    env.host.remove("Serien/S00/e00.mkv")
    env.run()
    env.host.add("Serien/S00/e00.mkv", original, MTIME)
    env.run()
    assert local(env, "Serien/S00/e00.mkv").read_bytes() == original and env.last()["downloaded_files"] == 1


# --- Schutz bei vielen Löschungen ------------------------------------------------------------------------------------------------

def test_viele_loeschungen_pausieren(env):
    env.mode("papierkorb")
    populate(env, 30)
    for i in range(12):  # 40 %
        env.host.remove(f"Serien/S00/e{i:02d}.mkv")
    env.run()
    assert all(local(env, f"Serien/S00/e{i:02d}.mkv").exists() for i in range(30))  # nichts entfernt
    run = env.last()
    assert run["removed_files"] == 0 and run["paused_files"] == 12 and run["status"] == "ok"
    (event,) = env.events("pausiert")
    assert "12 von 30" in event[2] and "40 %" in event[2] and "20 %" in event[2]
    assert not (env.target / ".papierkorb").exists()


def test_bestaetigung_entfernt_trotzdem(env):
    env.mode("papierkorb")
    populate(env, 30)
    for i in range(12):
        env.host.remove(f"Serien/S00/e{i:02d}.mkv")
    env.run()
    assert env.last()["paused_files"] == 12
    env.run(confirm_deletions=True)
    assert env.last()["removed_files"] == 12 and env.last()["paused_files"] == 0
    assert not local(env, "Serien/S00/e00.mkv").exists() and trash(env, "Serien/S00/e00.mkv").exists()


def test_wenige_loeschungen_bei_kleiner_freigabe_gehen_durch(env):
    env.mode("papierkorb")
    populate(env, 20)
    for i in range(9):  # 45 %, aber weniger als 10 Dateien: kein Grund zur Sorge
        env.host.remove(f"Serien/S00/e{i:02d}.mkv")
    env.run()
    assert env.last()["removed_files"] == 9 and env.last()["paused_files"] == 0


def test_schwelle_ist_einstellbar(env):
    env.mode("papierkorb", pct="50")
    populate(env, 30)
    for i in range(12):  # 40 %: unter 50 %
        env.host.remove(f"Serien/S00/e{i:02d}.mkv")
    env.run()
    assert env.last()["removed_files"] == 12


def test_plattenausfall_beim_host_loescht_nichts(env):
    """Der Host meldet auf einmal keine Dateien mehr (Datenträger nicht eingehängt): der Client bleibt unberührt."""
    env.mode("loeschen")
    populate(env, 30)
    for i in range(30):
        env.host.remove(f"Serien/S00/e{i:02d}.mkv")
    env.run()
    assert all(local(env, f"Serien/S00/e{i:02d}.mkv").exists() for i in range(30))
    assert env.last()["paused_files"] == 30


def test_pausierte_loeschung_zaehlt_nicht_als_fehler(env):
    env.mode("loeschen")
    populate(env, 12)
    for i in range(12):
        env.host.remove(f"Serien/S00/e{i:02d}.mkv")
    env.run()
    assert env.last()["status"] == "ok"
    assert [e for e in env.events() if e[0] == "pausiert"]


def test_wirkt_je_freigabe(env):
    env.host.shares[2] = {"name": "Filme", "files": {}}
    sel_mod.toggle(env.conn, 2, "Filme", "")
    env.mode("loeschen")
    for i in range(20):
        env.host.add(f"S/a{i}.mkv", bytes([i]) * 50, MTIME + i, share=1)
        env.host.add(f"F/f{i}.mkv", bytes([i]) * 70, MTIME + i, share=2)
    env.run()
    for i in range(12):
        env.host.remove(f"S/a{i}.mkv", share=1)  # 60 % der Freigabe 1: Pause
    env.host.remove("F/f0.mkv", share=2)  # 5 % der Freigabe 2: geht durch
    env.run()
    assert env.last()["paused_files"] == 12 and env.last()["removed_files"] == 1
    assert not (env.target / "Filme" / "F" / "f0.mkv").exists() and (env.target / "Animes" / "S" / "a0.mkv").exists()


# --- Umbenennen ---------------------------------------------------------------------------------------------------------------------

def test_einzelne_datei_umbenannt(env):
    populate(env, 3)
    before = len(env.host.file_requests())
    content = local(env, "Serien/S00/e01.mkv").read_bytes()
    env.host.rename("Serien/S00/e01.mkv", "Serien/S00/Folge 1.mkv")
    env.run()
    assert len(env.host.file_requests()) == before  # nichts geladen
    assert local(env, "Serien/S00/Folge 1.mkv").read_bytes() == content
    assert not local(env, "Serien/S00/e01.mkv").exists()
    assert store.get_local(env.conn, 1, "Serien/S00/e01.mkv") is None
    assert store.get_local(env.conn, 1, "Serien/S00/Folge 1.mkv") is not None
    run = env.last()
    assert run["moved_files"] == 1 and run["planned_files"] == 0 and run["downloaded_files"] == 0
    (event,) = env.events("umbenannt")
    assert event[1] == "Serien/S00/Folge 1.mkv" and "Serien/S00/e01.mkv" in event[2]


def test_ganzer_ordner_umbenannt_ohne_neu_laden_und_ohne_pause(env):
    """Der Fall „Spezial-Ordner S00 wird zu S01“: 30 Dateien, kein einziger Download, keine Löschung."""
    for mode in ("behalten", "papierkorb", "loeschen"):
        env.mode(mode)
        env.host.shares[1]["files"].clear()
        for i in range(30):
            env.host.add(f"Serie/S00/e{i:02d}.mkv", bytes([i]) * 40 + mode.encode(), MTIME + i)
        env.run()
        if local(env, "Serie/S01").exists():
            for p in (env.target / "Animes").rglob("*"):
                pass
        before = len(env.host.file_requests())
        for i in range(30):
            env.host.rename(f"Serie/S00/e{i:02d}.mkv", f"Serie/S01/e{i:02d}.mkv")
        env.run()
        run = env.last()
        assert len(env.host.file_requests()) == before, mode
        assert (run["moved_files"], run["downloaded_files"], run["removed_files"], run["paused_files"]) == (30, 0, 0, 0), mode
        assert all(local(env, f"Serie/S01/e{i:02d}.mkv").exists() for i in range(30)), mode
        assert not local(env, "Serie/S00").exists(), mode  # der leere alte Ordner ist weg
        assert not (env.target / ".papierkorb").exists(), mode
        # für die nächste Runde alles zurücksetzen
        import shutil
        shutil.rmtree(env.target / "Animes")
        env.conn.execute("DELETE FROM local_files")
        env.conn.commit()


def test_viele_folgen_umbenannt_verschiedene_namen(env):
    populate(env, 25, folder="Serie/Staffel 1")
    before = len(env.host.file_requests())
    for i in range(25):
        env.host.rename(f"Serie/Staffel 1/e{i:02d}.mkv", f"Serie/Season 01/Serie - S01E{i + 1:02d}.mkv")
    env.run()
    assert len(env.host.file_requests()) == before and env.last()["moved_files"] == 25
    assert local(env, "Serie/Season 01/Serie - S01E03.mkv").exists() and not local(env, "Serie/Staffel 1").exists()


def test_umbenannt_ohne_pruefsumme_beim_host(env):
    for i in range(3):
        env.host.add(f"S00/e{i}.mkv", bytes([i]) * 30, MTIME + i, hash=None)
    env.run()
    before = len(env.host.file_requests())
    for i in range(3):
        env.host.rename(f"S00/e{i}.mkv", f"S01/e{i}.mkv")
    env.run()
    assert len(env.host.file_requests()) == before and env.last()["moved_files"] == 3


def test_umbenannt_und_zugleich_inhalt_geaendert(env):
    env.mode("papierkorb")
    populate(env, 2)
    env.host.rename("Serien/S00/e00.mkv", "Serien/S01/e00.mkv")
    env.host.change("Serien/S01/e00.mkv", b"ganz andere folge", MTIME + 5000)
    env.run()
    run = env.last()
    assert run["moved_files"] == 0 and run["downloaded_files"] == 1 and run["removed_files"] == 1
    assert local(env, "Serien/S01/e00.mkv").read_bytes() == b"ganz andere folge"
    assert trash(env, "Serien/S00/e00.mkv").exists()


def test_umbenannt_aber_lokal_veraendert_laedt_normal(env):
    populate(env, 2)
    local(env, "Serien/S00/e00.mkv").write_bytes(b"lokal bearbeitet, andere groesse")
    env.host.rename("Serien/S00/e00.mkv", "Serien/S00/neu.mkv")
    env.run()
    assert env.last()["moved_files"] == 0 and env.last()["downloaded_files"] == 1
    assert local(env, "Serien/S00/e00.mkv").read_bytes().startswith(b"lokal bearbeitet")  # nichts verloren


def test_umbenannt_ziel_ist_lokal_belegt(env):
    populate(env, 2)
    blocker = local(env, "Serien/S00/neu.mkv")
    blocker.write_bytes(b"eigene datei mit anderem inhalt")
    env.host.rename("Serien/S00/e00.mkv", "Serien/S00/neu.mkv")
    env.run()
    assert blocker.read_bytes() == b"eigene datei mit anderem inhalt"  # nie überschrieben
    assert env.last()["conflicts"] == 1 and env.last()["moved_files"] == 0


def test_verschieben_ueberschreibt_nie_eine_vorhandene_datei(env):
    """Zusätzliche Absicherung in der Verschiebung selbst, falls das Ziel erst nach der Planung belegt wird."""
    populate(env, 1)
    target = local(env, "Serien/S00/belegt.mkv")
    target.write_bytes(b"andere datei")
    moved = sy.Item(1, "Animes", "Serien/S00/belegt.mkv", len(BODY), MTIME, None, "move", "umbenannt", target,
                    source="Serien/S00/e00.mkv")
    assert env.engine._move_one(env.conn, 1, moved, env.target) is False
    assert target.read_bytes() == b"andere datei" and local(env, "Serien/S00/e00.mkv").exists()


def test_kopie_auf_dem_host_ist_keine_umbenennung(env):
    populate(env, 2)
    original = env.host.shares[1]["files"]["Serien/S00/e00.mkv"]
    env.host.add("Kopie/e00.mkv", original["content"], original["mtime_ns"])  # beide Pfade existieren jetzt
    env.run()
    assert env.last()["moved_files"] == 0 and env.last()["downloaded_files"] == 1
    assert local(env, "Serien/S00/e00.mkv").exists() and local(env, "Kopie/e00.mkv").exists()


def test_vorschau_aendert_nichts(env):
    env.mode("papierkorb")
    populate(env, 25)
    env.host.rename("Serien/S00/e00.mkv", "Serien/S01/e00.mkv")
    for i in range(1, 4):
        env.host.remove(f"Serien/S00/e{i:02d}.mkv")
    runs_before = env.conn.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0]
    rows_before = env.conn.execute("SELECT COUNT(*) FROM local_files").fetchone()[0]
    result = env.engine.preview_changes()
    assert result["error"] is None and result["supported"] is True
    assert result["moves"] == [("Animes", "Serien/S00/e00.mkv", "Serien/S01/e00.mkv")]
    assert [p for _, p in result["removals"]] == [f"Serien/S00/e{i:02d}.mkv" for i in range(1, 4)]
    assert result["paused"] == []
    assert local(env, "Serien/S00/e00.mkv").exists() and all(local(env, f"Serien/S00/e{i:02d}.mkv").exists() for i in range(1, 4))
    assert env.conn.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0] == runs_before
    assert env.conn.execute("SELECT COUNT(*) FROM local_files").fetchone()[0] == rows_before
    assert not (env.target / ".papierkorb").exists()


def test_vorschau_meldet_pause(env):
    env.mode("loeschen")
    populate(env, 20)
    for i in range(10):
        env.host.remove(f"Serien/S00/e{i:02d}.mkv")
    result = env.engine.preview_changes()
    assert len(result["removals"]) == 10 and result["paused"] == [{"share": "Animes", "count": 10, "registered": 20}]


def test_vorschau_fehler(env):
    env.conn.execute("DELETE FROM host_connections")
    env.conn.commit()
    assert "kein Host" in env.engine.preview_changes()["error"]


# --- Älterer Host, Abbruch, Fehler ----------------------------------------------------------------------------------------------------

def test_aelterer_host_erkennt_nichts_aber_der_sync_laeuft(env):
    env.mode("loeschen")
    populate(env, 12)
    env.host.supports_all = False
    for i in range(3):
        env.host.remove(f"Serien/S00/e{i:02d}.mkv")
    env.host.add("neu.mkv", b"neu", MTIME)
    env.run()
    assert all(local(env, f"Serien/S00/e{i:02d}.mkv").exists() for i in range(3))
    assert local(env, "neu.mkv").exists() and env.last()["status"] == "ok"
    (hint,) = env.events("hinweis")
    assert "älter" in hint[2]
    assert env.engine.preview_changes()["supported"] is False


def test_nichts_wird_entfernt_wenn_der_lauf_abgebrochen_wurde(env, monkeypatch):
    env.mode("loeschen")
    populate(env, 12)
    env.host.remove("Serien/S00/e00.mkv")
    monkeypatch.setattr(env.engine, "_download_all", lambda *a, **k: (env.engine.cancel(), None)[1])
    env.run()
    assert local(env, "Serien/S00/e00.mkv").exists()


def test_nichts_wird_entfernt_wenn_der_token_abgelehnt_wird(env):
    env.mode("loeschen")
    populate(env, 12)
    env.host.remove("Serien/S00/e00.mkv")
    env.host.add("Serien/S00/neu.mkv", b"neu", MTIME)
    env.host.statuses["Serien/S00/neu.mkv"] = [401]
    env.run()
    assert env.last()["status"] == "fehler" and local(env, "Serien/S00/e00.mkv").exists()


def test_host_nicht_erreichbar_loescht_nichts(env):
    env.mode("loeschen")
    populate(env, 12)
    env.host.shares.clear()
    env.run()  # Freigabe gibt es beim Host nicht mehr
    assert all(local(env, f"Serien/S00/e{i:02d}.mkv").exists() for i in range(12))
    assert env.last()["removed_files"] == 0


def test_unsicherer_pfad_im_bestand_wird_nie_ausserhalb_angefasst(env, tmp_path):
    env.mode("loeschen")
    populate(env, 2)
    outside = tmp_path / "ausserhalb.txt"
    outside.write_text("darf bleiben")
    store.put_local(env.conn, 1, "../../ausserhalb.txt", store.FileState(12, MTIME, None))
    env.run()
    assert outside.read_text() == "darf bleiben"
    assert store.get_local(env.conn, 1, "../../ausserhalb.txt") is None  # unbrauchbarer Eintrag wurde verworfen


def test_alter_papierkorb_wird_am_ende_des_laufs_geleert(env):
    env.mode("papierkorb", days="30")
    populate(env, 2)
    old = env.target / ".papierkorb" / "2020-01-01" / "Animes"
    old.mkdir(parents=True)
    (old / "alt.mkv").write_text("alt")
    fresh_day = (store.utc_now() - timedelta(days=5)).strftime("%Y-%m-%d")
    (env.target / ".papierkorb" / fresh_day).mkdir()
    env.run()
    assert not (env.target / ".papierkorb" / "2020-01-01").exists()
    assert (env.target / ".papierkorb" / fresh_day).is_dir()
    assert any("endgültig gelöscht" in e[2] for e in env.events("entfernt"))


def test_papierkorb_wird_auch_im_modus_behalten_geleert(env):
    env.mode("behalten")
    populate(env, 1)
    (env.target / ".papierkorb" / "2020-01-01").mkdir(parents=True)
    env.run()
    assert not (env.target / ".papierkorb" / "2020-01-01").exists()


def test_papierkorb_liegt_neben_den_freigaben_nicht_darin(env):
    env.mode("papierkorb")
    populate(env, 2)
    env.host.remove("Serien/S00/e00.mkv")
    env.run()
    assert (env.target / ".papierkorb").is_dir() and not (env.target / "Animes" / ".papierkorb").exists()


# --- Host: Dateiliste mit noch nicht fertigen Dateien ------------------------------------------------------------------------------------

@pytest.fixture
def real_host(make_client, data_dir, tmp_path):
    import time
    from app.host import clients as cl
    from app.host import shares as sh
    for rel, content in {"fertig.mkv": b"a" * 100, "alt-aber-ohne-hash.mkv": b"b" * 100}.items():
        f = data_dir / "Animes" / rel
        f.write_bytes(content)
        os.utime(f, (time.time() - 3600,) * 2)
    fresh = data_dir / "Animes" / "ganz-frisch.mkv"
    fresh.write_bytes(b"c" * 100)  # gerade erst geändert: noch nicht fertig
    admin = make_client("host")
    admin.post("/login", data={"password": PASSWORD})
    admin.post("/shares", data={"name": "Animes", "path": "Animes"})
    admin.app.state.indexer.run_once()
    conn = connect(admin.app.state.settings.config_dir)
    share = sh.list_shares(conn)[0]
    _, token = cl.create_client(conn, "Papa", [share.id])
    from fastapi.testclient import TestClient
    api = TestClient(admin.app, follow_redirects=False)
    api.headers.update({"Authorization": f"Bearer {token}"})
    return type("RH", (), dict(api=api, share=share.id))


def test_host_liste_standard_hat_nur_fertige_dateien(real_host):
    data = real_host.api.get("/api/manifest", params={"share": real_host.share}).json()
    names = [f["path"] for f in data["files"]]
    assert "ganz-frisch.mkv" not in names and "fertig.mkv" in names
    assert "all" not in data and all("ready" not in f for f in data["files"])  # Antwort unverändert wie bisher


def test_host_liste_mit_all_zeigt_auch_unfertige(real_host):
    data = real_host.api.get("/api/manifest", params={"share": real_host.share, "all": 1}).json()
    assert data["all"] is True
    ready = {f["path"]: f["ready"] for f in data["files"]}
    assert ready["fertig.mkv"] is True and ready["ganz-frisch.mkv"] is False
    assert set(ready) == {"fertig.mkv", "alt-aber-ohne-hash.mkv", "ganz-frisch.mkv"}


def test_host_liste_mit_all_blaettert(real_host):
    seen, after = [], 0
    while True:
        data = real_host.api.get("/api/manifest", params={"share": real_host.share, "all": 1, "after": after, "limit": 2}).json()
        seen += [f["path"] for f in data["files"]]
        after = data["next"]
        if after is None:
            break
    assert len(seen) == 3 and len(set(seen)) == 3


def test_host_all_ist_nur_fuer_erlaubte_freigaben(real_host):
    assert real_host.api.get("/api/manifest", params={"share": 999, "all": 1}).status_code == 404


# --- Seiten ---------------------------------------------------------------------------------------------------------------------------------

@pytest.fixture
def web(make_client):
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    return c


def test_einstellungen_zeigen_die_drei_moeglichkeiten(web):
    page = web.get("/settings").text
    assert "Dateien, die auf dem Host gelöscht wurden" in page
    assert "Behalten" in page and "In den Papierkorb verschieben" in page and "Sofort löschen" in page
    assert 'value="behalten" checked' in page and 'value="30"' in page and 'value="20"' in page


def test_einstellungen_speichern_ueber_die_seite(web):
    r = web.post("/settings/deletions", data={"mode": "papierkorb", "trash_days": "14", "pause_pct": "25"})
    assert r.status_code == 303
    page = web.get("/settings").text
    assert 'value="papierkorb" checked' in page and 'value="14"' in page and 'value="25"' in page
    assert "Gespeichert" in page


def test_einstellungen_fehler_ueber_die_seite(web):
    r = web.post("/settings/deletions", data={"mode": "papierkorb", "trash_days": "abc", "pause_pct": "20"})
    assert r.status_code == 400 and "ganze Zahl" in r.text
    assert sy.get_delete_settings(connect(web.app.state.settings.config_dir)).mode == "behalten"


def test_vorschau_seite(web):
    page = web.get("/settings/deletions/preview")
    assert page.status_code == 200 and "kein Host" in page.text  # noch nichts eingerichtet


def test_vorschau_seite_mit_ergebnis(web, monkeypatch):
    monkeypatch.setattr(web.app.state.sync_engine, "preview_changes", lambda: {
        "error": None, "supported": True, "paused": [{"share": "Animes", "count": 12, "registered": 20}],
        "settings": sy.DeleteSettings("papierkorb", 30, 20),
        "moves": [("Animes", "S00/a.mkv", "S01/a.mkv")], "removals": [("Animes", "alt/<b>x</b>.mkv")]})
    page = web.get("/settings/deletions/preview").text
    assert "S00/a.mkv" in page and "S01/a.mkv" in page and "Pausiert für „Animes“" in page
    assert "In den Papierkorb (30 Tage)" in page
    assert "<b>x</b>" not in page and "&lt;b&gt;" in page  # Pfade werden entschärft


def test_dashboard_zeigt_pausierte_loeschungen_mit_knopf(web):
    conn = connect(web.app.state.settings.config_dir)
    run_id = store.start_run(conn, store.format_time(store.utc_now()), "manuell")
    totals = {k: 0 for k in ("planned_files", "planned_bytes", "downloaded_files", "downloaded_bytes", "adopted_files",
                              "conflicts", "skipped_files", "failed_files")}
    totals.update(paused_files=8, moved_files=3, removed_files=2)
    store.finish_run(conn, run_id, store.OK, totals, None)
    page = web.get("/sync/progress").text
    assert "Löschungen pausiert" in page and "Trotzdem entfernen" in page and 'name="confirm_deletions"' in page
    assert "3 umbenannt" in page and "2 entfernt" in page


def test_bestaetigen_startet_den_sync_mit_freigabe(web, monkeypatch):
    calls = []
    monkeypatch.setattr(web.app.state.sync_engine, "start", lambda reason, confirm_deletions=False: calls.append((reason, confirm_deletions)) or True)
    conn = connect(web.app.state.settings.config_dir)
    cm.save_connection(conn, "host:8088", TOKEN)
    sel_mod.toggle(conn, 1, "Animes", "")
    web.post("/sync/start", data={"confirm_deletions": "1"})
    web.post("/sync/start")
    assert calls == [("manuell", True), ("manuell", False)]


def test_aktivitaet_zeigt_neue_arten(web):
    conn = connect(web.app.state.settings.config_dir)
    run_id = store.start_run(conn, store.format_time(store.utc_now()), "manuell")
    for kind, path in [("umbenannt", "a"), ("entfernt", "b"), ("pausiert", None), ("hinweis", None)]:
        store.add_event(conn, run_id, "warn" if kind == "pausiert" else "info", kind, path, "Text zu " + kind)
    page = web.get("/activity").text
    for label in ("Umbenannt", "Entfernt", "Pausiert", "Hinweis"):
        assert label in page
    assert "Pausiert" in web.get("/activity?view=probleme").text


# --- Echter Durchlauf: echter Host, echtes Umbenennen und Löschen auf der Platte ----------------------------------------------------------------

@pytest.fixture
def live(tmp_path):
    import threading
    import time

    import uvicorn

    from app.config import Settings
    from app.host import clients as cl
    from app.host import shares as sh
    from app.main import create_app

    data = tmp_path / "hdata"
    for i in range(12):
        f = data / "Animes" / "Serie" / "S00" / f"e{i:02d}.mkv"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(os.urandom(5000))
        os.utime(f, (time.time() - 3600 - i,) * 2)
    settings = Settings(role="host", config_dir=tmp_path / "hcfg", data_dir=data, admin_password="x",
                        watch_changes=False, scan_interval_hours=0)
    app = create_app(settings)
    hconn = connect(settings.config_dir)
    share = sh.add_share(hconn, data, "Animes", "Animes")
    _, token = cl.create_client(hconn, "Papa", [share.id])
    app.state.indexer.run_once()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]

    cfg, target = tmp_path / "ccfg", tmp_path / "ziel"
    target.mkdir()
    cconn = connect(cfg)
    cm.save_connection(cconn, f"http://127.0.0.1:{port}", token)
    sel_mod.toggle(cconn, share.id, "Animes", "")
    engine = SyncEngine(cfg, target, min_free_bytes=0, retry_delays=(0, 0, 0))
    yield type("Live", (), dict(data=data / "Animes", app=app, engine=engine, target=target, conn=cconn,
                                last=lambda: store.last_run(cconn)))
    server.should_exit = True
    thread.join(10)


def test_echter_host_ordner_umbenennen_und_loeschen(live):
    live.engine.run_once()
    assert live.last()["downloaded_files"] == 12
    sy.save_delete_settings(live.conn, "papierkorb", "", "")

    # Auf dem Host: der ganze Ordner S00 heißt jetzt S01 (echtes Umbenennen auf der Platte)
    os.rename(live.data / "Serie" / "S00", live.data / "Serie" / "S01")
    live.app.state.indexer.run_once()
    live.engine.run_once()
    run = live.last()
    assert (run["moved_files"], run["downloaded_files"], run["removed_files"], run["paused_files"]) == (12, 0, 0, 0)
    assert len(list((live.target / "Animes" / "Serie" / "S01").glob("*.mkv"))) == 12
    assert not (live.target / "Animes" / "Serie" / "S00").exists()

    # Auf dem Host: eine Datei gelöscht
    (live.data / "Serie" / "S01" / "e03.mkv").unlink()
    live.app.state.indexer.run_once()
    live.engine.run_once()
    assert live.last()["removed_files"] == 1
    assert not (live.target / "Animes" / "Serie" / "S01" / "e03.mkv").exists()
    trash_files = list((live.target / ".papierkorb").rglob("e03.mkv"))
    assert len(trash_files) == 1

    # Nichts mehr zu tun
    live.engine.run_once()
    run = live.last()
    assert (run["planned_files"], run["moved_files"], run["removed_files"]) == (0, 0, 0) and run["status"] == "ok"
