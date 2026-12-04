import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app import entrypoint as ep

ROOT = Path(__file__).parent.parent


class FakeOS:
    """Zeichnet auf, was der Einstieg tun würde, statt es zu tun."""

    def __init__(self, euid=0):
        self.calls, self._euid = [], euid
        self.walk_result = []

    def geteuid(self): return self._euid
    def umask(self, value): self.calls.append(("umask", value))
    def makedirs(self, path, exist_ok=False): self.calls.append(("makedirs", path))
    def chown(self, path, uid, gid, follow_symlinks=True): self.calls.append(("chown", path, uid, gid, follow_symlinks))
    def walk(self, path): return iter(self.walk_result)
    def setgroups(self, groups): self.calls.append(("setgroups", groups))
    def setgid(self, gid): self.calls.append(("setgid", gid))
    def setuid(self, uid): self.calls.append(("setuid", uid))


def run(env, euid=0, walk=()):
    fake, messages = FakeOS(euid), []
    fake.walk_result = list(walk)
    result = ep.prepare(env, fake, messages.append)
    return result, fake.calls, messages


def test_ohne_puid_aendert_sich_nichts():
    result, calls, messages = run({})
    assert result is None and calls == [] and messages == []


def test_wechsel_auf_benutzer_und_gruppe():
    result, calls, _ = run({"PUID": "3014", "PGID": "3016", "CONFIG_DIR": "/cfg"})
    assert result == (3014, 3016)
    # Erst die Rechte am Konfigurationsordner übergeben, dann Gruppen leeren, Gruppe, zuletzt Benutzer wechseln
    assert calls == [
        ("makedirs", "/cfg"),
        ("chown", "/cfg", 3014, 3016, False),
        ("setgroups", []),
        ("setgid", 3016),
        ("setuid", 3014),
    ]


def test_gruppe_fehlt_dann_gleich_benutzer():
    result, calls, _ = run({"PUID": "568"})
    assert result == (568, 568) and ("setgid", 568) in calls


def test_nur_pgid_ohne_puid_wechselt_nicht():
    result, calls, messages = run({"PGID": "3016"})
    assert result is None and calls == [] and "PUID fehlt" in messages[0]


def test_nicht_als_root_wird_nicht_gewechselt():
    result, calls, messages = run({"PUID": "3014"}, euid=1000)
    assert result is None and calls == [] and "nicht als root" in messages[0]


@pytest.mark.parametrize("env", [{"PUID": "abc"}, {"PUID": "1", "PGID": "-1"}, {"PUID": "1.5"}])
def test_ungueltige_nummern(env):
    with pytest.raises(SystemExit, match="muss eine Zahl sein"):
        run(env)


def test_umask():
    _, calls, _ = run({"UMASK": "002"})
    assert calls == [("umask", 0o002)]
    with pytest.raises(SystemExit, match="Oktalzahl"):
        run({"UMASK": "9"})


def test_unterordner_und_dateien_werden_uebergeben_aber_nur_der_konfigurationsordner():
    walk = [("/cfg", ["sub"], ["app.db", "secret_key"]), ("/cfg/sub", [], ["x"])]
    _, calls, _ = run({"PUID": "1", "PGID": "2", "CONFIG_DIR": "/cfg"}, walk=walk)
    chowned = [c[1] for c in calls if c[0] == "chown"]
    assert chowned == ["/cfg", "/cfg/sub", "/cfg/app.db", "/cfg/secret_key", "/cfg/sub/x"]
    assert all(c[4] is False for c in calls if c[0] == "chown")  # Verknüpfungen nicht verfolgen
    assert not any(p.startswith("/data") for p in chowned)


def test_konfigordner_nicht_uebergebbar_ist_nur_ein_hinweis():
    class Broken(FakeOS):
        def chown(self, *args, **kwargs):
            raise PermissionError(1, "Operation not permitted")

    fake, messages = Broken(), []
    result = ep.prepare({"PUID": "5", "CONFIG_DIR": "/cfg"}, fake, messages.append)
    assert result == (5, 5) and any("nicht übergeben" in m for m in messages)
    assert ("setuid", 5) in fake.calls


def test_kein_befehl():
    with pytest.raises(SystemExit, match="Kein Befehl"):
        ep.main([])


# --- Echt: nur als root möglich ----------------------------------------------------------

@pytest.mark.skipif(os.geteuid() != 0 or not Path("/usr/bin/python3").exists(), reason="braucht root und /usr/bin/python3")
def test_echter_wechsel_auf_einen_anderen_benutzer(tmp_path):
    cfg = tmp_path / "cfg"
    (cfg / "sub").mkdir(parents=True)
    (cfg / "app.db").write_text("x")
    (cfg / "sub" / "datei").write_text("y")
    os.chmod(tmp_path, 0o755)
    data = tmp_path / "data"
    data.mkdir()
    (data / "gehoert-dir").write_text("z")
    env = {**os.environ, "PUID": "3014", "PGID": "3016", "CONFIG_DIR": str(cfg), "PYTHONPATH": str(ROOT), "UMASK": "002"}
    result = subprocess.run(
        ["/usr/bin/python3", "-m", "app.entrypoint", "/usr/bin/python3", "-c",
         "import os; print(os.getuid(), os.getgid(), os.getgroups(), oct(os.umask(0)))"],
        env=env, cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[:2] == ["3014", "3016"] and "[]" in result.stdout and "0o2" in result.stdout
    for path in (cfg, cfg / "sub", cfg / "app.db", cfg / "sub" / "datei"):
        info = path.stat()
        assert (info.st_uid, info.st_gid) == (3014, 3016), path
    assert data.stat().st_uid == 0 and (data / "gehoert-dir").stat().st_uid == 0  # Daten bleiben unangetastet
    assert "Läuft als Benutzer 3014, Gruppe 3016" in result.stderr


@pytest.mark.skipif(os.geteuid() != 0 or not Path("/usr/bin/python3").exists(), reason="braucht root und /usr/bin/python3")
def test_ohne_puid_bleibt_root(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    env.pop("PUID", None)
    env.pop("PGID", None)
    result = subprocess.run(
        ["/usr/bin/python3", "-m", "app.entrypoint", "/usr/bin/python3", "-c", "import os; print(os.getuid())"],
        env=env, cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.stdout.strip() == "0"


def test_dockerfile_nutzt_den_einstieg():
    text = (ROOT / "Dockerfile").read_text()
    assert 'ENTRYPOINT ["python", "-m", "app.entrypoint"]' in text
    assert "uvicorn app.main:app" in text and text.index("ENTRYPOINT") < text.index('CMD ["sh"')
