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


# --- Phase 1b: Ringe, Tabs, scrollbare Aktivität ---
from app import charts  # noqa: E402


def test_ring_laenge_wird_begrenzt():
    assert charts.ring_dash(0) == 0
    assert charts.ring_dash(100) == round(charts.CIRCUMFERENCE, 1)
    assert charts.ring_dash(250) == charts.ring_dash(100)
    assert charts.ring_dash(-5) == 0
    assert charts.ring_dash(50) == round(charts.CIRCUMFERENCE / 2, 1)
    for unsinn in (None, "abc", float("nan")):
        assert charts.ring_dash(unsinn) == 0


def test_donut_teile_summieren_sich_zum_ganzen_kreis():
    parts = charts.donut_segments([("Animes", 5.8), ("Filme", 8.4)])
    assert [p["name"] for p in parts] == ["Filme", "Animes"]
    assert sum(p["dash"] for p in parts) == pytest.approx(charts.CIRCUMFERENCE, abs=0.2)
    assert parts[0]["offset"] == 0 and parts[1]["offset"] == -parts[0]["dash"]
    assert sum(p["percent"] for p in parts) in (99, 100, 101)


def test_donut_fasst_ab_dem_fuenften_teil_zusammen():
    parts = charts.donut_segments([(f"F{i}", 10 + i) for i in range(7)])
    assert len(parts) == 4 and parts[-1]["name"] == "Weitere" and parts[-1]["color"] == charts.OTHER_COLOR
    assert sum(p["dash"] for p in parts) == pytest.approx(charts.CIRCUMFERENCE, abs=0.5)


def test_donut_ohne_daten_und_leere_teile():
    assert charts.donut_segments([]) == []
    assert charts.donut_segments([("A", 0), ("B", 0)]) == []
    assert [p["name"] for p in charts.donut_segments([("A", 0), ("B", 3)])] == ["B"]


def test_host_dashboard_zeigt_ringe(logged_in):
    from app.db import connect
    from app.host import shares as sh
    config = logged_in.app.state.settings.config_dir
    conn = connect(config)
    sh.add_share(conn, logged_in.app.state.settings.data_dir, "Animes", "Animes")
    conn.close()
    page = logged_in.get("/").text
    assert "Speicher je Freigabe" in page and 'class="rw"' in page
    assert "stroke-dasharray" not in page  # bei 0 % wird kein Bogen gezeichnet (sonst bliebe ein Punkt)


def test_host_dashboard_ohne_freigaben_bricht_nicht(logged_in):
    page = logged_in.get("/")
    assert page.status_code == 200 and "Noch nichts gescannt" in page.text


def test_einstellungen_haben_tabs(logged_in, make_client):
    page = logged_in.get("/settings").text
    for tab in ("tab-band", "tab-fritz", "tab-meld", "tab-dar"):
        assert f'id="{tab}"' in page, tab
    assert "/static/tabs.js" in page
    c = make_client("client")
    c.post("/login", data={"password": PASSWORD})
    cp = c.get("/settings").text
    for tab in ("tab-verb", "tab-sync", "tab-meld", "tab-dar"):
        assert f'id="{tab}"' in cp, tab
    assert 'id="geloescht"' in cp and 'id="benachrichtigungen"' in page


def test_tabs_skript_ist_da(client):
    r = client.get("/static/tabs.js")
    assert r.status_code == 200 and "tabpane" in r.text and "hashchange" in r.text


def test_aktivitaet_scrollbox_und_scans_vor_zugriffen(logged_in):
    page = logged_in.get("/activity").text
    assert page.index("<h2>Scans</h2>") < page.index("<h2>Zugriffe</h2>")
    assert logged_in.get("/api/me", headers={"Authorization": "Bearer falsch"}).status_code == 401
    page = logged_in.get("/activity").text
    assert 'class="scrollbox"' in page and "Abgewiesen" in page or "abgewiesen" in page.lower()
    assert "scrollbox" in (Path(__file__).parent.parent / "app" / "templates" / "host" / "activity.html").read_text()


def test_ring_zeichnet_bogen_nur_ueber_null():
    from app.web import templates
    macro = templates.env.get_template("_charts.html").module
    assert "stroke-dasharray" not in str(macro.ring(0, "0 %", "fertig", "leer"))
    voll = str(macro.ring(50, "50 %", "fertig", "halb"))
    assert f'stroke-dasharray="{charts.ring_dash(50)} 251.4"' in voll and "50 %" in voll


def test_umschalter_kehrt_zum_zuletzt_gewaehlten_dunklen_schema_zurueck(tmp_path):
    """Echter Browser-Ablauf: OLED wählen, mit Hell/Dunkel hin und her schalten -> wieder OLED (nicht Mitternacht)."""
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node nicht vorhanden")
    script = tmp_path / "t.js"
    script.write_text(
        """
const fs = require('fs');
const store = {}; let attr = {}; const handlers = {}; const picks = [];
global.localStorage = { getItem: k => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); } };
const toggle = { addEventListener: (e, f) => { handlers.toggle = f; } };
global.document = {
  documentElement: { setAttribute: (k, v) => { attr[k] = v; }, getAttribute: k => attr[k] },
  querySelector: () => null, querySelectorAll: () => [], getElementById: id => id === 'theme-toggle' ? toggle : null,
  addEventListener: (e, f) => { if (e === 'DOMContentLoaded') handlers.ready = f; }
};
eval(fs.readFileSync(process.argv[2], 'utf8'));
handlers.ready();
const out = [];
store.theme = 'oled'; attr['data-theme'] = 'oled';  // wie nach dem Update: nur „theme“ gespeichert
handlers.toggle(); out.push(attr['data-theme']);   // -> light
handlers.toggle(); out.push(attr['data-theme']);   // -> oled
console.log(out.join(','));
"""
    )
    result = subprocess.run([node, str(script), str(STATIC / "theme.js")], capture_output=True, text=True, timeout=20)
    assert result.stdout.strip() == "light,oled", result.stderr
