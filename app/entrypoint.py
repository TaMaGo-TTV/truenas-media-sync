"""Start-Programm des Containers.

Ist PUID (und optional PGID) gesetzt, wechselt es vor dem Start der App auf diesen Benutzer. Dann gehören
geladene Dateien diesem Benutzer statt `root`. Ohne PUID bleibt alles wie bisher (die App läuft als `root`).

- PUID / PGID: Benutzer- und Gruppennummer (PGID fehlt = gleich PUID)
- UMASK: optional, z. B. 002 (Gruppe darf schreiben)

Angefasst wird nur der Konfigurationsordner (CONFIG_DIR, klein, gehört der App). Der Datenordner (DATA_DIR)
wird nie umgestellt: Er kann riesig sein und gehört dir. Der Benutzer braucht dort die nötigen Rechte
(Host: lesen, Client: schreiben).
"""

import os
import sys


def _number(name: str, environ) -> int | None:
    raw = (environ.get(name) or "").strip()
    if not raw:
        return None
    if not raw.isdigit():
        raise SystemExit(f"Umgebungsvariable {name} muss eine Zahl sein, ist aber: {raw!r}")
    return int(raw)


def chown_tree(path: str, uid: int, gid: int, os_module=os) -> None:
    """Übergibt einen Ordner samt Inhalt (Verknüpfungen werden selbst geändert, nicht ihr Ziel)."""
    os_module.chown(path, uid, gid, follow_symlinks=False)
    for root, dirs, files in os_module.walk(path):
        for name in (*dirs, *files):
            os_module.chown(os.path.join(root, name), uid, gid, follow_symlinks=False)


def prepare(environ=os.environ, os_module=os, log=lambda text: print(text, file=sys.stderr)) -> tuple[int, int] | None:
    """Stellt Umask und Benutzer ein. Gibt (uid, gid) zurück, wenn gewechselt wurde."""
    umask = (environ.get("UMASK") or "").strip()
    if umask:
        try:
            os_module.umask(int(umask, 8))
        except ValueError:
            raise SystemExit(f"Umgebungsvariable UMASK muss eine Oktalzahl sein (z. B. 022), ist aber: {umask!r}") from None

    uid, gid = _number("PUID", environ), _number("PGID", environ)
    if uid is None and gid is None:
        return None
    if uid is None:
        log("PGID ist gesetzt, aber PUID fehlt: Es wird nicht gewechselt (App läuft als root).")
        return None
    if gid is None:
        gid = uid
    if os_module.geteuid() != 0:
        log("PUID/PGID sind gesetzt, aber der Container läuft nicht als root: Es wird nicht gewechselt.")
        return None

    config = environ.get("CONFIG_DIR", "/config")
    try:
        os_module.makedirs(config, exist_ok=True)
        chown_tree(config, uid, gid, os_module)
    except OSError as exc:
        log(f"Hinweis: Der Konfigurationsordner {config} konnte nicht übergeben werden: {exc.strerror or exc}")
    os_module.setgroups([])
    os_module.setgid(gid)
    os_module.setuid(uid)
    log(f"Läuft als Benutzer {uid}, Gruppe {gid}.")
    return uid, gid


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        raise SystemExit("Kein Befehl zum Starten angegeben.")
    prepare()
    os.execvp(args[0], args)


if __name__ == "__main__":
    main()
