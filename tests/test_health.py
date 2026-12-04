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


def test_health_braucht_keinen_login(make_client):
    assert make_client("host").get("/api/health").status_code == 200


def test_ungueltige_rolle_wird_abgelehnt(monkeypatch):
    monkeypatch.setenv("ROLE", "irgendwas")
    with pytest.raises(RuntimeError):
        load_settings()


def test_rolle_ohne_beachtung_der_schreibweise(monkeypatch):
    monkeypatch.setenv("ROLE", " Client ")
    assert load_settings().role == "client"


def test_passwort_und_schluessel_aus_der_umgebung(monkeypatch):
    monkeypatch.setenv("ROLE", "host")
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("SECRET_KEY", "key")
    s = load_settings()
    assert (s.admin_password, s.secret_key) == ("pw", "key")


def test_leeres_passwort_zaehlt_als_nicht_gesetzt(monkeypatch):
    monkeypatch.setenv("ROLE", "host")
    monkeypatch.setenv("ADMIN_PASSWORD", "")
    assert load_settings().admin_password is None
