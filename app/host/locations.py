"""Standort-Bindung: von welchen Adressen sich ein Client mit seinem Token melden darf.

Ein Eintrag ist eine Adresse (`203.0.113.7`), ein Netz (`203.0.113.0/24`) oder ein Name (`meinclient.example.org`,
z. B. DDNS). Ohne Eintrag gibt es keine Einschränkung. Mit mindestens einem Eintrag gilt nur noch die Liste.
Was unklar ist (Name nicht auflösbar, Adresse unlesbar), gilt als NICHT erlaubt.
"""

import ipaddress
import re
import socket
import threading
import time

from app import netutil

MAX_ENTRIES = 20
MIN_PREFIX_V4 = 16  # kleinere Präfixe (größere Netze) wären praktisch „alle“
MIN_PREFIX_V6 = 32
DNS_TTL = 60  # so lange gilt eine Auflösung
DNS_STALE = 3600  # fällt die DNS-Abfrage aus, gilt die letzte Antwort höchstens so lange weiter

_HOSTNAME = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")


class LocationError(ValueError):
    """Fehler mit einer Meldung, die dem Benutzer direkt angezeigt werden darf."""


def normalize_entry(text: str) -> str:
    """Prüft einen Eintrag und gibt die einheitliche Schreibweise zurück."""
    text = (text or "").strip().lower()
    if not text:
        raise LocationError("Bitte eine Adresse, ein Netz oder einen Namen eingeben.")
    if "/" in text:
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError:
            raise LocationError("Das ist kein gültiges Netz. Beispiel: 203.0.113.0/24") from None
        minimum = MIN_PREFIX_V4 if network.version == 4 else MIN_PREFIX_V6
        if network.prefixlen < minimum:
            raise LocationError(f"Das Netz ist zu groß (mindestens /{minimum}). Sonst wäre die Bindung wirkungslos.")
        return str(network)
    try:
        address = netutil.parse_address(text)
    except ValueError:
        address = None
    if address is not None:
        if address.is_unspecified or address.is_multicast:
            raise LocationError("Diese Adresse ist nicht möglich.")
        return str(address)
    try:
        ascii_name = text.encode("idna").decode("ascii")
    except UnicodeError:
        raise LocationError("Das ist kein gültiger Name.") from None
    if not _HOSTNAME.match(ascii_name):
        raise LocationError(
            "Das ist weder eine Adresse noch ein gültiger Name. Beispiele: 203.0.113.7, 203.0.113.0/24, "
            "meinclient.example.org (ohne http:// und ohne Port)."
        )
    return ascii_name


# --- Namen auflösen (mit kurzem Zwischenspeicher) -----------------------------------------------------------

_cache: dict[str, tuple[float, frozenset]] = {}
_lock = threading.Lock()


def _lookup(name: str) -> frozenset:
    """Alle Adressen eines Namens. Wirft OSError, wenn er nicht aufgelöst werden kann."""
    found = set()
    for info in socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP):
        try:
            found.add(netutil.parse_address(info[4][0]))
        except ValueError:
            continue
    return frozenset(found)


def resolve(name: str) -> frozenset:
    now = time.monotonic()
    with _lock:
        cached = _cache.get(name)
    if cached and now - cached[0] < DNS_TTL:
        return cached[1]
    try:
        addresses = _lookup(name)
    except OSError:
        # Fällt die Namensauflösung kurz aus, gilt die letzte bekannte Antwort noch eine Weile.
        if cached and now - cached[0] < DNS_STALE:
            return cached[1]
        return frozenset()
    with _lock:
        _cache[name] = (now, addresses)
    return addresses


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def is_allowed(entries: list[str], ip_text: str) -> bool:
    """Darf diese Adresse? Ohne Einträge: immer ja."""
    if not entries:
        return True
    try:
        address = netutil.parse_address(ip_text)
    except ValueError:
        return False
    names = []
    for entry in entries:
        if "/" in entry:
            network = ipaddress.ip_network(entry, strict=False)
            if address.version == network.version and address in network:
                return True
            continue
        try:
            if address == netutil.parse_address(entry):
                return True
        except ValueError:
            names.append(entry)
    return any(address in resolve(name) for name in names)
