import httpx
import pytest

from app.client import plan, rules, selection
from app.client.connection import Connection
from app.client.hostapi import HostClient, HostError
from app.client.rules import Filter, RuleError, matches
from app.db import connect
from app.host.shares import ShareError


@pytest.fixture
def db(tmp_path):
    c = connect(tmp_path / "cfg")
    yield c
    c.close()


# --- Muster ------------------------------------------------------------------------

@pytest.mark.parametrize(
    "pattern,path,expected",
    [
        # Ohne „/“: Name der Datei oder eines Ordners im Pfad
        ("*.mkv", "Serie/Season 1/e01.mkv", True),
        ("*.mkv", "Serie/Season 1/E01.MKV", True),
        ("*.mkv", "Serie/e01.mp4", False),
        ("Extras", "Serie/Extras/x.mkv", True),
        ("Extras", "Extras/x.mkv", True),
        ("Extras", "Serie/Extrasx/y.mkv", False),
        ("Extras", "Serie/Mehr Extras/y.mkv", False),
        ("*sample*", "Serie/Sample/x.mkv", True),
        ("*sample*", "Serie/x-sample.mkv", True),
        ("e0?.mkv", "S/e01.mkv", True),
        ("e0?.mkv", "S/e010.mkv", False),
        # Mit „/“: ganzer Pfad ab der Freigabe
        ("*/Extras/*", "Serie/Season 1/Extras/x.mkv", True),
        ("*/Extras/*", "Extras/x.mkv", True),
        ("*/Extras/*", "Serie/Extrasx/x.mkv", False),
        ("Extras/*", "Extras/x.mkv", True),
        ("Extras/*", "Serie/Extras/x.mkv", False),
        ("/Extras/*", "Extras/x.mkv", True),
        ("/Extras/*", "Serie/Extras/x.mkv", False),
        ("Serien/*/Extras/*", "Serien/A/Extras/b.mkv", True),
        ("Serien/*/Extras/*", "Filme/A/Extras/b.mkv", False),
        # Eckige Klammern sind Zeichenklassen; ein echtes „[“ schreibt man [[]
        ("*[[]1080p]*", "S/e01 [1080p].mkv", True),
        ("*[[]1080p]*", "S/e01 [720p].mkv", False),
        ("*ä*", "Ärger/x.mkv", True),
    ],
)
def test_muster(pattern, path, expected):
    assert matches(pattern, path) is expected


def test_filter_ohne_regeln_nimmt_alles():
    assert Filter().check("a/b.mkv", 10**12)[0] is True


def test_ausschliessen_gewinnt_immer():
    f = Filter(includes=("*.mkv",), excludes=("*/Extras/*",))
    assert f.check("Serie/e01.mkv", 1)[0] is True
    ok, kind, message = f.check("Serie/Extras/e01.mkv", 1)
    assert (ok, kind) == (False, "exclude") and "*/Extras/*" in message


def test_einschliessen_verlangt_einen_treffer():
    f = Filter(includes=("*.mkv", "*.srt"))
    assert f.check("a/b.mkv", 1)[0] and f.check("a/b.SRT", 1)[0]
    assert f.check("a/b.jpg", 1)[:2] == (False, "include")


def test_dateitypen_und_groesse():
    f = Filter(types=("mkv", "srt"), max_size=1000)
    assert f.check("a/b.MKV", 1000)[0] is True
    assert f.check("a/b.mp4", 1)[:2] == (False, "type")
    assert f.check("a/ohne-endung", 1)[:2] == (False, "type")
    assert f.check("a/b.mkv", 1001)[:2] == (False, "size")
    assert f.check("a.b/datei", 1)[:2] == (False, "type")  # Punkt im Ordnernamen zählt nicht


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("mkv", ["mkv"]), ("MKV, .mp4;srt\nass", ["mkv", "mp4", "srt", "ass"]),
        ("  ", []), (None, []), ("mkv mkv MKV", ["mkv"]),
    ],
)
def test_dateitypen_lesen(raw, expected):
    assert rules.parse_types(raw) == expected


@pytest.mark.parametrize("raw", ["mkv/", "*.mkv", "a" * 21, ",".join(f"t{i}" for i in range(51))])
def test_ungueltige_dateitypen(raw):
    with pytest.raises(RuleError):
        rules.parse_types(raw)


@pytest.mark.parametrize("raw,expected", [("", None), (None, None), ("1", 1024**3), ("2,5", int(2.5 * 1024**3)), ("0.5", 1024**3 // 2)])
def test_maximale_groesse_lesen(raw, expected):
    assert rules.parse_max_size_gb(raw) == expected


@pytest.mark.parametrize("raw", ["abc", "0", "-1", "1e9"])
def test_ungueltige_groesse(raw):
    with pytest.raises(RuleError):
        rules.parse_max_size_gb(raw)


# --- Regeln speichern -------------------------------------------------------------------

def test_regeln_speichern_und_loeschen(db):
    a = rules.add_rule(db, "exclude", "  */Extras/*  ")
    rules.add_rule(db, "include", "*.mkv")
    assert [(r.kind, r.pattern) for r in rules.list_rules(db)] == [("include", "*.mkv"), ("exclude", "*/Extras/*")]
    assert a.kind_label == "Ausschließen"
    assert rules.delete_rule(db, a.id) is True and rules.delete_rule(db, a.id) is False
    assert [r.pattern for r in rules.list_rules(db)] == ["*.mkv"]


def test_backslash_wird_zu_schraegstrich(db):
    assert rules.add_rule(db, "exclude", "Serien\\Extras\\*").pattern == "Serien/Extras/*"


@pytest.mark.parametrize("kind,pattern", [("egal", "*.mkv"), ("include", ""), ("include", "   "), ("include", "x" * 201), ("include", "a\nb")])
def test_ungueltige_regeln(db, kind, pattern):
    with pytest.raises(RuleError):
        rules.add_rule(db, kind, pattern)


def test_doppelte_regel(db):
    rules.add_rule(db, "exclude", "*.nfo")
    with pytest.raises(RuleError, match="schon"):
        rules.add_rule(db, "exclude", "*.NFO")
    rules.add_rule(db, "include", "*.nfo")  # andere Art ist erlaubt


def test_grenzen_speichern_und_aktuellen_filter_bauen(db):
    rules.add_rule(db, "include", "*.mkv")
    rules.add_rule(db, "exclude", "Extras")
    rules.save_limits(db, "MKV, srt", "2,5")
    f = rules.current_filter(db)
    assert f == Filter(includes=("*.mkv",), excludes=("Extras",), types=("mkv", "srt"), max_size=int(2.5 * 1024**3))
    rules.save_limits(db, "", "")  # leer = keine Beschränkung
    assert rules.current_filter(db).types == () and rules.current_filter(db).max_size is None
    with pytest.raises(RuleError):
        rules.save_limits(db, "mkv", "viel")
    assert rules.get_types(db) == []  # nichts halb gespeichert


# --- Auswahl ----------------------------------------------------------------------

def sel(db):
    return [(s.share_id, s.path) for s in selection.list_selections(db)]


def test_an_und_abwaehlen(db):
    assert selection.toggle(db, 1, "Animes", "Serien/A") == "added"
    assert sel(db) == [(1, "Serien/A")]
    assert selection.toggle(db, 1, "Animes", "Serien/A") == "removed"
    assert sel(db) == []


def test_uebergeordneter_ordner_ersetzt_die_darunter(db):
    selection.toggle(db, 1, "Animes", "Serien/A/Season 1")
    selection.toggle(db, 1, "Animes", "Serien/B")
    selection.toggle(db, 2, "Filme", "Serien/A")  # andere Freigabe, bleibt
    assert selection.toggle(db, 1, "Animes", "Serien/A") == "added"
    assert sorted(sel(db)) == [(1, "Serien/A"), (1, "Serien/B"), (2, "Serien/A")]
    assert selection.toggle(db, 1, "Animes", "") == "added"  # ganze Freigabe
    assert sorted(sel(db)) == [(1, ""), (2, "Serien/A")]


def test_untergeordneter_ordner_ist_schon_gewaehlt(db):
    selection.toggle(db, 1, "Animes", "Serien/A")
    assert selection.toggle(db, 1, "Animes", "Serien/A/Season 1") == "inherited"
    assert sel(db) == [(1, "Serien/A")]  # nichts geändert


def test_zustaende(db):
    selection.toggle(db, 1, "Animes", "Serien/A/Season 1")
    selection.toggle(db, 1, "Animes", "Filme")
    s = selection.list_selections(db)
    st = lambda share, path: selection.state_for(s, share, path)  # noqa: E731
    assert st(1, "Serien/A/Season 1") == "selected"
    assert st(1, "Serien/A/Season 1/Extras") == "inherited"
    assert st(1, "Serien/A") == "partial" and st(1, "Serien") == "partial" and st(1, "") == "partial"
    assert st(1, "Serien/B") == "none"
    assert st(1, "Filme 2") == "none" and st(1, "Filme/x") == "inherited"  # Namensanfang ist kein Ordner
    assert st(2, "Filme") == "none"  # andere Freigabe


def test_covers_und_ordnergrenzen():
    s = [selection.Selection(1, 1, "A", "Serie")]
    assert selection.covers(s, 1, "Serie/e01.mkv") and selection.covers(s, 1, "Serie")
    assert not selection.covers(s, 1, "Serie 2/e01.mkv") and not selection.covers(s, 1, "Serie2/e01.mkv")
    assert not selection.covers(s, 2, "Serie/e01.mkv")
    whole = [selection.Selection(1, 1, "A", "")]
    assert selection.covers(whole, 1, "egal/was.mkv")


def test_auswahl_entfernen_und_beschriftung(db):
    selection.toggle(db, 1, "Animes", "Serien/A")
    selection.toggle(db, 1, "Animes", "")  # ersetzt die erste
    s = selection.list_selections(db)
    assert s[0].label == "Animes"
    assert selection.remove(db, s[0].id) is True and selection.remove(db, s[0].id) is False


def test_pfad_tricks_bei_der_auswahl(db):
    with pytest.raises(ShareError):
        selection.toggle(db, 1, "Animes", "../etc")
    with pytest.raises(ShareError):
        selection.toggle(db, 1, "Animes", "/etc")
    assert selection.toggle(db, 1, "", "A") == "added"
    assert selection.list_selections(db)[0].share_name == "Freigabe 1"


# --- Zugriff auf den Host und Vorschau ----------------------------------------------------

def make_host(files_by_share, names=None, calls=None):
    """Attrappe des Hosts mit seitenweiser Dateiliste."""
    names = names or {sid: f"Freigabe {sid}" for sid in files_by_share}

    def respond(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(request.url))
        assert request.headers["authorization"] == "Bearer tms_x"
        if request.url.path == "/api/manifest" and "share" not in request.url.params:
            return httpx.Response(200, json={"shares": [{"id": i, "name": n} for i, n in names.items()]})
        if request.url.path == "/api/manifest":
            sid = int(request.url.params["share"])
            if sid not in files_by_share:
                return httpx.Response(404, json={"detail": "x"})
            after, limit = int(request.url.params.get("after", 0)), int(request.url.params["limit"])
            files = [f for f in files_by_share[sid] if f["id"] > after]
            page = files[:limit]
            more = len(files) > limit
            return httpx.Response(200, json={"files": page, "next": page[-1]["id"] if more else None})
        return httpx.Response(404, json={"detail": "x"})

    return httpx.MockTransport(respond)


CONN = Connection(1, "http://host:8088", "tms_x", "", None, None, None)


def files(*items):
    return [{"id": i + 1, "path": p, "size": s, "mtime_ns": 0, "hash": "h"} for i, (p, s) in enumerate(items)]


def test_dateiliste_wird_seitenweise_geholt():
    calls = []
    data = files(*[(f"a/{i}.mkv", 1) for i in range(7)])
    with HostClient(CONN, make_host({1: data}, calls=calls)) as host:
        got = list(host.iter_files(1, page=3))
    assert [f["path"] for f in got] == [f["path"] for f in data]
    assert sum("share=1" in c for c in calls) == 3  # 3 + 3 + 1


@pytest.mark.parametrize(
    "status,message",
    [(401, "lehnt den Token ab"), (404, "Nicht gefunden"), (429, "Zu viele"), (500, "unerwartet")],
)
def test_host_fehler(status, message):
    transport = httpx.MockTransport(lambda r: httpx.Response(status, json={"detail": "x"}))
    with HostClient(CONN, transport) as host, pytest.raises(HostError, match=message):
        host.manifest()


def test_host_nicht_erreichbar_und_kaputte_antwort():
    def boom(request):
        raise httpx.ConnectError("[Errno 111] Connection refused")

    with HostClient(CONN, httpx.MockTransport(boom)) as host, pytest.raises(HostError, match="abgelehnt"):
        host.manifest()
    bad = httpx.MockTransport(lambda r: httpx.Response(200, text="<html>"))
    with HostClient(CONN, bad) as host, pytest.raises(HostError, match="keine gültige"):
        host.manifest()
    lst = httpx.MockTransport(lambda r: httpx.Response(200, json=[1, 2]))
    with HostClient(CONN, lst) as host, pytest.raises(HostError, match="keine gültige"):
        host.manifest()


def test_vorschau():
    data = files(
        ("Serie/Season 1/e01.mkv", 100),
        ("Serie/Season 1/e02.mkv", 200),
        ("Serie/Season 1/e01.nfo", 1),
        ("Serie/Extras/trailer.mkv", 50),
        ("Serie/riesig.mkv", 10_000),
        ("Serie 2/e01.mkv", 999),  # nicht ausgewählt (ähnlicher Name)
        ("Anderes/x.mkv", 5),  # nicht ausgewählt
    )
    s = [selection.Selection(1, 1, "Animes", "Serie")]
    f = Filter(excludes=("Extras",), types=("mkv",), max_size=1000)
    with HostClient(CONN, make_host({1: data}, names={1: "Animes"})) as host:
        result = plan.build_preview(host, s, f)

    share = result.shares[0]
    assert share.name == "Animes" and not share.missing
    assert (share.in_selection_files, share.in_selection_bytes) == (5, 100 + 200 + 1 + 50 + 10_000)
    assert (share.accepted_files, share.accepted_bytes) == (2, 300)
    assert share.excluded == {"type": 1, "exclude": 1, "size": 1}
    assert {e["path"] for e in share.examples} == {"Serie/Season 1/e01.nfo", "Serie/Extras/trailer.mkv", "Serie/riesig.mkv"}
    assert (result.accepted_files, result.excluded_files, result.accepted_bytes) == (2, 3, 300)


def test_vorschau_begrenzt_beispiele_je_grund():
    data = files(*[(f"S/x{i}.nfo", 1) for i in range(20)])
    s = [selection.Selection(1, 1, "A", "")]
    with HostClient(CONN, make_host({1: data}, names={1: "A"})) as host:
        share = plan.build_preview(host, s, Filter(excludes=("*.nfo",))).shares[0]
    assert share.excluded == {"exclude": 20} and len(share.examples) == plan.EXAMPLES_PER_REASON


def test_vorschau_mehrere_auswahlen_und_freigaben():
    a = files(("A/x.mkv", 1), ("B/y.mkv", 2), ("C/z.mkv", 4))
    b = files(("q.mkv", 8))
    s = [
        selection.Selection(1, 1, "Animes", "A"),
        selection.Selection(2, 1, "Animes", "B"),
        selection.Selection(3, 2, "Filme", ""),
    ]
    with HostClient(CONN, make_host({1: a, 2: b}, names={1: "Animes", 2: "Filme"})) as host:
        result = plan.build_preview(host, s, Filter())
    assert [(p.name, p.accepted_files, p.accepted_bytes) for p in result.shares] == [("Animes", 2, 3), ("Filme", 1, 8)]


def test_vorschau_freigabe_fehlt_beim_host():
    s = [selection.Selection(1, 9, "Weg", "x")]
    with HostClient(CONN, make_host({1: []}, names={1: "Animes"})) as host:
        result = plan.build_preview(host, s, Filter())
    assert result.shares[0].missing and result.shares[0].name == "Weg" and result.accepted_files == 0
