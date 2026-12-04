"""Die Stack-Vorlagen für das VPN müssen gültig sein und zusammenpassen."""

import json
import re
from pathlib import Path

import pytest
import yaml

DOCS = Path(__file__).parent.parent / "docs" / "vpn"


def load(name):
    return yaml.safe_load((DOCS / name).read_text())


def test_host_vorlage():
    stack = load("host-stack.yml")
    assert set(stack["services"]) == {"host", "tailscale"}
    host, ts = stack["services"]["host"], stack["services"]["tailscale"]
    assert host["environment"]["ROLE"] == "host" and "/media:/data:ro" in host["volumes"]
    assert ts["environment"]["TS_USERSPACE"] == "true"
    assert "tag:mediasync-host" in ts["environment"]["TS_EXTRA_ARGS"]

    # Die Weiterleitung muss auf den Container-Namen und den Port der App zeigen.
    script = ts["entrypoint"][2]
    forward = json.loads(re.search(r"echo '(.+?)' > ", script).group(1))["TCP"]
    ((vpn_port, target),) = forward.items()
    name, port = target["TCPForward"].split(":")
    assert name == host["container_name"]
    published = {p.split(":")[0]: p.split(":")[1] for p in host["ports"]}
    assert port in published.values()  # App lauscht im Container auf diesem Port
    assert vpn_port in published  # gleiche Nummer wie im Heimnetz: 8088
    assert script.rstrip().endswith("exec /usr/local/bin/containerboot")
    assert f"echo '" in script and ts["environment"]["TS_SERVE_CONFIG"] == "/tmp/serve.json"
    assert "/tmp/serve.json" in script


def test_client_vorlage():
    stack = load("client-stack.yml")
    client, ts = stack["services"]["client"], stack["services"]["tailscale"]
    assert client["environment"]["ROLE"] == "client"
    assert not any(v.endswith(":ro") for v in client["volumes"] if v.endswith(":/data"))  # Ziel muss schreibbar sein
    assert "tag:mediasync-client" in ts["environment"]["TS_EXTRA_ARGS"]
    socks = ts["environment"]["TS_SOCKS5_SERVER"]
    assert socks.endswith(":1055")
    assert "ports" not in ts  # der Proxy wird nicht nach außen veröffentlicht
    text = (DOCS / "client-stack.yml").read_text()
    assert "socks5://tailscale:1055" in text  # so heißt der Dienst im Stack


def test_zugriffsregeln():
    text = re.sub(r"^\s*//.*$", "", (DOCS / "zugriffsregeln.json").read_text(), flags=re.M)
    policy = json.loads(text)
    owners = policy["tagOwners"]
    assert set(owners) == {"tag:mediasync-host", "tag:mediasync-client"}
    client_rule = next(r for r in policy["acls"] if r["src"] == ["tag:mediasync-client"])
    assert client_rule["dst"] == ["tag:mediasync-host:8088"]  # nur der Host, nur dieser Port
    assert not any("*" in r["src"] for r in policy["acls"])  # keine Regel „jeder darf alles“


@pytest.mark.parametrize("name", ["host-stack.yml", "client-stack.yml"])
def test_keine_echten_schluessel_in_den_vorlagen(name):
    text = (DOCS / name).read_text()
    assert "HIER" in text
    assert not re.search(r"tskey-auth-[A-Za-z0-9]{10,}", text)
