"""Host: Angaben zu Titeln (Poster, Beschreibung, Genres, Altersfreigabe, 18+ und Ecchi) von AniList und TMDB.

Ein Titel ist der oberste Ordner einer Freigabe. Je Freigabe wählt man die Quelle: AniList (Anime, kein Schlüssel nötig)
oder TMDB (Filme und Serien, braucht einen kostenlosen Schlüssel). Nur der Host fragt die Dienste ab; die Clients
bekommen die Angaben vom Host und brauchen keinen Schlüssel.

Sicherheit: Bilder werden nur von den Adressen der beiden Dienste geladen, nur als Bild erkannte Daten gespeichert, und
der TMDB-Schlüssel steht nie in einer Meldung oder Anzeige (nur die letzten 4 Zeichen).
"""

import calendar
import difflib
import hashlib
import html
import json
import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import httpx

from app.db import connect

log = logging.getLogger("mediasync.metadata")

ANILIST_URL = "https://graphql.anilist.co"
TMDB_URL = "https://api.themoviedb.org/3"
TMDB_IMAGE = "https://image.tmdb.org/t/p/w342"
IMAGE_HOSTS = {"s4.anilist.co", "image.tmdb.org"}
SOURCES = ("aus", "anilist", "tmdb")
MIN_SCORE = 0.72
MAX_POSTER = 3 * 1024 * 1024
MAX_OVERVIEW = 1500
RECHECK_OK = 90 * 86400
RECHECK_NONE = 7 * 86400
RECHECK_ERROR = 3600
POSTER_DIR = "posters"
KEY_SETTING = "meta_tmdb_key"
UA = "TrueNAS-Media-Sync"


class MetaError(Exception):
    """Meldung, die man dem Benutzer zeigen darf (nie mit Schlüssel oder Adresse mit Schlüssel)."""


@dataclass
class Candidate:
    source: str
    source_id: str
    kind: str
    title: str
    original: str = ""
    year: int | None = None
    overview: str = ""
    genres: list[str] = field(default_factory=list)
    rating: str = ""
    adult: bool = False
    ecchi: bool = False
    poster_url: str = ""
    names: list[str] = field(default_factory=list)  # alle Namen zum Vergleichen


# --- Namen vergleichen ------------------------------------------------------------------------

def clean_title(folder: str) -> tuple[str, int | None]:
    """„Mondhaus (2019) [1080p]“ -> („Mondhaus“, 2019). Punkte/Unterstriche statt Leerzeichen werden Leerzeichen."""
    text = folder.strip()
    year = None
    m = re.search(r"[\(\[]((?:19|20)\d{2})[\)\]]", text)
    if m:
        year = int(m.group(1))
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text)
    if " " not in text.strip():
        text = text.replace(".", " ").replace("_", " ")
    text = re.sub(r"\s+", " ", text).strip(" -._")
    return text or folder.strip(), year


def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-zäöüß]+", " ", text.casefold()).strip()


PREFIX_SCORE = 0.85
SYNONYM_FACTOR = 0.97


def similarity(a: str, b: str) -> float:
    """0…1. Gleich = 1. Steht der Ordnername am Anfang des Titels („Kaguya-sama“ -> „Kaguya-sama wa …“), zählt das
    fast so viel: Ordner sind oft nur der kurze Name. Sonst die allgemeine Ähnlichkeit."""
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    if len(a) >= 4 and b.startswith(a + " "):
        ratio = max(ratio, PREFIX_SCORE)
    return ratio


def score(candidate: Candidate, title: str, year: int | None) -> float:
    # Hauptnamen zählen voll, Nebennamen (Synonyme) etwas weniger: Sonst gewinnt eine Werbung, die „Kimi no Na wa.“
    # nur als Nebennamen führt, gegen den Film, der so heißt.
    main = max((similarity(title, n) for n in (candidate.title, candidate.original) if n), default=0.0)
    other = max((similarity(title, n) for n in candidate.names if n), default=0.0) * SYNONYM_FACTOR
    best = max(main, other)
    if year and candidate.year and abs(candidate.year - year) <= 1:
        best += 0.08
    return best


def choose(candidates: list[Candidate], title: str, year: int | None) -> Candidate | None:
    # Bei gleicher Punktzahl gewinnt der Treffer, den der Dienst selbst weiter vorne nennt.
    scored = sorted(((round(score(c, title, year), 3), i, c) for i, c in enumerate(candidates)), key=lambda p: (-p[0], p[1]))
    if scored and scored[0][0] >= MIN_SCORE:
        return scored[0][2]
    return None


def strip_html(text: str | None) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text or "", flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:MAX_OVERVIEW]


# --- AniList ---------------------------------------------------------------------------------

_ANI_FIELDS = (
    "id title{romaji english native} format seasonYear genres isAdult description(asHtml:false) "
    "coverImage{large} synonyms"
)


def _ani_candidate(m: dict) -> Candidate:
    t = m.get("title") or {}
    genres = list(m.get("genres") or [])
    names = [n for n in (m.get("synonyms") or []) if isinstance(n, str)][:20]
    name = t.get("english") or t.get("romaji") or t.get("native") or ""
    return Candidate(
        source="anilist", source_id=str(m["id"]), kind="film" if m.get("format") == "MOVIE" else "serie",
        title=name, original=t.get("romaji") or "", year=m.get("seasonYear"),
        overview=strip_html(m.get("description")), genres=genres, adult=bool(m.get("isAdult")),
        ecchi="Ecchi" in genres, poster_url=(m.get("coverImage") or {}).get("large") or "",
        names=[n for n in (t.get("romaji"), t.get("english"), t.get("native")) if n] + names,
    )


class AniList:
    def __init__(self, http: httpx.Client):
        self.http = http

    def _post(self, query: str, variables: dict) -> dict:
        try:
            r = self.http.post(ANILIST_URL, json={"query": query, "variables": variables})
        except httpx.HTTPError:
            raise MetaError("AniList ist nicht erreichbar.") from None
        if r.status_code == 429:
            raise MetaError("AniList bremst gerade (zu viele Anfragen). Es wird später weitergemacht.")
        if r.status_code != 200:
            raise MetaError(f"AniList antwortete unerwartet (HTTP {r.status_code}).")
        try:
            data = r.json()
        except ValueError:
            raise MetaError("AniList antwortete mit etwas, das keine gültige Antwort ist.") from None
        if not isinstance(data, dict) or data.get("errors") and not data.get("data"):
            raise MetaError("AniList hat die Anfrage abgelehnt.")
        return data.get("data") or {}

    def search(self, title: str, year: int | None = None) -> list[Candidate]:
        data = self._post(
            "query($s:String){Page(perPage:8){media(search:$s,type:ANIME,sort:SEARCH_MATCH){" + _ANI_FIELDS + "}}}",
            {"s": title[:200]},
        )
        return [_ani_candidate(m) for m in ((data.get("Page") or {}).get("media") or []) if isinstance(m, dict) and "id" in m]

    def by_id(self, source_id: str) -> Candidate | None:
        if not source_id.isdigit():
            raise MetaError("Eine AniList-ID besteht nur aus Ziffern.")
        data = self._post("query($id:Int){Media(id:$id,type:ANIME){" + _ANI_FIELDS + "}}", {"id": int(source_id)})
        m = data.get("Media")
        return _ani_candidate(m) if isinstance(m, dict) and "id" in m else None


# --- TMDB ------------------------------------------------------------------------------------

def _year(text: str | None) -> int | None:
    m = re.match(r"(\d{4})", text or "")
    return int(m.group(1)) if m else None


class Tmdb:
    def __init__(self, http: httpx.Client, key: str):
        self.http, self.key = http, key.strip()

    def _get(self, path: str, params: dict | None = None) -> dict:
        params = {"language": "de-DE", **(params or {})}
        headers = {}
        if self.key.startswith("eyJ"):  # langer „API Read Access Token“
            headers["Authorization"] = f"Bearer {self.key}"
        else:
            params["api_key"] = self.key
        try:
            r = self.http.get(TMDB_URL + path, params=params, headers=headers)
        except httpx.HTTPError:
            raise MetaError("TMDB ist nicht erreichbar.") from None
        if r.status_code == 401:
            raise MetaError("TMDB lehnt den Schlüssel ab. Bitte in den Einstellungen prüfen.")
        if r.status_code == 429:
            raise MetaError("TMDB bremst gerade (zu viele Anfragen). Es wird später weitergemacht.")
        if r.status_code == 404:
            return {}
        if r.status_code != 200:
            raise MetaError(f"TMDB antwortete unerwartet (HTTP {r.status_code}).")
        try:
            data = r.json()
        except ValueError:
            raise MetaError("TMDB antwortete mit etwas, das keine gültige Antwort ist.") from None
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _candidate(item: dict, media_type: str) -> Candidate:
        movie = media_type == "movie"
        poster = item.get("poster_path") or ""
        return Candidate(
            source="tmdb", source_id=f"{media_type}/{item['id']}", kind="film" if movie else "serie",
            title=(item.get("title") if movie else item.get("name")) or "",
            original=(item.get("original_title") if movie else item.get("original_name")) or "",
            year=_year(item.get("release_date") if movie else item.get("first_air_date")),
            overview=(item.get("overview") or "")[:MAX_OVERVIEW],
            adult=bool(item.get("adult")), poster_url=(TMDB_IMAGE + poster) if poster.startswith("/") else "",
        )

    def search(self, title: str, year: int | None = None) -> list[Candidate]:
        data = self._get("/search/multi", {"query": title[:200], "include_adult": "true"})
        out = []
        for item in data.get("results") or []:
            if isinstance(item, dict) and item.get("media_type") in ("movie", "tv") and "id" in item:
                out.append(self._candidate(item, item["media_type"]))
        return out[:10]

    def details(self, c: Candidate) -> Candidate:
        """Ergänzt Genres und Altersfreigabe (zweite Abfrage, nur für den gewählten Treffer)."""
        kind, _, ident = c.source_id.partition("/")
        extra = "release_dates" if kind == "movie" else "content_ratings"
        data = self._get(f"/{kind}/{ident}", {"append_to_response": extra})
        if not data:
            return c
        c.genres = [g["name"] for g in data.get("genres") or [] if isinstance(g, dict) and g.get("name")]
        c.adult = c.adult or bool(data.get("adult"))
        certs: dict[str, str] = {}
        if kind == "movie":
            for entry in (data.get("release_dates") or {}).get("results") or []:
                for rel in entry.get("release_dates") or []:
                    if rel.get("certification"):
                        certs.setdefault(entry.get("iso_3166_1", ""), rel["certification"])
        else:
            for entry in (data.get("content_ratings") or {}).get("results") or []:
                if entry.get("rating"):
                    certs.setdefault(entry.get("iso_3166_1", ""), entry["rating"])
        if certs.get("DE"):
            c.rating = f"FSK {certs['DE']}" if certs["DE"].isdigit() else certs["DE"]
        elif certs.get("US"):
            c.rating = certs["US"]
        if certs.get("DE") == "18" or certs.get("US") == "NC-17":
            c.adult = True
        return c

    def by_id(self, source_id: str) -> Candidate | None:
        kind, _, ident = source_id.replace(":", "/").partition("/")
        if kind not in ("movie", "tv") or not ident.isdigit():
            raise MetaError("Eine TMDB-Angabe sieht so aus: tv/1399 oder movie/603.")
        data = self._get(f"/{kind}/{ident}")
        return self.details(self._candidate(data, kind)) if data and "id" in data else None


# --- Speicher (Einstellungen und Titel) ------------------------------------------------------------

def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM host_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    if value == "":
        conn.execute("DELETE FROM host_settings WHERE key = ?", (key,))
    else:
        conn.execute(
            "INSERT INTO host_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
    conn.commit()


def get_source(conn: sqlite3.Connection, share_id: int) -> str:
    value = get_setting(conn, f"meta_source_{share_id}", "aus")
    return value if value in SOURCES else "aus"


def set_source(conn: sqlite3.Connection, share_id: int, source: str) -> None:
    if source not in SOURCES:
        raise MetaError("Unbekannte Quelle.")
    set_setting(conn, f"meta_source_{share_id}", source if source != "aus" else "")


def get_key(conn: sqlite3.Connection) -> str:
    return get_setting(conn, KEY_SETTING)


def key_hint(key: str) -> str:
    return key[-4:] if key else ""


def valid_key(key: str) -> bool:
    return 8 <= len(key) <= 2000 and re.fullmatch(r"[A-Za-z0-9._\-]+", key) is not None


def save(conn: sqlite3.Connection, share_id: int, folder: str, cand: Candidate | None, poster: str | None,
         *, status: str, manual: bool = False, error: str | None = None) -> None:
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    c = cand or Candidate("", "", "", "")
    conn.execute(
        "INSERT INTO media_titles (share_id, folder, status, manual, source, source_id, kind, title, original_title, year, "
        "overview, genres, rating, adult, ecchi, poster, error, checked_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(share_id, folder) DO UPDATE SET status=excluded.status, manual=excluded.manual, source=excluded.source, "
        "source_id=excluded.source_id, kind=excluded.kind, title=excluded.title, original_title=excluded.original_title, "
        "year=excluded.year, overview=excluded.overview, genres=excluded.genres, rating=excluded.rating, "
        "adult=excluded.adult, ecchi=excluded.ecchi, poster=COALESCE(excluded.poster, media_titles.poster), "
        "error=excluded.error, checked_at=excluded.checked_at",
        (share_id, folder, status, int(manual), c.source or None, c.source_id or None, c.kind or None, c.title or None,
         c.original or None, c.year, c.overview or None, json.dumps(c.genres, ensure_ascii=False),
         c.rating or None, int(c.adult), int(c.ecchi), poster, error, now),
    )
    conn.commit()


def title_folders(conn: sqlite3.Connection, share_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT substr(path, 1, instr(path, '/') - 1) AS folder FROM files "
        "WHERE share_id = ? AND instr(path, '/') > 0 ORDER BY folder COLLATE NOCASE", (share_id,)
    ).fetchall()
    return [r["folder"] for r in rows if r["folder"]]


def _age(checked_at: str) -> float:
    try:
        return time.time() - calendar.timegm(time.strptime(checked_at, "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return 1e12


def needs_check(row: sqlite3.Row | None) -> bool:
    if row is None:
        return True
    if row["manual"]:
        return False
    limit = {"ok": RECHECK_OK, "none": RECHECK_NONE}.get(row["status"], RECHECK_ERROR)
    return _age(row["checked_at"]) >= limit


# --- Poster ---------------------------------------------------------------------------------

def image_type(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def poster_name(share_id: int, folder: str) -> str:
    return f"{share_id}-{hashlib.sha1(folder.encode()).hexdigest()[:16]}.img"


def download_poster(http: httpx.Client, url: str, dest_dir: Path, name: str) -> str | None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in IMAGE_HOSTS:
        return None
    try:
        r = http.get(url)
    except httpx.HTTPError:
        return None
    if r.status_code != 200 or len(r.content) > MAX_POSTER or image_type(r.content) is None:
        return None
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp = dest_dir / (name + ".tmp")
    tmp.write_bytes(r.content)
    tmp.replace(dest_dir / name)
    return name


# --- Der Dienst -------------------------------------------------------------------------------

class MetadataWorker:
    def __init__(self, config_dir: Path, get_transport=lambda: None, pause: float = 0.8):
        self.config_dir = config_dir
        self.get_transport = get_transport
        self.pause = pause
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._status = {"running": False, "done": 0, "total": 0, "current": "", "message": "", "finished_at": ""}

    def status(self) -> dict:
        with self._lock:
            return dict(self._status)

    def _set(self, **kw) -> None:
        with self._lock:
            self._status.update(kw)

    def _http(self) -> httpx.Client:
        return httpx.Client(timeout=15, headers={"User-Agent": UA}, transport=self.get_transport(), follow_redirects=False)

    # -- Hintergrund --
    def start(self, first_delay: float = 60.0, tick: float = 600.0) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def loop():
            if self._stop.wait(first_delay):
                return
            while not self._stop.is_set():
                try:
                    self.run_once()
                except Exception:  # der Dienst darf nie abstürzen
                    log.exception("Metadaten-Abgleich fehlgeschlagen")
                self._wake.wait(tick)
                self._wake.clear()

        self._thread = threading.Thread(target=loop, name="metadata", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(5)

    def trigger(self) -> bool:
        """Jetzt abgleichen (im Hintergrund). False, wenn schon einer läuft."""
        if self.status()["running"]:
            return False
        if self._thread and self._thread.is_alive():
            self._wake.set()
        else:
            threading.Thread(target=self.run_once, kwargs={"force": True}, name="metadata-now", daemon=True).start()
        return True

    # -- Ein Durchlauf --
    def run_once(self, force: bool = False) -> dict:
        with self._lock:
            if self._status["running"]:
                return dict(self._status)
            self._status.update(running=True, done=0, total=0, current="", message="")
        counts = {"ok": 0, "none": 0, "error": 0}
        conn = connect(self.config_dir)
        message = ""
        try:
            work = self._work(conn)
            self._set(total=len(work))
            if not work:
                return self.status()
            key = get_key(conn)
            with self._http() as http:
                providers = {"anilist": AniList(http), "tmdb": Tmdb(http, key) if key else None}
                for done, (share_id, folder, source, row) in enumerate(work, 1):
                    if self._stop.is_set():
                        break
                    self._set(done=done - 1, current=folder)
                    provider = providers.get(source)
                    if provider is None:
                        save(conn, share_id, folder, None, None, status="error", error="Kein TMDB-Schlüssel eingetragen.")
                        counts["error"] += 1
                        continue
                    try:
                        status = self._lookup(conn, http, provider, share_id, folder)
                    except MetaError as exc:
                        save(conn, share_id, folder, None, None, status="error", error=str(exc))
                        counts["error"] += 1
                        message = str(exc)
                        if "bremst" in message or "nicht erreichbar" in message or "Schlüssel" in message:
                            break  # sinnlos, jetzt weiter zu fragen
                        continue
                    counts[status] += 1
                    time.sleep(self.pause)
        finally:
            conn.close()
            self._set(running=False, current="", message=message or self._summary(counts),
                      finished_at=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()))
        return self.status()

    @staticmethod
    def _summary(counts: dict) -> str:
        return f"{counts['ok']} gefunden, {counts['none']} nichts passendes, {counts['error']} Fehler" if sum(counts.values()) else ""

    def _work(self, conn: sqlite3.Connection) -> list[tuple]:
        work = []
        for share in conn.execute("SELECT id FROM shares ORDER BY id").fetchall():
            source = get_source(conn, share["id"])
            if source == "aus":
                continue
            existing = {r["folder"]: r for r in conn.execute("SELECT * FROM media_titles WHERE share_id = ?", (share["id"],))}
            for folder in title_folders(conn, share["id"]):
                if needs_check(existing.get(folder)):
                    work.append((share["id"], folder, source, existing.get(folder)))
        return work

    def _lookup(self, conn, http, provider, share_id: int, folder: str) -> str:
        title, year = clean_title(folder)
        cand = choose(provider.search(title, year), title, year)
        if cand is None:
            save(conn, share_id, folder, None, None, status="none")
            return "none"
        self.store(conn, http, provider, share_id, folder, cand, manual=False)
        return "ok"

    def store(self, conn, http, provider, share_id: int, folder: str, cand: Candidate, manual: bool) -> None:
        if isinstance(provider, Tmdb) and not cand.genres:
            provider.details(cand)
        poster = download_poster(http, cand.poster_url, self.config_dir / POSTER_DIR, poster_name(share_id, folder)) if cand.poster_url else None
        save(conn, share_id, folder, cand, poster, status="ok", manual=manual)

    def fix(self, share_id: int, folder: str, source: str, text: str) -> str:
        """Von Hand: Suchbegriff oder ID. Ergibt den gefundenen Namen oder wirft MetaError."""
        text = text.strip()
        if not text or len(text) > 200:
            raise MetaError("Bitte einen Suchbegriff oder eine ID eintragen.")
        if source not in ("anilist", "tmdb"):
            raise MetaError("Bitte AniList oder TMDB wählen.")
        conn = connect(self.config_dir)
        try:
            with self._http() as http:
                if source == "anilist":
                    provider = AniList(http)
                else:
                    key = get_key(conn)
                    if not key:
                        raise MetaError("Für TMDB fehlt der Schlüssel (Einstellungen → Metadaten).")
                    provider = Tmdb(http, key)
                is_id = bool(re.fullmatch(r"\d+", text)) if source == "anilist" else bool(re.fullmatch(r"(tv|movie)[/:]\d+", text))
                if is_id:
                    cand = provider.by_id(text)
                else:
                    found = provider.search(text)
                    cand = found[0] if found else None
                if cand is None:
                    raise MetaError("Dazu wurde nichts gefunden.")
                self.store(conn, http, provider, share_id, folder, cand, manual=True)
                return cand.title or cand.original
        finally:
            conn.close()


# --- Sperre je Client (18+ / Ecchi) -------------------------------------------------------------

def blocked_folders(conn: sqlite3.Connection, share_id: int, adult: bool, ecchi: bool) -> list[str]:
    """Titel-Ordner einer Freigabe, die für einen Client mit diesen Sperren unsichtbar sind. Nur Titel, bei denen der
    Host 18+/Ecchi erkannt hat (nicht zugeordnete Titel kann niemand einordnen)."""
    if not (adult or ecchi):
        return []
    conditions = []
    if adult:
        conditions.append("adult = 1")
    if ecchi:
        conditions.append("ecchi = 1")
    rows = conn.execute(
        f"SELECT folder FROM media_titles WHERE share_id = ? AND status = 'ok' AND ({' OR '.join(conditions)})", (share_id,)
    ).fetchall()
    return [r["folder"] for r in rows]


def block_sql(folders: list[str], alias: str = "f") -> tuple[str, list]:
    """SQL-Zusatz (beginnt mit AND) für Abfragen auf `files`: lässt alles unterhalb der gesperrten Titel-Ordner weg.
    Dateien direkt in der Freigabe (ohne Ordner) sind nie gesperrt."""
    if not folders:
        return "", []
    return (
        f" AND NOT (instr({alias}.path, '/') > 0 AND substr({alias}.path, 1, instr({alias}.path, '/') - 1) "
        "IN (SELECT value FROM json_each(?)))",
        [json.dumps(folders)],
    )


def affected_titles(conn: sqlite3.Connection, share_ids: list[int], adult: bool, ecchi: bool, limit: int = 12) -> tuple[int, list[str]]:
    """Wie viele Titel (und welche, die ersten) sind für einen Client mit diesen Sperren verborgen?"""
    names: list[str] = []
    for share_id in share_ids:
        names += blocked_folders(conn, share_id, adult, ecchi)
    return len(names), sorted(names, key=str.casefold)[:limit]
