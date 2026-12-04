"""Hilfen für die Indexer-Tests."""

from pathlib import Path

import xxhash

from app.db import connect


def xxh(data: bytes) -> str:
    return xxhash.xxh3_64(data).hexdigest()


def rows(config: Path):
    conn = connect(config)
    try:
        return {
            (r["share_id"], r["path"]): r
            for r in conn.execute("SELECT * FROM files").fetchall()
        }
    finally:
        conn.close()


def by_path(config: Path):
    return {path: r for (_, path), r in rows(config).items()}
