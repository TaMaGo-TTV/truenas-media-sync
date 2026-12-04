import os

import pytest

from app.db import connect
from app.host import shares as sh
from app.host.shares import ShareError
from tests.conftest import PASSWORD


# --- Logik -----------------------------------------------------------------

@pytest.mark.parametrize("bad", ["/etc", "../x", "Animes/../../x", "a/../../.."])
def test_unsichere_pfade_werden_abgelehnt(data_dir, bad):
    with pytest.raises(ShareError):
        sh.resolve_dir(data_dir, bad)


def test_normalisieren():
    assert sh.normalize_path("") == ""
    assert sh.normalize_path("./Animes//Serie A/") == "Animes/Serie A"
    assert sh.normalize_path("Animes\\Serie A") == "Animes/Serie A"


def test_symlink_aus_dem_datenordner_wird_abgelehnt(data_dir, tmp_path):
    outside = tmp_path / "ausserhalb"
    outside.mkdir()
    os.symlink(outside, data_dir / "link")
    with pytest.raises(ShareError):
        sh.resolve_dir(data_dir, "link")
    assert "link" not in sh.list_subdirs(data_dir, "")


def test_unterordner_ohne_versteckte_und_dateien(data_dir):
    assert sh.list_subdirs(data_dir, "") == ["Animes", "Filme IRL"]
    assert sh.list_subdirs(data_dir, "Animes") == ["Serie A"]


def test_fehlender_ordner(data_dir):
    with pytest.raises(ShareError):
        sh.list_subdirs(data_dir, "gibt-es-nicht")


# --- Oberfläche ------------------------------------------------------------

def test_leere_liste(logged_in):
    r = logged_in.get("/shares")
    assert r.status_code == 200
    assert "Noch keine Freigabe" in r.text


def test_auswahl_zeigt_ordner_und_krümel(logged_in):
    r = logged_in.get("/shares/new")
    assert "Animes" in r.text and "Filme IRL" in r.text
    assert ".versteckt" not in r.text and "datei.txt" not in r.text

    r = logged_in.get("/shares/new", params={"path": "Animes"})
    assert "Serie A" in r.text
    assert 'name="path" value="Animes"' in r.text


def test_freigabe_anlegen_auflisten_und_entfernen(logged_in, data_dir):
    r = logged_in.post("/shares", data={"name": "Meine Animes", "path": "Animes"})
    assert r.status_code == 303 and r.headers["location"] == "/shares"

    page = logged_in.get("/shares")
    assert "Meine Animes" in page.text and "wurde angelegt" in page.text
    assert "wurde angelegt" not in logged_in.get("/shares").text  # Meldung nur einmal

    dashboard = logged_in.get("/")
    assert ">1<" in dashboard.text

    share_id = sh.list_shares(connect(logged_in.app.state.settings.config_dir))[0].id
    r = logged_in.post(f"/shares/{share_id}/delete")
    assert r.status_code == 303
    assert "Noch keine Freigabe" in logged_in.get("/shares").text
    assert (data_dir / "Animes").is_dir()  # Dateien bleiben unberührt


def test_pfad_mit_leerzeichen(logged_in):
    r = logged_in.post("/shares", data={"name": "Filme", "path": "Filme IRL"})
    assert r.status_code == 303
    assert "Filme IRL" in logged_in.get("/shares").text


def test_freigabe_bleibt_nach_neustart(make_client, tmp_path):
    cfg = tmp_path / "cfg"
    a = make_client("host", config=cfg)
    a.post("/login", data={"password": PASSWORD})
    a.post("/shares", data={"name": "Animes", "path": "Animes"})

    b = make_client("host", config=cfg)
    b.post("/login", data={"password": PASSWORD})
    assert "Animes" in b.get("/shares").text


@pytest.mark.parametrize(
    "name,path,message",
    [
        ("", "Animes", "Namen"),
        ("   ", "Animes", "Namen"),
        ("x" * 61, "Animes", "höchstens"),
        ("Test", "", "Ordner auswählen"),
        ("Test", "gibt-es-nicht", "existiert nicht"),
        ("Test", "../etc", "nicht aus dem Datenordner"),
        ("Test", "/etc", "relativ"),
    ],
)
def test_ungueltige_eingaben(logged_in, name, path, message):
    r = logged_in.post("/shares", data={"name": name, "path": path})
    assert r.status_code == 400
    assert message in r.text
    assert "Noch keine Freigabe" in logged_in.get("/shares").text


def test_doppelter_name_und_pfad(logged_in):
    logged_in.post("/shares", data={"name": "Animes", "path": "Animes"})
    r = logged_in.post("/shares", data={"name": "animes", "path": "Filme IRL"})
    assert r.status_code == 400 and "Namen gibt es schon" in r.text
    r = logged_in.post("/shares", data={"name": "Andere", "path": "Animes"})
    assert r.status_code == 400 and "schon freigegeben" in r.text


def test_fehlerseite_behaelt_eingabe(logged_in):
    r = logged_in.post("/shares", data={"name": "Mein Name", "path": "Animes/Serie A"})
    assert r.status_code == 303
    r = logged_in.post("/shares", data={"name": "Mein Name", "path": "Animes"})
    assert r.status_code == 400
    assert 'value="Mein Name"' in r.text


def test_namen_werden_escaped(logged_in):
    logged_in.post("/shares", data={"name": '<script>alert(1)</script>"\'', "path": "Animes"})
    page = logged_in.get("/shares").text
    assert "<script>alert(1)</script>" not in page


def test_entfernen_unbekannter_freigabe(logged_in):
    r = logged_in.post("/shares/999/delete")
    assert r.status_code == 303
    assert "gibt es nicht mehr" in logged_in.get("/shares").text


def test_auswahl_mit_ungueltigem_pfad_faellt_auf_wurzel_zurueck(logged_in):
    r = logged_in.get("/shares/new", params={"path": "../.."})
    assert r.status_code == 400
    assert "Animes" in r.text


def test_statische_dateien(client):
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/theme.js").status_code == 200
