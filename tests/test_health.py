from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import __version__
from app.config import Settings, load_settings
from app.main import create_app


@pytest.mark.parametrize("role", ["host", "client"])
def test_health_liefert_ok_und_rolle(role, tmp_path: Path):
    settings = Settings(role=role, config_dir=tmp_path, data_dir=tmp_path)
    client = TestClient(create_app(settings))

    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "role": role, "version": __version__}


def test_ungueltige_rolle_wird_abgelehnt(monkeypatch):
    monkeypatch.setenv("ROLE", "irgendwas")
    with pytest.raises(RuntimeError):
        load_settings()


def test_rolle_ohne_beachtung_der_schreibweise(monkeypatch):
    monkeypatch.setenv("ROLE", " Client ")
    assert load_settings().role == "client"
