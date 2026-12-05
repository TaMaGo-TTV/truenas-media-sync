"""Attrappe eines Hosts für die Sync-Tests: Dateiliste, Download mit Range, Fehler auf Wunsch."""

import httpx
import xxhash

TOKEN = "tms_testtoken"


def xxh(data: bytes) -> str:
    return xxhash.xxh3_64(data).hexdigest()


class _Stream(httpx.SyncByteStream):
    def __init__(self, data: bytes, chunk: int, fail_after: int | None, on_chunk):
        self.data, self.chunk, self.fail_after, self.on_chunk = data, chunk, fail_after, on_chunk

    def __iter__(self):
        sent = 0
        for i in range(0, len(self.data), self.chunk):
            piece = self.data[i : i + self.chunk]
            if self.fail_after is not None and sent + len(piece) > self.fail_after:
                piece = piece[: self.fail_after - sent]
                if piece:
                    yield piece
                raise httpx.ReadError("Verbindung getrennt")
            yield piece
            sent += len(piece)
            if self.on_chunk:
                self.on_chunk(sent)
        if self.fail_after is not None and sent >= self.fail_after:
            raise httpx.ReadError("Verbindung getrennt")


class FakeHost:
    def __init__(self):
        self.shares = {1: {"name": "Animes", "files": {}}}
        self.log: list[tuple[str, dict, str | None]] = []
        self.chunk = 100
        self.ignore_range = False
        self.statuses: dict[str, list[int]] = {}  # Pfad -> Statuscodes für die nächsten Abrufe
        self.fail_after: list[int | None] = []  # je Abruf: nach so vielen Bytes abbrechen
        self.corrupt: list[bool] = []  # je Abruf: ein Byte verfälschen
        self.on_chunk = None
        self.drop_mtime_header = False
        self.supports_all = True  # False: so wie ein älterer Host, der „all=1“ nicht kennt
        self.pending: set[tuple[int, str]] = set()  # (Freigabe, Pfad) von Dateien, die noch nicht fertig sind
        self._next_id = 1

    def add(self, path: str, content: bytes, mtime_ns: int = 1_700_000_000_000_000_000, share: int = 1, hash: str | None = "auto"):
        digest = xxh(content) if hash == "auto" else hash
        self.shares[share]["files"][path] = {
            "id": self._next_id, "content": content, "mtime_ns": mtime_ns, "hash": digest,
        }
        self._next_id += 1

    def change(self, path: str, content: bytes, mtime_ns: int, share: int = 1):
        old = self.shares[share]["files"][path]
        self.shares[share]["files"][path] = {
            "id": old["id"], "content": content, "mtime_ns": mtime_ns, "hash": xxh(content),
        }

    def remove(self, path: str, share: int = 1):
        del self.shares[share]["files"][path]

    def rename(self, old: str, new: str, share: int = 1):
        files = self.shares[share]["files"]
        entry = files.pop(old)
        entry["id"] = self._next_id  # eine neue Zeile im Index, wie nach einem Scan
        self._next_id += 1
        files[new] = entry

    def file_requests(self):
        return [entry for entry in self.log if entry[0] == "/api/file"]

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        self.log.append((path, dict(params), request.headers.get("range")))
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"detail": "x"})
        if path == "/api/manifest" and "share" not in params:
            return httpx.Response(200, json={"scanning": False, "shares": [
                {"id": sid, "name": s["name"], "files": len(s["files"]),
                 "bytes": sum(len(f["content"]) for f in s["files"].values()), "pending": 0}
                for sid, s in self.shares.items()]})
        if path == "/api/manifest":
            share = self.shares.get(int(params["share"]))
            if share is None:
                return httpx.Response(404, json={"detail": "x"})
            after, limit = int(params.get("after", 0)), int(params.get("limit", 5000))
            everything = "all" in params and self.supports_all
            sid = int(params["share"])
            rows = sorted((f["id"], p, f) for p, f in share["files"].items()
                          if f["id"] > after and (everything or (sid, p) not in self.pending))
            page = rows[:limit]

            def entry(i, p, f):
                data = {"id": i, "path": p, "size": len(f["content"]), "mtime_ns": f["mtime_ns"], "hash": f["hash"]}
                if everything:
                    data["ready"] = (sid, p) not in self.pending
                return data

            return httpx.Response(200, json={
                **({"all": True} if everything else {}),
                "files": [entry(i, p, f) for i, p, f in page],
                "next": page[-1][0] if len(rows) > limit else None})
        if path == "/api/file":
            return self._file(request, params)
        return httpx.Response(404, json={"detail": "x"})

    def _file(self, request, params) -> httpx.Response:
        share = self.shares.get(int(params["share"]))
        rel = params["path"]
        queue = self.statuses.get(rel)
        if queue:
            status = queue.pop(0)
            if status != 200:
                return httpx.Response(status, json={"detail": "x"})
        entry = share["files"].get(rel) if share else None
        if entry is None:
            return httpx.Response(404, json={"detail": "x"})
        data = entry["content"]
        headers = {"accept-ranges": "bytes"}
        if not self.drop_mtime_header:
            headers["x-file-mtime-ns"] = str(entry["mtime_ns"])
        status, start = 200, 0
        wanted = request.headers.get("range")
        if wanted and not self.ignore_range:
            start = int(wanted.split("=")[1].split("-")[0])
            if start >= len(data):
                return httpx.Response(416, headers={"content-range": f"bytes */{len(data)}"})
            status = 206
            headers["content-range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
        body = data[start:]
        if self.corrupt and self.corrupt.pop(0) and body:
            body = bytes([body[0] ^ 0xFF]) + body[1:]
        fail = self.fail_after.pop(0) if self.fail_after else None
        return httpx.Response(status, headers=headers, stream=_Stream(body, self.chunk, fail, self.on_chunk))
