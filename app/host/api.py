"""API für Clients. Anmeldung mit dem Token im Header „Authorization: Bearer <Token>“."""

import json
import os
import sqlite3
import stat
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app import netutil
from app.db import connect, get_db
from app.host import accesslog
from app.host import clients as clients_mod
from app.host import metadata as meta_mod
from app.host import shares as shares_mod
from app.host.bandwidth import ThrottledFileResponse, local_now
from app.host.clients import Client
from app.host.indexer import format_time, ready_filter, utc_now
from app.host.shares import Share, ShareError

SPEEDTEST_DEFAULT = 16 * 1024 * 1024
SPEEDTEST_MAX = 64 * 1024 * 1024
_SPEEDTEST_BLOCK = memoryview(os.urandom(1024 * 1024))  # nicht komprimierbar, einmal erzeugt

HASH_ALGORITHM = "xxh3-64"
DEFAULT_PAGE = 5000
MAX_PAGE = 20000
NEW_MAX_DAYS = 90
NEW_DEFAULT_DAYS = 30
NEW_MAX_FILES = 5000

router = APIRouter(prefix="/api", tags=["api"])
bearer = HTTPBearer(auto_error=False)


def _log(db: sqlite3.Connection, *args, **kwargs) -> bool:
    """Protokoll schreiben. Ein Problem dabei darf nie die eigentliche Anfrage stören. True = neuer Eintrag."""
    try:
        return accesslog.log(db, *args, **kwargs)
    except sqlite3.Error:
        return False


def _rejected(request: Request, db: sqlite3.Connection, kind: str, ip: str, client_name: str | None, note: str,
              status: int) -> None:
    """Abgewiesenen Zugriff protokollieren und, wenn es ein neuer Vorfall ist, aufs Handy melden."""
    if _log(db, kind, ip, client_name, note=note, status=status, dedupe=True):
        notifier = getattr(request.app.state, "notifier", None)
        if notifier is not None:
            try:
                notifier.rejected(kind, ip, client_name, note)
            except Exception:  # eine Benachrichtigung darf nie die Antwort stören
                pass


def current_client(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: sqlite3.Connection = Depends(get_db),
) -> Client:
    limiter = request.app.state.api_limiter
    ip = netutil.client_ip(request)
    if limiter.is_locked(ip):
        _rejected(request, db, "gesperrt", ip, None, "Zu viele Fehlversuche", 429)
        raise HTTPException(429, "Zu viele Fehlversuche. Bitte kurz warten.", headers={"Retry-After": "60"})

    try:
        client = clients_mod.authenticate(db, credentials.credentials if credentials else None, ip)
    except clients_mod.LocationDenied as denied:
        limiter.register_failure(ip)
        _rejected(request, db, "abgewiesen", ip, denied.client.name, "Standort nicht erlaubt", 403)
        raise HTTPException(
            403,
            "Der Token ist richtig, gilt aber nicht für diesen Standort. "
            "Der Betreiber des Hosts muss die Adresse des Clients erlauben.",
        ) from None
    if client is None:
        if credentials is not None:  # ein falscher Token zählt als Fehlversuch
            limiter.register_failure(ip)
            _rejected(request, db, "abgewiesen", ip, None, "Token ungültig oder widerrufen", 401)
        raise HTTPException(
            401,
            "Token fehlt, ist ungültig oder wurde widerrufen.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    limiter.register_success(ip)
    return client


@router.get("/me")
def me(client: Client = Depends(current_client), db: sqlite3.Connection = Depends(get_db)) -> dict:
    """Wer bin ich, und welche Freigaben darf ich sehen? (Auch für „Verbindung testen“.)"""
    return {
        "client": client.name,
        "shares": [{"id": s.id, "name": s.name} for s in clients_mod.shares_of(db, client.id)],
    }


def _blocked(db: sqlite3.Connection, client: Client, share_id: int) -> list[str]:
    """Titel-Ordner, die dieser Client nicht sehen darf (Sperre „18+“ / „Ecchi“ in den Client-Einstellungen)."""
    return meta_mod.blocked_folders(db, share_id, client.block_adult, client.block_ecchi)


def _first_segment(path: str) -> str | None:
    return path.split("/", 1)[0] if "/" in path else None


def _allowed_share(db: sqlite3.Connection, client: Client, share_id: int) -> Share:
    for share in clients_mod.shares_of(db, client.id):
        if share.id == share_id:
            return share
    # Gleiche Antwort für „gibt es nicht“ und „darfst du nicht“: nichts verraten.
    raise HTTPException(404, "Freigabe nicht gefunden.")


@router.get("/manifest")
def manifest(
    request: Request,
    share: int | None = None,
    after: int = 0,
    limit: int = DEFAULT_PAGE,
    include_pending: bool = Query(False, alias="all"),
    client: Client = Depends(current_client),
    db: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Ohne `share`: die erlaubten Freigaben mit Zahlen.
    Mit `share`: die Dateiliste dieser Freigabe, seitenweise (`after` = letzte Datei-Nummer der
    vorigen Seite, `next` in der Antwort). Nur Dateien, die fertig zum Laden sind.
    Mit `all=1` kommen auch Dateien, die noch nicht fertig sind (Eintrag `ready: false`). So kann ein Client
    unterscheiden, ob eine Datei gelöscht wurde oder nur gerade geändert wird. Die Antwort enthält dann `all: true`."""
    indexer = request.app.state.indexer
    ready_sql, ready_params = ready_filter(indexer.hash_files)

    if share is None:
        _log(db, "liste", netutil.client_ip(request), client.name, status=200, dedupe=True)
        shares = []
        for s in clients_mod.shares_of(db, client.id):
            block, block_params = meta_mod.block_sql(_blocked(db, client, s.id))
            row = db.execute(
                "SELECT COUNT(*) AS indexed, "
                f"COALESCE(SUM(CASE WHEN {ready_sql} THEN 1 ELSE 0 END), 0) AS ready, "
                f"COALESCE(SUM(CASE WHEN {ready_sql} THEN f.size ELSE 0 END), 0) AS bytes "
                f"FROM files f WHERE f.share_id = ?{block}",
                [*ready_params, *ready_params, s.id, *block_params],
            ).fetchone()
            shares.append(
                {
                    "id": s.id,
                    "name": s.name,
                    "files": row["ready"],
                    "bytes": row["bytes"],
                    "pending": row["indexed"] - row["ready"],  # noch nicht fertig, kommt später
                }
            )
        return {
            "client": client.name,
            "hash_algorithm": HASH_ALGORITHM if indexer.hash_files else None,
            "scanning": indexer.status().running,
            "shares": shares,
        }

    chosen = _allowed_share(db, client, share)
    limit = max(1, min(limit, MAX_PAGE))
    block, block_params = meta_mod.block_sql(_blocked(db, client, chosen.id))
    if include_pending:
        rows = db.execute(
            f"SELECT f.id, f.path, f.size, f.mtime_ns, f.hash, ({ready_sql}) AS ready FROM files f "
            f"WHERE f.share_id = ? AND f.id > ?{block} ORDER BY f.id LIMIT ?",
            [*ready_params, chosen.id, max(after, 0), *block_params, limit + 1],
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT f.id, f.path, f.size, f.mtime_ns, f.hash, 1 AS ready FROM files f "
            f"WHERE f.share_id = ? AND f.id > ? AND {ready_sql}{block} ORDER BY f.id LIMIT ?",
            [chosen.id, max(after, 0), *ready_params, *block_params, limit + 1],
        ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]

    def entry(r) -> dict:
        data = {"id": r["id"], "path": r["path"], "size": r["size"], "mtime_ns": r["mtime_ns"], "hash": r["hash"]}
        if include_pending:
            data["ready"] = bool(r["ready"])
        return data

    return {
        "share": {"id": chosen.id, "name": chosen.name},
        "hash_algorithm": HASH_ALGORITHM if indexer.hash_files else None,
        **({"all": True} if include_pending else {}),
        "files": [entry(r) for r in rows],
        "next": rows[-1]["id"] if more and rows else None,
    }


@router.get("/new")
def new_files(
    request: Request,
    days: int = NEW_DEFAULT_DAYS,
    limit: int = NEW_MAX_FILES,
    client: Client = Depends(current_client),
    db: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Dateien, die der Host in den letzten `days` Tagen neu gefunden hat (nur aus den Freigaben dieses Clients,
    nur fertige Dateien). Neueste zuerst. Dateien, die schon vor dem ersten Scan da waren, gehören nicht dazu."""
    days = max(1, min(days, NEW_MAX_DAYS))
    limit = max(1, min(limit, NEW_MAX_FILES))
    indexer = request.app.state.indexer
    ready_sql, ready_params = ready_filter(indexer.hash_files)
    cutoff = format_time(utc_now() - timedelta(days=days))
    allowed = {sh.id: sh.name for sh in clients_mod.shares_of(db, client.id)}
    _log(db, "liste", netutil.client_ip(request), client.name, status=200, dedupe=True)
    if not allowed:
        return {"days": days, "files": [], "truncated": False}
    marks = ",".join("?" * len(allowed))
    # Je Freigabe ihre eigene Sperrliste (zusammen als OR von „Freigabe und nicht gesperrt“)
    parts, part_params = [], []
    for share_id in allowed:
        block, block_params = meta_mod.block_sql(_blocked(db, client, share_id))
        parts.append(f"(f.share_id = ?{block})")
        part_params += [share_id, *block_params]
    rows = db.execute(
        f"SELECT f.share_id, f.path, f.size, f.added_at FROM files f WHERE f.share_id IN ({marks}) "
        f"AND ({' OR '.join(parts)}) AND f.added_at IS NOT NULL AND f.added_at >= ? AND {ready_sql} "
        "ORDER BY f.added_at DESC, f.id DESC LIMIT ?",
        [*allowed, *part_params, cutoff, *ready_params, limit + 1],
    ).fetchall()
    truncated = len(rows) > limit
    return {
        "days": days,
        "truncated": truncated,
        "files": [
            {"share_id": r["share_id"], "share_name": allowed[r["share_id"]], "path": r["path"],
             "size": r["size"], "added_at": r["added_at"]}
            for r in rows[:limit]
        ],
    }


@router.get("/meta")
def meta(
    share: int,
    client: Client = Depends(current_client),
    db: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Angaben zu den Titeln (oberste Ordner) einer Freigabe: Name, Jahr, Beschreibung, Genres, Altersfreigabe, 18+, Ecchi.
    Nur gefundene Titel; wer keine Angaben hat, fehlt einfach."""
    chosen = _allowed_share(db, client, share)
    hidden = set(_blocked(db, client, chosen.id))
    rows = db.execute(
        "SELECT folder, kind, title, original_title, year, overview, genres, rating, adult, ecchi, source, source_id, "
        "(poster IS NOT NULL) AS has_poster FROM media_titles WHERE share_id = ? AND status = 'ok' ORDER BY folder COLLATE NOCASE",
        (chosen.id,),
    ).fetchall()

    def genres(text):
        try:
            value = json.loads(text or "[]")
            return value if isinstance(value, list) else []
        except ValueError:
            return []

    return {
        "share": {"id": chosen.id, "name": chosen.name},
        "titles": [
            {"folder": r["folder"], "kind": r["kind"], "title": r["title"], "original_title": r["original_title"],
             "year": r["year"], "overview": r["overview"], "genres": genres(r["genres"]), "rating": r["rating"],
             "adult": bool(r["adult"]), "ecchi": bool(r["ecchi"]), "source": r["source"], "source_id": r["source_id"],
             "poster": bool(r["has_poster"])}
            for r in rows if r["folder"] not in hidden
        ],
    }


@router.get("/poster")
def poster(
    request: Request,
    share: int,
    title: str,
    client: Client = Depends(current_client),
    db: sqlite3.Connection = Depends(get_db),
):
    chosen = _allowed_share(db, client, share)
    if title in _blocked(db, client, chosen.id):
        raise HTTPException(404, "Kein Poster.")
    row = db.execute(
        "SELECT poster FROM media_titles WHERE share_id = ? AND folder = ? AND status = 'ok' AND poster IS NOT NULL",
        (chosen.id, title),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Kein Poster.")
    path = request.app.state.settings.config_dir / meta_mod.POSTER_DIR / row["poster"]
    try:
        data = path.read_bytes()
    except OSError:
        raise HTTPException(404, "Kein Poster.") from None
    kind = meta_mod.image_type(data)
    if kind is None:
        raise HTTPException(404, "Kein Poster.")
    return Response(data, media_type=kind, headers={"Cache-Control": "private, max-age=86400"})


@router.api_route("/file", methods=["GET", "HEAD"])
def download(
    request: Request,
    share: int,
    path: str,
    client: Client = Depends(current_client),
    db: sqlite3.Connection = Depends(get_db),
):
    """Eine Datei laden. Unterstützt HTTP-Range, ein abgebrochener Download lässt sich fortsetzen."""
    chosen = _allowed_share(db, client, share)
    indexer = request.app.state.indexer
    try:
        rel = shares_mod.normalize_path(path)
    except ShareError:
        raise HTTPException(400, "Ungültiger Pfad.") from None
    if not rel:
        raise HTTPException(400, "Ungültiger Pfad.")
    if _first_segment(rel) in _blocked(db, client, chosen.id):
        raise HTTPException(404, "Datei nicht gefunden oder noch nicht bereit.")  # gleiche Antwort wie „gibt es nicht“

    ready_sql, ready_params = ready_filter(indexer.hash_files)
    row = db.execute(
        f"SELECT f.* FROM files f WHERE f.share_id = ? AND f.path = ? AND {ready_sql}",
        [chosen.id, rel, *ready_params],
    ).fetchone()
    if row is None:
        # Nur Dateien aus dem Index werden herausgegeben, sonst nichts.
        raise HTTPException(404, "Datei nicht gefunden oder noch nicht bereit.")

    try:
        root = shares_mod.resolve_dir(request.app.state.settings.data_dir, chosen.path)
    except ShareError:
        raise HTTPException(503, "Die Freigabe ist auf dem Host gerade nicht erreichbar.") from None
    full = root / rel
    try:
        info = os.lstat(full)
        inside = full.resolve().is_relative_to(root)
    except OSError:
        raise HTTPException(404, "Datei nicht gefunden.") from None
    if not stat.S_ISREG(info.st_mode) or not inside:
        raise HTTPException(404, "Datei nicht gefunden.")
    if (info.st_size, info.st_mtime_ns) != (row["size"], row["mtime_ns"]):
        raise HTTPException(409, "Die Datei wurde seit dem letzten Scan geändert. Bitte später erneut versuchen.")

    headers = {"X-File-Mtime-Ns": str(row["mtime_ns"]), "Cache-Control": "no-store"}
    if row["hash"]:
        headers["X-File-Hash"] = row["hash"]
        headers["X-File-Hash-Algorithm"] = HASH_ALGORITHM
    config_dir = request.app.state.settings.config_dir
    ip, status = netutil.client_ip(request), 206 if request.headers.get("range") else 200
    client_name, share_name = client.name, chosen.name

    def on_finish(sent: int, completed: bool) -> None:
        if not sent:  # Kopfabfrage (HEAD) oder nichts gesendet: kein Download
            return
        conn = connect(config_dir)  # eigene Verbindung: die der Anfrage ist dann vielleicht schon zu
        try:
            accesslog.log(conn, "datei", ip, client_name, path=rel, share_name=share_name, nbytes=sent,
                          status=status, note=None if completed else "abgebrochen")
            accesslog.add_traffic(conn, local_now().strftime("%Y-%m-%d"), client_name, sent, completed)
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    return ThrottledFileResponse(
        full, media_type="application/octet-stream", stat_result=info, headers=headers,
        throttle=getattr(request.app.state, "throttle", None), on_finish=on_finish,
    )


TREE_FILE_LIMIT = 500


@router.get("/tree")
def tree(
    request: Request,
    share: int,
    path: str = "",
    client: Client = Depends(current_client),
    db: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Inhalt eines Ordners: Unterordner (mit Zahl und Größe aller Dateien darin) und die
    Dateien direkt in diesem Ordner. Nur Dateien, die fertig zum Laden sind."""
    chosen = _allowed_share(db, client, share)
    try:
        rel = shares_mod.normalize_path(path)
    except ShareError:
        raise HTTPException(400, "Ungültiger Pfad.") from None
    ready_sql, ready_params = ready_filter(request.app.state.indexer.hash_files)
    blocked = _blocked(db, client, chosen.id)
    if rel and rel.split("/", 1)[0] in blocked:
        raise HTTPException(404, "Ordner nicht gefunden.")
    block, block_params = meta_mod.block_sql(blocked)

    # Alle Dateien unterhalb von `rel`: Pfade von „rel/“ bis kurz vor „rel0“ („0“ folgt auf „/“).
    if rel:
        bounds_sql, bounds = "AND f.path >= ? AND f.path < ?", [rel + "/", rel + "0"]
        start = len(rel) + 2  # SQLite zählt ab 1
    else:
        bounds_sql, bounds, start = "", [], 1
    rows = db.execute(
        "SELECT name, is_dir, COUNT(*) AS files, COALESCE(SUM(size), 0) AS bytes FROM ("
        "  SELECT CASE WHEN instr(rest, '/') > 0 THEN substr(rest, 1, instr(rest, '/') - 1) ELSE rest END AS name,"
        "         instr(rest, '/') > 0 AS is_dir, size"
        "  FROM (SELECT substr(f.path, ?) AS rest, f.size AS size FROM files f"
        f"        WHERE f.share_id = ? {bounds_sql} AND {ready_sql}{block})"
        ") GROUP BY name, is_dir",
        [start, chosen.id, *bounds, *ready_params, *block_params],
    ).fetchall()
    if not rows and rel:
        raise HTTPException(404, "Ordner nicht gefunden.")

    dirs = sorted(
        ({"name": r["name"], "files": r["files"], "bytes": r["bytes"]} for r in rows if r["is_dir"]),
        key=lambda d: d["name"].casefold(),
    )
    files = sorted(
        ({"name": r["name"], "size": r["bytes"]} for r in rows if not r["is_dir"]),
        key=lambda f: f["name"].casefold(),
    )
    return {
        "share": {"id": chosen.id, "name": chosen.name},
        "path": rel,
        "dirs": dirs,
        "files": files[:TREE_FILE_LIMIT],
        "files_total": len(files),
    }


@router.get("/speedtest")
def speedtest(size: int = SPEEDTEST_DEFAULT, client: Client = Depends(current_client)) -> StreamingResponse:
    """Schickt `size` Bytes Zufallsdaten aus dem Arbeitsspeicher. Misst nur den Weg (Leitung, VPN), nicht die
    Festplatte. Auf 64 MB begrenzt."""
    size = max(1, min(size, SPEEDTEST_MAX))

    def body():
        remaining = size
        while remaining > 0:
            piece = _SPEEDTEST_BLOCK[: min(len(_SPEEDTEST_BLOCK), remaining)]
            yield piece
            remaining -= len(piece)

    return StreamingResponse(
        body(),
        media_type="application/octet-stream",
        headers={"Content-Length": str(size), "Cache-Control": "no-store"},
    )
