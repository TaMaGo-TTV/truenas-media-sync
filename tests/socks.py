"""Kleiner SOCKS5-Server für Tests (ohne Anmeldung). Löst Namen selbst auf, wie es Tailscale tut."""

import socket
import socketserver
import struct
import threading


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ConnectionError("Verbindung beendet")
        data += chunk
    return data


def _pipe(source: socket.socket, target: socket.socket) -> None:
    try:
        while chunk := source.recv(65536):
            target.sendall(chunk)
    except OSError:
        pass
    finally:
        for sock in (source, target):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Socks5Proxy:
    def __init__(self, routes: dict[str, tuple[str, int]] | None = None):
        """routes: „name:port“ -> (echte Adresse, echter Port). Unbekannte Namen sind nicht erreichbar."""
        self.routes = routes or {}
        self.requests: list[tuple[int, str, int]] = []  # (Adresstyp, Name oder IP, Port)
        proxy = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                sock = self.request
                try:
                    _, count = _recv_exact(sock, 2)
                    _recv_exact(sock, count)
                    sock.sendall(b"\x05\x00")
                    _, command, _, atyp = _recv_exact(sock, 4)
                    if atyp == 1:
                        name = socket.inet_ntoa(_recv_exact(sock, 4))
                    elif atyp == 3:
                        name = _recv_exact(sock, _recv_exact(sock, 1)[0]).decode()
                    else:
                        name = socket.inet_ntop(socket.AF_INET6, _recv_exact(sock, 16))
                    port = struct.unpack("!H", _recv_exact(sock, 2))[0]
                    proxy.requests.append((atyp, name, port))
                    target = proxy.routes.get(f"{name}:{port}") if atyp == 3 else (name, port)
                    if command != 1 or target is None:
                        sock.sendall(b"\x05\x04\x00\x01" + b"\x00" * 6)  # Host nicht erreichbar
                        return
                    try:
                        upstream = socket.create_connection(target, timeout=5)
                    except OSError:
                        sock.sendall(b"\x05\x05\x00\x01" + b"\x00" * 6)  # abgelehnt
                        return
                    sock.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", 0))
                    threading.Thread(target=_pipe, args=(upstream, sock), daemon=True).start()
                    _pipe(sock, upstream)
                except (ConnectionError, OSError):
                    return

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self.url = f"socks5://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
