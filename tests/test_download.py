import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import connect
from app.host import clients as cl
from app.host import indexer as idx
from app.host import shares as sh
from tests.conftest import PASSWORD
from tests.helpers import xxh

OLD = time.time() - 3600  # „vor einer Stunde“: sicher fertig zum Laden
CONTENT = bytes(range(256)) * 40  # 10240 Bytes, jede Stelle erkennbar


def age(path: Path, when: float = OLD) -> None:
    os.utime(path, (when, when))


@pytest.fixture
def host(make_client, data_dir: Path):
    """Host mit Index. Freigaben: Animes, Filme. Client „Papa“ darf nur Animes."""
    (data_dir / "Animes" / "Serie A" / "e01.mkv").write_bytes(CONTENT)
    (data_dir / "Animes" / "poster.jpg").write_bytes(b"bild")
    (data_dir / "Filme IRL" / "film.mkv").write_bytes(b"geheimer film")
    for f in data_dir.rglob("*"):
        if f.is_file():
            age(f)

    admin = make_client("host")
    admin.post("/login", data={"password": PASSWORD})
    admin.post("/shares", data={"name": "Animes", "path": "Animes"})
    admin.post("/shares", data={"name": "Filme", "path": "Filme IRL"})
    admin.app.state.indexer.run_once()

    conn = connect(admin.app.state.settings.config_dir)
    ids = {s.name: s.id for s in sh.list_shares(conn)}
    client, token = cl.create_client(conn, "Papa", [ids["Animes"]])
    conn.close()

    api = TestClient(admin.app, follow_redirects=False)
    api.headers.update({"Authorization": f"Bearer {token}"})
    return type("Host", (), dict(admin=admin, api=api, ids=ids, token=token, client=client, data=data_dir))


def files_of(api, share_id):
    r = api.get("/api/manifest", params={"share": share_id})
    assert r.status_code == 200
    return {f["path"]: f for f in r.json()["files"]}


# --- Manifest ----------------------------------------------------------------------

def test_manifest_zeigt_nur_erlaubte_freigaben(host):
    r = host.api.get("/api/manifest")
    body = r.json()
    assert r.status_code == 200 and body["client"] == "Papa"
    assert [s["name"] for s in body["shares"]] == ["Animes"]
    animes = body["shares"][0]
    assert (animes["files"], animes["pending"]) == (2, 0)
    assert animes["bytes"] == len(CONTENT) + len(b"bild")
    assert body["hash_algorithm"] == "xxh3-64" and body["scanning"] is False


def test_dateiliste_einer_freigabe(host):
    files = files_of(host.api, host.ids["Animes"])
    assert set(files) == {"Serie A/e01.mkv", "poster.jpg"}
    e01 = files["Serie A/e01.mkv"]
    assert e01["size"] == len(CONTENT) and e01["hash"] == xxh(CONTENT)
    assert e01["mtime_ns"] == (host.data / "Animes/Serie A/e01.mkv").stat().st_mtime_ns


def test_fremde_freigabe_ist_nicht_sichtbar(host):
    for share in (host.ids["Filme"], 9999):
        r = host.api.get("/api/manifest", params={"share": share})
        assert r.status_code == 404 and "geheimer" not in r.text
        r = host.api.get("/api/file", params={"share": share, "path": "film.mkv"})
        assert r.status_code == 404


def test_seiten(host):
    for i in range(5):
        f = host.data / "Animes" / f"extra{i}.mkv"
        f.write_bytes(b"x" * (i + 1))
        age(f)
    host.admin.app.state.indexer.run_once()

    seen, after, pages = [], 0, 0
    while True:
        body = host.api.get(
            "/api/manifest", params={"share": host.ids["Animes"], "after": after, "limit": 3}
        ).json()
        pages += 1
        seen += [f["path"] for f in body["files"]]
        if body["next"] is None:
            break
        after = body["next"]
    assert pages == 3 and len(seen) == len(set(seen)) == 7  # 2 + 5, nichts doppelt

    big = host.api.get("/api/manifest", params={"share": host.ids["Animes"], "limit": 0})
    assert len(big.json()["files"]) == 1  # mindestens 1


def test_unfertige_dateien_werden_nicht_angeboten(host):
    new = host.data / "Animes" / "wird-gerade-hochgeladen.mkv"
    new.write_bytes(b"halb")  # mtime = jetzt
    host.admin.app.state.indexer.run_once()

    assert "wird-gerade-hochgeladen.mkv" not in files_of(host.api, host.ids["Animes"])
    animes = host.api.get("/api/manifest").json()["shares"][0]
    assert animes["pending"] == 1 and animes["files"] == 2
    r = host.api.get("/api/file", params={"share": host.ids["Animes"], "path": new.name})
    assert r.status_code == 404

    age(new)  # jetzt „alt genug“: neuer Scan sieht die geänderte Zeit
    host.admin.app.state.indexer.run_once()
    assert "wird-gerade-hochgeladen.mkv" in files_of(host.api, host.ids["Animes"])


def test_ohne_pruefsumme_nicht_angeboten_wenn_sie_eingeschaltet_sind(host):
    conn = connect(host.admin.app.state.settings.config_dir)
    conn.execute("UPDATE files SET hash = NULL WHERE path = 'poster.jpg'")
    conn.commit()
    assert "poster.jpg" not in files_of(host.api, host.ids["Animes"])
    host.admin.app.state.indexer.hash_files = False  # ohne Prüfsummen zählt nur das Alter
    assert "poster.jpg" in files_of(host.api, host.ids["Animes"])
    assert host.api.get("/api/manifest").json()["hash_algorithm"] is None


def test_manifest_braucht_gueltigen_token(host):
    anon = TestClient(host.admin.app, follow_redirects=False)
    assert anon.get("/api/manifest").status_code == 401
    assert anon.get("/api/file", params={"share": 1, "path": "x"}).status_code == 401
    cl.revoke_token(connect(host.admin.app.state.settings.config_dir), host.client.id)
    assert host.api.get("/api/manifest").status_code == 401


# --- Download ----------------------------------------------------------------------

def get_file(host, path="Serie A/e01.mkv", **kwargs):
    return host.api.get("/api/file", params={"share": host.ids["Animes"], "path": path}, **kwargs)


def test_ganze_datei_laden(host):
    r = get_file(host)
    assert r.status_code == 200 and r.content == CONTENT
    assert r.headers["accept-ranges"] == "bytes"
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["x-file-hash"] == xxh(CONTENT)
    assert r.headers["x-file-hash-algorithm"] == "xxh3-64"
    assert r.headers["x-file-mtime-ns"] == str((host.data / "Animes/Serie A/e01.mkv").stat().st_mtime_ns)
    assert r.headers["cache-control"] == "no-store"


def test_fortsetzen_mit_range(host):
    r = get_file(host, headers={"Range": "bytes=1000-"})
    assert r.status_code == 206 and r.content == CONTENT[1000:]
    assert r.headers["content-range"] == f"bytes 1000-{len(CONTENT) - 1}/{len(CONTENT)}"

    r = get_file(host, headers={"Range": "bytes=10-19"})
    assert r.status_code == 206 and r.content == CONTENT[10:20]

    r = get_file(host, headers={"Range": "bytes=-100"})  # die letzten 100 Bytes
    assert r.status_code == 206 and r.content == CONTENT[-100:]


def test_range_hinter_dem_ende(host):
    r = get_file(host, headers={"Range": f"bytes={len(CONTENT) + 5}-"})
    assert r.status_code == 416


def test_zusammensetzen_nach_abbruch_ergibt_die_originaldatei(host):
    """So arbeitet später der Client: erst ein Stück, dann der Rest."""
    first = get_file(host, headers={"Range": "bytes=0-4095"}).content
    rest = get_file(host, headers={"Range": f"bytes={len(first)}-"}).content
    assert first + rest == CONTENT
    listed = files_of(host.api, host.ids["Animes"])["Serie A/e01.mkv"]
    assert xxh(first + rest) == listed["hash"]  # so prüft der Client später die Datei


def test_head_liefert_nur_kopfzeilen(host):
    r = host.api.head("/api/file", params={"share": host.ids["Animes"], "path": "Serie A/e01.mkv"})
    assert r.status_code == 200 and r.content == b""
    assert r.headers["content-length"] == str(len(CONTENT))


@pytest.mark.parametrize(
    "path",
    ["../Filme IRL/film.mkv", "../../etc/passwd", "/etc/passwd", "Serie A/../../Filme IRL/film.mkv",
     "..", "", ".", "%2e%2e/%2e%2e/etc/passwd", "Serie A", "gibt-es-nicht.mkv", ".versteckt/x"],
)
def test_pfad_tricks_helfen_nicht(host, path):
    r = get_file(host, path=path)
    assert r.status_code in (400, 404)
    assert "geheimer film" not in r.text and "root:" not in r.text


def test_nur_indexierte_dateien_werden_herausgegeben(host):
    (host.data / "Animes" / "nicht-gescannt.mkv").write_bytes(b"neu")
    age(host.data / "Animes" / "nicht-gescannt.mkv")
    assert get_file(host, path="nicht-gescannt.mkv").status_code == 404


def test_datei_nach_dem_scan_geaendert(host):
    target = host.data / "Animes" / "poster.jpg"
    target.write_bytes(b"ganz anderes, laengeres bild")
    r = get_file(host, path="poster.jpg")
    assert r.status_code == 409 and "geändert" in r.text


def test_datei_nach_dem_scan_geloescht(host):
    (host.data / "Animes" / "poster.jpg").unlink()
    assert get_file(host, path="poster.jpg").status_code == 404


def test_ersetzen_durch_symlink_wird_abgelehnt(host, tmp_path):
    secret = tmp_path / "geheim.txt"
    secret.write_bytes(b"x" * len(b"bild"))
    age(secret)
    target = host.data / "Animes" / "poster.jpg"
    target.unlink()
    os.symlink(secret, target)
    assert get_file(host, path="poster.jpg").status_code == 404


def test_ordner_durch_symlink_ersetzt_wird_abgelehnt(host, tmp_path):
    outside = tmp_path / "draussen"
    outside.mkdir()
    (outside / "e01.mkv").write_bytes(CONTENT)
    age(outside / "e01.mkv")
    import shutil

    shutil.rmtree(host.data / "Animes" / "Serie A")
    os.symlink(outside, host.data / "Animes" / "Serie A")
    assert get_file(host).status_code == 404


def test_freigabe_nicht_erreichbar(host):
    (host.data / "Animes").rename(host.data / "Animes-weg")
    assert get_file(host).status_code == 503


def test_client_rolle_hat_keine_download_api(make_client):
    c = make_client("client")
    assert c.get("/api/manifest").status_code == 404
    assert c.get("/api/file", params={"share": 1, "path": "x"}).status_code == 404


def test_download_ist_nur_lesend(host):
    """Es gibt keinen Weg, über die API zu schreiben oder zu löschen."""
    for method in ("post", "put", "delete", "patch"):
        r = getattr(host.api, method)("/api/file", params={"share": host.ids["Animes"], "path": "poster.jpg"})
        assert r.status_code == 405
    assert (host.data / "Animes" / "poster.jpg").exists()
