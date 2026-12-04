import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# app.main baut beim Import eine App und braucht dafür ROLE.
os.environ.setdefault("ROLE", "host")

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402

PASSWORD = "geheimes-passwort"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """Beispiel-Datenordner mit Unterordnern (auch mit Leerzeichen)."""
    root = tmp_path / "data"
    (root / "Animes" / "Serie A").mkdir(parents=True)
    (root / "Filme IRL").mkdir()
    (root / ".versteckt").mkdir()
    (root / "datei.txt").write_text("keine Ordner")
    return root


@pytest.fixture
def make_client(tmp_path: Path, data_dir: Path):
    """Baut eine App mit eigenem /config. Gleiches config_dir = gleiche Datenbank."""

    def _make(role: str = "host", password: str | None = PASSWORD, config: Path | None = None):
        settings = Settings(
            role=role,
            config_dir=config or tmp_path / "config",
            data_dir=data_dir,
            admin_password=password,
        )
        return TestClient(create_app(settings), follow_redirects=False)

    return _make


@pytest.fixture
def client(make_client):
    return make_client("host")


@pytest.fixture
def logged_in(make_client):
    c = make_client("host")
    assert c.post("/login", data={"password": PASSWORD}).status_code == 303
    return c


# --- Indexer-Tests: Datenordner mit zwei Freigaben ---
from app.db import connect  # noqa: E402
from app.host import shares as sh  # noqa: E402
from app.host.indexer import Indexer  # noqa: E402


@pytest.fixture
def lib(tmp_path: Path):
    """Datenordner mit zwei Freigaben und ein paar Dateien."""
    data = tmp_path / "data"
    (data / "Animes" / "Serie A").mkdir(parents=True)
    (data / "Filme").mkdir()
    (data / "Animes" / "Serie A" / "e01.mkv").write_bytes(b"episode eins")
    (data / "Animes" / "Serie A" / "e02.mkv").write_bytes(b"episode zwei!")
    (data / "Animes" / "poster.jpg").write_bytes(b"bild")
    (data / "Filme" / "film.mkv").write_bytes(b"ein film")
    return data


@pytest.fixture
def setup(tmp_path: Path, lib: Path):
    config = tmp_path / "config"
    conn = connect(config)
    sh.add_share(conn, lib, "Animes", "Animes")
    sh.add_share(conn, lib, "Filme", "Filme")
    conn.close()

    def make(**kwargs) -> Indexer:
        return Indexer(config, lib, **kwargs)

    return config, lib, make
