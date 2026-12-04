import threading

import pytest

from app.config import load_settings
from app.db import connect
from app.host import indexer as idx
from app.host import shares as sh
from tests.helpers import by_path, xxh


def fake_devices(indexer, mapping):
    """Tut so, als lägen die Freigaben auf verschiedenen Datenträgern."""
    indexer._device_of = lambda share: mapping.get(share.name, 0)


def hashing_threads(monkeypatch):
    seen = set()
    real = idx.hash_file

    def spy(path, cancelled):
        seen.add(threading.current_thread().name)
        return real(path, cancelled)

    monkeypatch.setattr(idx, "hash_file", spy)
    return seen


def test_verschiedene_datentraeger_arbeiten_gleichzeitig(setup, monkeypatch):
    config, lib, make = setup
    indexer = make()
    fake_devices(indexer, {"Animes": 1, "Filme": 2})

    # Beide Arbeiter müssen gleichzeitig in hash_file sein, sonst läuft die Sperre ab.
    barrier = threading.Barrier(2, timeout=10)
    real = idx.hash_file
    first_call = {}

    def meet(path, cancelled):
        name = threading.current_thread().name
        if name not in first_call:
            first_call[name] = True
            barrier.wait()
        return real(path, cancelled)

    monkeypatch.setattr(idx, "hash_file", meet)
    indexer.run_once()

    assert len(first_call) == 2 and all(n.startswith("hash-") for n in first_call)
    files = by_path(config)
    assert all(r["hash"] for r in files.values()) and len(files) == 4
    assert files["film.mkv"]["hash"] == xxh(b"ein film")
    run = idx.last_run(connect(config))
    assert run["status"] == "ok" and run["hashed"] == 4


def test_gleicher_datentraeger_bleibt_bei_einem_arbeiter(setup, monkeypatch):
    config, lib, make = setup
    indexer = make()
    fake_devices(indexer, {"Animes": 7, "Filme": 7})
    threads = hashing_threads(monkeypatch)
    indexer.run_once()
    assert threads == {threading.current_thread().name}  # kein Extra-Thread
    assert all(r["hash"] for r in by_path(config).values())


def test_ein_arbeiter_erzwingen(setup, monkeypatch):
    config, lib, make = setup
    indexer = make(hash_workers=1)
    fake_devices(indexer, {"Animes": 1, "Filme": 2})
    threads = hashing_threads(monkeypatch)
    indexer.run_once()
    assert len(threads) == 1 and not next(iter(threads)).startswith("hash-")
    assert all(r["hash"] for r in by_path(config).values())


def test_arbeiter_werden_begrenzt(setup, monkeypatch):
    config, lib, make = setup
    (lib / "Dritte").mkdir()
    (lib / "Dritte" / "x.mkv").write_bytes(b"drei")
    conn = connect(config)
    sh.add_share(conn, lib, "Dritte", "Dritte")
    indexer = make(hash_workers=2)
    fake_devices(indexer, {"Animes": 1, "Filme": 2, "Dritte": 3})
    threads = hashing_threads(monkeypatch)
    indexer.run_once()
    assert len(threads) == 2  # 3 Datenträger, aber höchstens 2 Arbeiter
    assert all(r["hash"] for r in by_path(config).values())


def test_unlesbarer_datentraeger_blockiert_die_anderen_nicht(setup):
    config, lib, make = setup
    indexer = make()
    indexer._device_of = lambda share: None if share.name == "Filme" else 1
    indexer.run_once()
    assert all(r["hash"] for r in by_path(config).values())


def test_abbruch_beendet_alle_arbeiter(setup, monkeypatch):
    config, lib, make = setup
    indexer = make()
    fake_devices(indexer, {"Animes": 1, "Filme": 2})
    real = idx.hash_file
    calls = []

    def stop_early(path, cancelled):
        calls.append(path)
        indexer.cancel()
        return real(path, cancelled)

    monkeypatch.setattr(idx, "hash_file", stop_early)
    indexer.run_once()
    assert idx.last_run(connect(config))["status"] == "abgebrochen"
    assert len(calls) <= 2  # jeder Arbeiter höchstens noch die Datei, an der er gerade war
    assert not any(t.name.startswith("hash-") and t.is_alive() for t in threading.enumerate())


def test_fehler_eines_arbeiters_wird_gemeldet(setup, monkeypatch):
    config, lib, make = setup
    indexer = make()
    fake_devices(indexer, {"Animes": 1, "Filme": 2})
    real = idx.hash_file

    def boom(path, cancelled):
        if path.name == "film.mkv":
            raise RuntimeError("kaputt")
        return real(path, cancelled)

    monkeypatch.setattr(idx, "hash_file", boom)
    indexer.run_once()
    run = idx.last_run(connect(config))
    assert run["status"] == "fehler" and "kaputt" in run["error"]
    files = by_path(config)
    assert files["poster.jpg"]["hash"] and files["film.mkv"]["hash"] is None


def test_einstellung_hash_workers(monkeypatch):
    monkeypatch.setenv("ROLE", "host")
    assert load_settings().hash_workers == 0
    monkeypatch.setenv("HASH_WORKERS", "2")
    assert load_settings().hash_workers == 2
    monkeypatch.setenv("HASH_WORKERS", "viele")
    with pytest.raises(RuntimeError):
        load_settings()
