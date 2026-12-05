"""Phase 1 der Neugestaltung: App-Icon, Manifest, Service Worker, Farbschemas."""

import json
import re
from pathlib import Path

import pytest

from tests.conftest import PASSWORD

STATIC = Path(__file__).parent.parent / "app" / "static"
THEMES = ["dark", "oled", "wald", "violett", "bernstein", "light"]


def test_manifest_ohne_login_und_gueltig(client):
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/manifest+json")
    data = json.loads(r.text)
    assert data["name"] == "Media Sync" and data["display"] == "standalone"
    assert data["start_url"] == "/" and data["scope"] == "/"
    sizes = {i["sizes"] for i in data["icons"]}
    assert {"192x192", "512x512"} <= sizes
    for icon in data["icons"]:
        assert client.get(icon["src"]).status_code == 200


def test_service_worker_liegt_im_wurzelpfad(client):
    r = client.get("/sw.js")
    assert r.status_code == 200
    assert "javascript" in r.headers["content-type"]
    assert "fetch" in r.text


def test_favicon_wird_ausgeliefert(client):
    r = client.get("/favicon.ico")
    assert r.status_code == 200
    assert r.content[:4] == b"\x00\x00\x01\x00"  # ICO-Kopfzeile


@pytest.mark.parametrize("name,size", [("icon-512.png", 512), ("icon-192.png", 192), ("apple-touch-icon.png", 180), ("favicon-32.png", 32), ("favicon-16.png", 16)])
def test_icons_haben_die_richtige_groesse(name, size):
    data = (STATIC / "icons" / name).read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert int.from_bytes(data[16:20], "big") == size and int.from_bytes(data[20:24], "big") == size


def test_login_und_seiten_verweisen_auf_icon_und_manifest(client, logged_in):
    for page in (client.get("/login"), logged_in.get("/")):
        assert page.status_code == 200
        for needle in ('rel="manifest"', "/static/icons/icon.svg", "apple-touch-icon", 'name="theme-color"', "/static/pwa.js"):
            assert needle in page.text, needle


def test_logo_in_der_seitenleiste(logged_in):
    assert 'class="nav-brand"' in logged_in.get("/").text
    assert "/static/icons/icon-192.png" in logged_in.get("/").text


def test_jedes_farbschema_ist_in_css_und_script_und_auswahl(logged_in):
    css = (STATIC / "app.css").read_text()
    js = (STATIC / "theme.js").read_text()
    page = logged_in.get("/settings").text
    for theme in THEMES:
        assert f'[data-theme="{theme}"]' in css, theme
        assert f'"{theme}"' in js, theme
        assert f'data-theme-pick="{theme}"' in page, theme


def test_farbschema_auswahl_auch_im_client(make_client):
    c = make_client("client")
    assert c.post("/login", data={"password": PASSWORD}).status_code == 303
    page = c.get("/settings").text
    assert all(f'data-theme-pick="{t}"' in page for t in THEMES)


def test_jedes_schema_hat_alle_farbvariablen():
    css = (STATIC / "app.css").read_text()
    need = ["--bg", "--surface", "--surface2", "--border", "--text", "--muted", "--accent", "--accent-text", "--ok", "--run", "--wait", "--error"]
    for theme in THEMES:
        block = re.search(r'\[data-theme="%s"\]\s*\{([^}]*)\}' % theme, css)
        assert block, theme
        for var in need:
            assert var + ":" in block.group(1), (theme, var)


def test_internet_sieht_manifest_nicht(make_client):
    c = make_client("host")
    r = c.get("/manifest.webmanifest", headers={"X-Forwarded-For": "8.8.8.8", "X-Forwarded-Proto": "https"})
    assert r.status_code == 404
