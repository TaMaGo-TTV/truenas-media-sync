import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import connect
from app.host import clients as cl
from app.host import shares as sh
from tests.conftest import PASSWORD

OLD = time.time() - 3600


@pytest.fixture
def host(make_client, data_dir: Path):
    lib = data_dir / "Animes"
    layout = {
        "Serien/Serie/Season 1/e01.mkv": 100,
        "Serien/Serie/Season 1/e02.mkv": 200,
        "Serien/Serie/Season 2/e01.mkv": 400,
        "Serien/Serie/Extras/trailer.mkv": 50,
        "Serien/Serie/poster.jpg": 10,
        # Ordner, deren Namen mit „Serie“ beginnen, dürfen nicht mitgezählt werden:
        "Serien/Serie 2/x.mkv": 7,
        "Serien/Serie-3/x.mkv": 7,
        "Serien/Serie.4/x.mkv": 7,
        "Serien/Serie0/x.mkv": 7,
        "Serien/Serie1/x.mkv": 7,
        "Serien/Ärger & Ünïcode %_/ü.mkv": 3,
        "Filme/film.mkv": 1000,
        "readme.txt": 5,
    }
    for rel, size in layout.items():
        f = lib / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x" * size)
        os.utime(f, (OLD, OLD))
    admin = make_client("host")
    admin.post("/login", data={"password": PASSWORD})
    admin.post("/shares", data={"name": "Animes", "path": "Animes"})
    admin.post("/shares", data={"name": "Filme", "path": "Filme IRL"})
    (data_dir / "Filme IRL" / "geheim.mkv").write_bytes(b"geheim")
    os.utime(data_dir / "Filme IRL" / "geheim.mkv", (OLD, OLD))
    admin.app.state.indexer.run_once()
    conn = connect(admin.app.state.settings.config_dir)
    ids = {s.name: s.id for s in sh.list_shares(conn)}
    client, token = cl.create_client(conn, "Papa", [ids["Animes"]])
    api = TestClient(admin.app, follow_redirects=False)
    api.headers.update({"Authorization": f"Bearer {token}"})
    return type("H", (), dict(admin=admin, api=api, ids=ids, lib=lib))


def tree(host, path="", **kw):
    return host.api.get("/api/tree", params={"share": host.ids["Animes"], "path": path}, **kw)


def names(entries):
    return [e["name"] for e in entries]


def test_wurzel(host):
    body = tree(host).json()
    assert body["share"]["name"] == "Animes" and body["path"] == ""
    assert names(body["dirs"]) == ["Filme", "Serien"]
    assert names(body["files"]) == ["readme.txt"] and body["files"][0]["size"] == 5
    by = {d["name"]: d for d in body["dirs"]}
    # Serien: 5 in „Serie“ (760 Bytes), je 1 in fünf ähnlich benannten Ordnern (7), 1 im Sonderzeichen-Ordner (3)
    assert (by["Serien"]["files"], by["Serien"]["bytes"]) == (11, 760 + 5 * 7 + 3)
    assert (by["Filme"]["files"], by["Filme"]["bytes"]) == (1, 1000)


def test_zahlen_je_unterordner(host):
    body = tree(host, "Serien/Serie").json()
    by = {d["name"]: d for d in body["dirs"]}
    assert set(by) == {"Extras", "Season 1", "Season 2"}
    assert (by["Season 1"]["files"], by["Season 1"]["bytes"]) == (2, 300)
    assert (by["Season 2"]["files"], by["Season 2"]["bytes"]) == (1, 400)
    assert (by["Extras"]["files"], by["Extras"]["bytes"]) == (1, 50)
    assert names(body["files"]) == ["poster.jpg"] and body["files_total"] == 1


def test_ordner_mit_aehnlichem_namen_werden_nicht_vermischt(host):
    serien = tree(host, "Serien").json()
    by = {d["name"]: d for d in serien["dirs"]}
    assert (by["Serie"]["files"], by["Serie"]["bytes"]) == (5, 100 + 200 + 400 + 50 + 10)
    for other in ("Serie 2", "Serie-3", "Serie.4", "Serie0", "Serie1"):
        assert (by[other]["files"], by[other]["bytes"]) == (1, 7), other
    inner = tree(host, "Serien/Serie").json()
    assert all(d["name"] in {"Extras", "Season 1", "Season 2"} for d in inner["dirs"])


def test_sonderzeichen_und_sortierung(host):
    dirs = names(tree(host, "Serien").json()["dirs"])
    assert "Ärger & Ünïcode %_" in dirs
    assert dirs == sorted(dirs, key=str.casefold)
    body = tree(host, "Serien/Ärger & Ünïcode %_").json()
    assert names(body["files"]) == ["ü.mkv"]


def test_nur_fertige_dateien(host):
    new = host.lib / "Serien" / "Serie" / "neu.mkv"
    new.write_bytes(b"gerade hochgeladen")  # Änderungszeit = jetzt
    host.admin.app.state.indexer.run_once()
    assert "neu.mkv" not in names(tree(host, "Serien/Serie").json()["files"])


@pytest.mark.parametrize("path", ["gibt-es-nicht", "Serien/Serie/Season 9", "Serien/Serie/poster.jpg"])
def test_unbekannter_ordner_oder_datei(host, path):
    assert tree(host, path).status_code == 404


@pytest.mark.parametrize("path", ["../Filme IRL", "/etc", "Serien/../.."])
def test_pfad_tricks(host, path):
    r = tree(host, path)
    assert r.status_code in (400, 404) and "geheim" not in r.text


def test_fremde_freigabe_und_login(host):
    r = host.api.get("/api/tree", params={"share": host.ids["Filme"], "path": ""})
    assert r.status_code == 404 and "geheim" not in r.text
    anon = TestClient(host.admin.app, follow_redirects=False)
    assert anon.get("/api/tree", params={"share": 1}).status_code == 401


def test_viele_dateien_in_einem_ordner(host, monkeypatch):
    from app.host import api

    monkeypatch.setattr(api, "TREE_FILE_LIMIT", 3)
    for i in range(6):
        f = host.lib / "Filme" / f"f{i}.mkv"
        f.write_bytes(b"x")
        os.utime(f, (OLD, OLD))
    host.admin.app.state.indexer.run_once()
    body = tree(host, "Filme").json()
    assert len(body["files"]) == 3 and body["files_total"] == 7
