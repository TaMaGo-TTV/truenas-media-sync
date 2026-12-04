"""Standort-Bindung: ein Token gilt nur von den erlaubten Adressen."""

import os
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import __version__
from app.client import connection as cm
from app.client.hostapi import HostClient, HostError
from app.config import Settings
from app.db import connect
from app.host import clients as cl
from app.host import locations as loc
from app.host import shares as sh
from app.host.locations import LocationError
from app.main import create_app
from tests.conftest import PASSWORD

CLIENT_SITE = "203.0.113.9"
OTHER = "198.51.100.7"


@pytest.fixture(autouse=True)
def _fresh_dns_cache():
    loc.clear_cache()
    yield
    loc.clear_cache()


@pytest.fixture
def host(tmp_path):
    data = tmp_path / "data"
    f = data / "Animes" / "Serie" / "e01.mkv"
    f.parent.mkdir(parents=True)
    f.write_bytes(bytes(range(256)) * 40)
    os.utime(f, (time.time() - 3600,) * 2)
    settings = Settings(role="host", config_dir=tmp_path / "cfg", data_dir=data, admin_password=PASSWORD,
                        watch_changes=False, scan_interval_hours=0)
    app = create_app(settings)
    conn = connect(settings.config_dir)
    share = sh.add_share(conn, data, "Animes", "Animes")
    client, token = cl.create_client(conn, "Papa", [share.id])
    app.state.indexer.run_once()
    api = TestClient(app, follow_redirects=False)
    admin = TestClient(app, follow_redirects=False)
    assert admin.post("/login", data={"password": PASSWORD}).status_code == 303
    return type("H", (), dict(app=app, api=api, admin=admin, conn=conn, token=token, client=client, share=share.id))


def call(host, ip, path="/api/me", token=None, **kw):
    headers = {"Authorization": f"Bearer {token or host.token}", "X-Forwarded-For": ip, "X-Forwarded-Proto": "https"}
    return host.api.get(path, headers=headers, **kw)


# --- Einträge prüfen -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("203.0.113.7", "203.0.113.7"),
    ("  203.0.113.7 ", "203.0.113.7"),
    ("::ffff:203.0.113.7", "203.0.113.7"),
    ("2001:DB8::1", "2001:db8::1"),
    ("203.0.113.77/24", "203.0.113.0/24"),
    ("2001:db8:1:2::/64", "2001:db8:1:2::/64"),
    ("Mein-Client.Example.org", "mein-client.example.org"),
    ("bücher.example.org", "xn--bcher-kva.example.org"),
])
def test_eintraege_werden_vereinheitlicht(text, expected):
    assert loc.normalize_entry(text) == expected


@pytest.mark.parametrize("text", [
    "", "   ", "0.0.0.0", "::", "224.0.0.1",
    "0.0.0.0/0", "10.0.0.0/8", "::/0", "2001:db8::/16",  # zu groß: wäre „alle“
    "203.0.113.0/33", "203.0.113.x/24",
    "https://example.org", "example.org:8443", "example.org/pfad", "localhost", "-x.example.org", "a b.example.org",
    "999.1.1.1",
])
def test_ungueltige_eintraege(text):
    with pytest.raises(LocationError):
        loc.normalize_entry(text)


def test_netz_mindestgroesse_ist_erlaubt():
    assert loc.normalize_entry("203.0.0.0/16") == "203.0.0.0/16"
    assert loc.normalize_entry("2001:db8::/32") == "2001:db8::/32"


# --- Abgleich ---------------------------------------------------------------------------------------------------

def test_ohne_eintraege_ist_alles_erlaubt():
    assert loc.is_allowed([], "unbekannt (Proxy ohne X-Forwarded-For)")


@pytest.mark.parametrize("entries,ip,expected", [
    (["203.0.113.9"], "203.0.113.9", True),
    (["203.0.113.9"], "203.0.113.10", False),
    (["203.0.113.0/24"], "203.0.113.200", True),
    (["203.0.113.0/24"], "203.0.114.1", False),
    (["2001:db8:1:2::/64"], "2001:db8:1:2:abcd::1", True),
    (["2001:db8:1:2::/64"], "2001:db8:1:3::1", False),
    (["203.0.113.9"], "::ffff:203.0.113.9", True),   # IPv4 in IPv6-Schreibweise
    (["203.0.113.0/24"], "2001:db8::1", False),     # andere Adressfamilie
    (["203.0.113.9"], "unbekannt (Proxy ohne X-Forwarded-For)", False),
    (["203.0.113.9"], "", False),
    (["203.0.113.9"], "203.0.113.9, 1.2.3.4", False),
])
def test_abgleich(entries, ip, expected):
    assert loc.is_allowed(entries, ip) is expected


def fake_dns(monkeypatch, table):
    calls = []

    def lookup(name):
        calls.append(name)
        if name not in table:
            raise OSError("nicht gefunden")
        return frozenset(loc.netutil.parse_address(a) for a in table[name])

    monkeypatch.setattr(loc, "_lookup", lookup)
    return calls


def test_name_wird_aufgeloest(monkeypatch):
    fake_dns(monkeypatch, {"papa.example.org": [CLIENT_SITE, "2001:db8::5"]})
    assert loc.is_allowed(["papa.example.org"], CLIENT_SITE)
    assert loc.is_allowed(["papa.example.org"], "2001:db8::5")
    assert not loc.is_allowed(["papa.example.org"], OTHER)


def test_unaufloesbarer_name_erlaubt_nichts(monkeypatch):
    fake_dns(monkeypatch, {})
    assert not loc.is_allowed(["weg.example.org"], CLIENT_SITE)


def test_aufloesung_wird_kurz_zwischengespeichert(monkeypatch):
    calls = fake_dns(monkeypatch, {"papa.example.org": [CLIENT_SITE]})
    for _ in range(5):
        assert loc.is_allowed(["papa.example.org"], CLIENT_SITE)
    assert calls == ["papa.example.org"]


def test_adresse_im_eintrag_braucht_keine_namensabfrage(monkeypatch):
    calls = fake_dns(monkeypatch, {"papa.example.org": [OTHER]})
    assert loc.is_allowed(["papa.example.org", CLIENT_SITE], CLIENT_SITE)
    assert calls == []


def test_neue_adresse_nach_ablauf_der_zwischenspeicherung(monkeypatch):
    table = {"papa.example.org": [CLIENT_SITE]}
    fake_dns(monkeypatch, table)
    assert loc.is_allowed(["papa.example.org"], CLIENT_SITE)
    table["papa.example.org"] = [OTHER]  # DDNS: neue Adresse
    loc._cache["papa.example.org"] = (time.monotonic() - loc.DNS_TTL - 1, loc._cache["papa.example.org"][1])
    assert loc.is_allowed(["papa.example.org"], OTHER)
    assert not loc.is_allowed(["papa.example.org"], CLIENT_SITE)


def test_ausfall_des_dns_nutzt_die_letzte_antwort_nur_begrenzt(monkeypatch):
    table = {"papa.example.org": [CLIENT_SITE]}
    fake_dns(monkeypatch, table)
    assert loc.is_allowed(["papa.example.org"], CLIENT_SITE)
    del table["papa.example.org"]  # DNS fällt aus
    loc._cache["papa.example.org"] = (time.monotonic() - loc.DNS_TTL - 1, loc._cache["papa.example.org"][1])
    assert loc.is_allowed(["papa.example.org"], CLIENT_SITE)  # kurzer Ausfall: weiter erlaubt
    loc._cache["papa.example.org"] = (time.monotonic() - loc.DNS_STALE - 1, loc._cache["papa.example.org"][1])
    assert not loc.is_allowed(["papa.example.org"], CLIENT_SITE)  # langer Ausfall: nicht mehr


# --- Verwaltung -------------------------------------------------------------------------------------------------

def test_eintraege_verwalten(host):
    c = host.client.id
    assert cl.add_location(host.conn, c, " 203.0.113.0/24 ") == "203.0.113.0/24"
    with pytest.raises(cl.ClientError, match="schon"):
        cl.add_location(host.conn, c, "203.0.113.0/24")
    with pytest.raises(LocationError):
        cl.add_location(host.conn, c, "0.0.0.0/0")
    assert cl.get_client(host.conn, c).location_count == 1
    (row,) = cl.list_locations(host.conn, c)
    assert cl.remove_location(host.conn, c, row["id"]) is True
    assert cl.remove_location(host.conn, c, row["id"]) is False
    assert cl.get_client(host.conn, c).location_count == 0


def test_hoechstzahl_an_eintraegen(host):
    for i in range(loc.MAX_ENTRIES):
        cl.add_location(host.conn, host.client.id, f"203.0.113.{i + 1}")
    with pytest.raises(cl.ClientError, match="Mehr als"):
        cl.add_location(host.conn, host.client.id, "203.0.114.1")


def test_eintrag_eines_anderen_clients_laesst_sich_nicht_entfernen(host):
    other, _ = cl.create_client(host.conn, "Mama")
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    (row,) = cl.list_locations(host.conn, host.client.id)
    assert cl.remove_location(host.conn, other.id, row["id"]) is False
    assert cl.get_client(host.conn, host.client.id).location_count == 1


def test_loeschen_des_clients_entfernt_seine_eintraege(host):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    cl.delete_client(host.conn, host.client.id)
    assert host.conn.execute("SELECT COUNT(*) FROM client_locations").fetchone()[0] == 0


# --- Schnittstelle ------------------------------------------------------------------------------------------------

def test_ohne_bindung_funktioniert_alles_wie_bisher(host):
    assert call(host, OTHER).status_code == 200
    assert call(host, CLIENT_SITE).status_code == 200


def test_mit_bindung_nur_von_der_erlaubten_adresse(host):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    assert call(host, CLIENT_SITE).status_code == 200
    r = call(host, OTHER)
    assert r.status_code == 403 and "Standort" in r.json()["detail"]


@pytest.mark.parametrize("path", ["/api/me", "/api/manifest", "/api/tree?share=1", "/api/speedtest?size=100",
                                  "/api/file?share=1&path=Serie/e01.mkv"])
def test_alle_endpunkte_sind_gebunden(host, path):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    assert call(host, OTHER, path).status_code == 403
    assert call(host, CLIENT_SITE, path).status_code == 200


def test_datei_download_mit_range_von_erlaubter_adresse(host):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    headers = {"Authorization": f"Bearer {host.token}", "X-Forwarded-For": CLIENT_SITE, "Range": "bytes=10-19"}
    r = host.api.get("/api/file", params={"share": host.share, "path": "Serie/e01.mkv"}, headers=headers)
    assert r.status_code == 206 and len(r.content) == 10


def test_gefaelschter_header_hilft_nicht(host):
    """Ein Angreifer schickt die erlaubte Adresse selbst mit; der Proxy hängt die echte hinten an."""
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    r = call(host, f"{CLIENT_SITE}, {OTHER}")
    assert r.status_code == 403
    assert call(host, f"{OTHER}, {CLIENT_SITE}").status_code == 200  # echte Adresse zuletzt


def test_proxy_ohne_adresse_ist_nicht_erlaubt(host):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    r = host.api.get("/api/me", headers={"Authorization": f"Bearer {host.token}", "X-Forwarded-Proto": "https"})
    assert r.status_code == 403


def test_direkte_verbindung_ohne_proxy_zaehlt_mit_ihrer_adresse(host):
    cl.add_location(host.conn, host.client.id, "192.168.178.0/24")
    # TestClient meldet „testclient“ als Adresse: keine Netzwerkadresse, also nicht erlaubt.
    r = host.api.get("/api/me", headers={"Authorization": f"Bearer {host.token}"})
    assert r.status_code == 403


def test_falscher_token_bleibt_401_auch_mit_bindung(host):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    assert call(host, OTHER, token="tms_falsch").status_code == 401


def test_abgewiesene_zaehlen_zur_sperre(host):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    codes = [call(host, OTHER).status_code for _ in range(12)]
    assert codes[:10] == [403] * 10 and codes[10:] == [429, 429]
    assert call(host, CLIENT_SITE).status_code == 200  # die erlaubte Adresse ist nicht betroffen


def test_widerrufener_token_bleibt_widerrufen(host):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    cl.revoke_token(host.conn, host.client.id)
    assert call(host, CLIENT_SITE).status_code == 401


def test_bindung_gilt_nach_neuem_token_weiter(host):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    new = cl.rotate_token(host.conn, host.client.id)
    assert call(host, OTHER, token=new).status_code == 403
    assert call(host, CLIENT_SITE, token=new).status_code == 200


def test_bindung_ueber_namen(host, monkeypatch):
    fake_dns(monkeypatch, {"papa.example.org": [CLIENT_SITE]})
    cl.add_location(host.conn, host.client.id, "papa.example.org")
    assert call(host, CLIENT_SITE).status_code == 200
    assert call(host, OTHER).status_code == 403


def test_zuletzt_gesehene_und_abgewiesene_adresse_werden_gemerkt(host):
    assert call(host, CLIENT_SITE).status_code == 200
    c = cl.get_client(host.conn, host.client.id)
    assert c.last_ip == CLIENT_SITE and c.blocked_ip is None
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    call(host, OTHER)
    c = cl.get_client(host.conn, host.client.id)
    assert c.blocked_ip == OTHER and c.blocked_at and c.last_ip == CLIENT_SITE


def test_abweisung_aktualisiert_nicht_zuletzt_verbunden(host):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    call(host, OTHER)
    assert cl.get_client(host.conn, host.client.id).last_seen_at is None


# --- Oberfläche -------------------------------------------------------------------------------------------------------

def test_seite_zeigt_zustand_und_nimmt_eintraege_an(host):
    page = host.admin.get(f"/clients/{host.client.id}")
    assert page.status_code == 200 and "Keine Einschränkung" in page.text
    r = host.admin.post(f"/clients/{host.client.id}/locations", data={"entry": "203.0.113.0/24"})
    assert r.status_code == 303
    page = host.admin.get(f"/clients/{host.client.id}")
    assert "Nur von diesen Adressen erlaubt" in page.text and "203.0.113.0/24" in page.text
    assert "ist jetzt als Standort erlaubt" in page.text
    assert "Standort gebunden (1)" in host.admin.get("/clients").text


def test_seite_zeigt_fehler_bei_ungueltigem_eintrag(host):
    host.admin.post(f"/clients/{host.client.id}/locations", data={"entry": "0.0.0.0/0"})
    page = host.admin.get(f"/clients/{host.client.id}")
    assert "zu groß" in page.text and cl.get_client(host.conn, host.client.id).location_count == 0


def test_abgewiesene_adresse_mit_knopf_erlauben(host):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    call(host, OTHER)
    page = host.admin.get(f"/clients/{host.client.id}")
    assert f"Diese Adresse erlauben ({OTHER})" in page.text
    host.admin.post(f"/clients/{host.client.id}/locations", data={"entry": OTHER})
    assert call(host, OTHER).status_code == 200
    assert "Diese Adresse erlauben" not in host.admin.get(f"/clients/{host.client.id}").text


def test_zuletzt_gesehene_adresse_als_vorschlag(host):
    call(host, CLIENT_SITE)
    page = host.admin.get(f"/clients/{host.client.id}")
    assert "Nur die zuletzt gesehene Adresse erlauben" in page.text and CLIENT_SITE in page.text


def test_eintrag_entfernen(host):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    (row,) = cl.list_locations(host.conn, host.client.id)
    r = host.admin.post(f"/clients/{host.client.id}/locations/{row['id']}/delete")
    assert r.status_code == 303 and call(host, OTHER).status_code == 200


def test_verwaltung_braucht_anmeldung(host):
    r = host.api.post(f"/clients/{host.client.id}/locations", data={"entry": OTHER})
    assert r.status_code in (303, 401, 403)
    assert cl.get_client(host.conn, host.client.id).location_count == 0


def test_verwaltung_ist_aus_dem_internet_nicht_erreichbar(host):
    r = host.admin.post(f"/clients/{host.client.id}/locations", data={"entry": OTHER},
                        headers={"X-Forwarded-For": CLIENT_SITE})
    assert r.status_code == 404 and cl.get_client(host.conn, host.client.id).location_count == 0


def test_html_im_abgewiesenen_wert_wird_entschaerft(host):
    cl.add_location(host.conn, host.client.id, CLIENT_SITE)
    call(host, "<script>alert(1)</script>")
    page = host.admin.get(f"/clients/{host.client.id}")
    assert "<script>alert(1)</script>" not in page.text and "&lt;script&gt;" in page.text
    assert "Diese Adresse erlauben" not in page.text  # keine echte Adresse, kein Vorschlag


def test_alte_datenbank_wird_ergaenzt(tmp_path):
    import sqlite3
    cfg = tmp_path / "alt"
    cfg.mkdir()
    old = sqlite3.connect(cfg / "app.db")
    old.execute("CREATE TABLE clients (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, "
                "token_hash TEXT NOT NULL UNIQUE, token_hint TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT "
                "(datetime('now')), token_created_at TEXT NOT NULL DEFAULT (datetime('now')), revoked_at TEXT, "
                "last_seen_at TEXT)")
    old.execute("INSERT INTO clients (name, token_hash, token_hint) VALUES ('Alt', 'x', 'abcd')")
    old.commit()
    old.close()
    conn = connect(cfg)
    (c,) = cl.list_clients(conn)
    assert c.name == "Alt" and c.last_ip is None and c.location_count == 0


# --- Client-Seite: verständliche Meldung ---------------------------------------------------------------------------------

def denied_host():
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/health":
            return httpx.Response(200, json={"status": "ok", "role": "host", "version": __version__})
        return httpx.Response(403, json={"detail": "Standort"})
    return httpx.MockTransport(respond)


def test_verbindungstest_erklaert_die_standort_bindung():
    result = cm.run_test("http://host:8088", "tms_x", transport=denied_host())
    assert not result.ok and "Standort-Bindung" in result.message and "Betreiber" in result.message


def test_abfragen_erklaeren_die_standort_bindung():
    http = cm.make_client("http://host:8088", None, denied_host(), timeout=cm.TIMEOUT)
    host = HostClient.__new__(HostClient)
    host._http, host._proxy, host._url = http, None, "http://host:8088"
    with pytest.raises(HostError, match="Standort-Bindung"):
        host._get("/api/manifest")
