# VPN mit Tailscale

Ziel: Der Client (an einem anderen Ort) erreicht den Host über einen verschlüsselten Tunnel, ohne dass am
Router Ports geöffnet werden und ohne dass der Host aus dem Internet erreichbar ist.

## Aufbau
- Beim **Host** läuft neben der App ein Tailscale-Container. Er nimmt Verbindungen aus dem VPN auf Port 8088
  an und reicht sie an die App weiter. Das Heimnetz funktioniert unverändert weiter.
- Beim **Client** läuft neben der App ein Tailscale-Container, der einen Proxy (SOCKS5, Port 1055) bereitstellt.
  Die Client-App schickt ihre Anfragen an den Host über diesen Proxy.
- Beide Container laufen im „Userspace“-Modus. Sie brauchen weder `/dev/net/tun` noch Sonderrechte, am Server
  muss nichts geändert werden.

## Dateien
- `host-stack.yml`, `client-stack.yml`: Vorlagen für die Stacks (Dockhand/Portainer).
- `zugriffsregeln.json`: Zugriffsregeln für Tailscale. Der Sync-Client darf nur den Sync-Host erreichen.

## Kurzfassung der Schritte
1. Tailscale-Konto anlegen (login.tailscale.com).
2. Zugriffsregeln (Access controls) setzen: erst die vorhandenen Regeln ansehen, dann `zugriffsregeln.json` einbauen.
3. Zwei Auth-Keys erzeugen (Settings → Keys): einer mit Tag `tag:mediasync-host`, einer mit `tag:mediasync-client`.
4. Host-Stack in Dockhand/Portainer aktualisieren (`host-stack.yml`), Maschine in der Admin-Konsole prüfen, VPN-Adresse
   (100.x.y.z) notieren, `PUBLIC_URL` eintragen.
5. Client-Stack (`client-stack.yml`) anlegen. In der Client-App: Adresse `http://100.x.y.z:8088`,
   Proxy `socks5://tailscale:1055`, „Speichern und testen“.

## Wenn etwas nicht klappt
- „Der Proxy (…) ist nicht erreichbar“: Läuft der Tailscale-Container im Client-Stack? Heißt der Dienst `tailscale`
  und der Port `1055`?
- „Der Proxy (…) konnte den Host nicht erreichen … General SOCKS server failure“: Tailscale meldet jeden
  gescheiterten Verbindungsaufbau so. Häufigste Ursache: In der Adresse fehlt der Port. Ohne Port wird 80 versucht,
  der Host hört im VPN aber auf 8088 (`http://100.x.y.z:8088`). Im Log des Client-Tailscale steht dann
  `socks5: client connection failed: connect tcp 100.x.y.z:80: connection was refused` (die Portnummer am Ende
  zeigt, was die App versucht hat). Sonst: VPN-Adresse falsch, der Tailscale-Container des Hosts läuft nicht,
  oder die Zugriffsregeln verbieten es (Port 8088, Tags).
- Im Tailscale-Container „requested tags … are invalid or not permitted“: Die Tags stehen nicht unter `tagOwners`.
- Logs: Dockhand/Portainer → Container → (Tailscale-Container) → Logs.
