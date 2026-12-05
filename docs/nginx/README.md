# Direkte Verbindung über Nginx Proxy Manager (HTTPS, ohne VPN)

Der Host ist unter einer eigenen Adresse (z. B. `https://sync.deinedomain.de`) aus dem Internet erreichbar. Der
Client verbindet sich direkt per HTTPS mit seinem Token. Ein VPN ist dafür nicht nötig.

## Was aus dem Internet erreichbar ist
Nur die Schnittstelle unter `/api/`. Die Weboberfläche (Anmeldung, Dashboard, Clients, `/docs`, …) antwortet
Anrufern aus dem Internet mit „404 Not Found“. Sie ist nur aus Heimnetz, VPN (Tailscale) und vom Rechner selbst
erreichbar. Die Schnittstelle selbst verlangt für alles außer `/api/health` einen Token (256 Bit, nur als Prüfwert
gespeichert). Nach 10 falschen Tokens pro Anrufer-Adresse gibt es eine Minute Sperre.

Die App erkennt die echte Adresse des Anrufers am letzten Eintrag von `X-Forwarded-For`, den der Proxy anhängt.
Ein Anrufer kann ihn nicht fälschen. Kommt eine Anfrage über einen Proxy ohne diesen Header, gilt sie als Internet.
`UI_ALLOW_PUBLIC=1` schaltet den Schutz ab (nicht empfohlen).

## Token an den Standort binden
Zusätzlich zum Token kann der Host jeden Client auf seinen Standort festlegen. Ein gestohlener Token ist dann von
anderen Orten aus wertlos (Antwort „403“).
1. Host-Oberfläche → **Clients** → den Client öffnen → Abschnitt **Standort**.
2. Eintragen, von wo er sich melden darf, und **Hinzufügen** klicken:
   - eine Adresse (`203.0.113.7`),
   - ein Netz (`203.0.113.0/24`) oder
   - einen Namen, am besten dem DDNS-Namen des Clients (`meinclient.example.org`). Er wird alle 60 Sekunden neu
     aufgelöst, eine wechselnde Adresse macht also keine Arbeit.
3. Einfachster Weg ohne Tippen: Der Client verbindet sich einmal, dann erscheint unter **Standort** die zuletzt
   gesehene Adresse mit dem Knopf **Nur die zuletzt gesehene Adresse erlauben**.
4. Wird ein Client abgewiesen, steht dort **Zuletzt abgewiesen** mit dem Knopf **Diese Adresse erlauben**.

Ohne Eintrag gilt der Token weiter von überall. Mit mindestens einem Eintrag gilt nur noch die Liste. Der Client
zeigt bei Abweisung den Hinweis „Standort-Bindung“ im Verbindungstest und im Sync-Protokoll.

## Einstellungen im Nginx Proxy Manager
Proxy Host anlegen:
- Domain Names: `sync.deinedomain.de`
- Scheme `http`, Forward Hostname/IP `192.168.178.41` (die Adresse des TrueNAS-Servers, auf dem der Container „media-sync-host“ läuft), Forward Port `8088`
- **Block Common Exploits: aus** (er kann bei Dateinamen mit ungewöhnlichen Zeichen fälschlich blockieren; die App
  prüft Eingaben selbst)
- Websockets Support: aus, Cache Assets: aus
- Tab SSL: neues Let's-Encrypt-Zertifikat, „Force SSL“ an, „HTTP/2 Support“ an
- Tab Advanced (große Dateien ohne Zwischenspeicher durchreichen):
  ```
  proxy_buffering off;
  proxy_request_buffering off;
  proxy_read_timeout 3600s;
  proxy_send_timeout 3600s;
  send_timeout 3600s;
  ```

## Router (Fritz!Box)
Portfreigaben TCP 80 und 443 auf den Rechner, auf dem Nginx Proxy Manager läuft (Port 80 braucht Let's Encrypt für
die Zertifikate und ihre Erneuerung).

## Client
Einstellungen: Adresse `https://sync.deinedomain.de`, Token, **Proxy-Feld leer**.

## Prüfen
- Aus dem Internet (z. B. Handy im Mobilfunknetz): `https://sync.deinedomain.de/api/health` zeigt `{"status":"ok",…}`,
  `https://sync.deinedomain.de/login` zeigt „Not Found“.
