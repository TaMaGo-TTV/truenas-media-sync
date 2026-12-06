# CLAUDE.md – TrueNAS Media Sync

Diese Datei beschreibt Ziel, Technik und Arbeitsregeln des Projekts. Claude Code liest sie zu Beginn jeder Session.

## 0. Zielbeschreibung

### Was soll es sein?
Ein selbst gebautes Sync-Programm, mit dem mein TrueNAS-Server (Host) Daten für einen anderen TrueNAS-Server (Client) freigibt. Der Client sucht sich daraus aus, was er braucht, lädt es herunter und hält es aktuell.

### Kernziele
1. **Host gibt frei:** Auf dem Host lege ich fest, welche Ordner freigegeben sind und welcher Client Zugriff bekommt.
2. **Client wählt aus:** Der Client sieht eine Liste der freigegebenen Daten und filtert und wählt aus, was er haben will (Ordner, Dateitypen, Muster).
3. **Sync statt Kopie:** Was schon vorhanden ist, wird nur noch auf Änderungen geprüft. Geladen wird nur, was neu ist oder sich geändert hat.
4. **Einfache Bedienung:** Host und Client haben jeweils eine eigene Web-Oberfläche für ihre Einstellungen.
5. **Läuft in Docker:** Beide Seiten laufen als Container auf TrueNAS und werden über Dockhand (vorher Portainer) verwaltet.
6. **Sicher:** Der Host gibt nur lesend frei, jeder Client braucht einen eigenen Token, und außerhalb des eigenen Netzes läuft die Verbindung entweder über einen VPN-Tunnel (Tailscale/WireGuard) oder direkt über HTTPS (Nginx Proxy Manager) mit Token, der zusätzlich an den Standort des Clients gebunden werden kann.

### Vorgehen
- Schrittweise aufbauen: erst eine Minimalversion (MVP), dann Feature für Feature erweitern.
- Jedes Feature wird getestet, bevor das nächste dazukommt.
- Entwicklung mit Claude Code über ein GitHub-Repo, Updates per „Pull & Redeploy“ in Dockhand.

---

## 1. Technik
- **Backend:** Python 3.12 + FastAPI, Datenbank SQLite
- **Frontend:** wird vom Backend ausgeliefert: Jinja-Templates + HTMX + Tailwind CSS (kein separater Build-Server). Live-Updates (Fortschritt) per Server-Sent Events.
- **PWA:** Manifest + Service Worker → auf Handy/Tablet „zum Startbildschirm hinzufügen“
- **Deployment:** ein Docker-Image, Rolle per Umgebungsvariable `ROLE=host` oder `ROLE=client`. GitHub Actions baut das Image und lädt es nach ghcr.io. Ausgerollt wird per Stack (docker-compose) in Dockhand. Das Image ist privat; Dockhand braucht dafür unter Settings → Registries einen Eintrag für `ghcr.io` mit GitHub-Token (`read:packages`).
- **Tests:** pytest. Jedes Feature bekommt Tests, bevor es als fertig gilt.

## 2. Basis-Features (MVP, Version 0.1)

### Host
1. **Freigaben:** Ordner unter `/data` (read-only gemountet) als Freigabe anlegen, mit Name und Pfad
2. **Indexer:** scannt die Freigaben und speichert Pfad, Größe, Änderungszeit und Hash (xxhash) in SQLite. Ein Hash wird nur berechnet, wenn sich Größe oder Änderungszeit geändert haben. Rescan im Intervall + manuell per Button
3. **Clients:** Clients anlegen, für jeden einen Token erzeugen und widerrufen, festlegen, welche Freigaben ein Client sehen darf
4. **API:** `GET /api/health`, `GET /api/manifest` (nur erlaubte Freigaben), `GET /api/file` (mit HTTP-Range → fortsetzbar). Authentifizierung per Bearer-Token

### Client
1. **Verbindung:** Host-URL + Token eintragen, Button „Verbindung testen“
2. **Durchsuchen:** freigegebene Ordner als Baum ansehen und Ordner zum Sync anhaken
3. **Filterregeln:** Include/Exclude-Muster (z. B. `*.mkv`, `*/Extras/*`), Dateitypen, maximale Größe
4. **Sync-Engine:** Manifest mit der lokalen DB vergleichen und nur neue oder geänderte Dateien laden. Download erst in eine `.part`-Datei, danach umbenennen. Abgebrochene Downloads werden fortgesetzt
5. **Zeitplan:** manuell + Intervall (z. B. alle 6 h)
6. **Aktivität:** laufende Downloads mit Fortschritt, Verlauf, Fehler-Log

### Beide
- Login für die Web-Oberfläche (Admin-Passwort aus einer Umgebungsvariable)
- Docker-Healthcheck, Einstellungen persistent in `/config`

## 3. Ausbaustufen (nach dem MVP)
- **0.2:** Bandbreitenlimit, Sync-Zeitfenster (z. B. nur nachts), Verhalten bei auf dem Host gelöschten Dateien (behalten / löschen / Papierkorb)
- **0.3:** Medien-Modus: Filme/Serien erkennen, Poster-Vorschau, nach dem Sync automatisch die Jellyfin/Plex-Bibliothek aktualisieren
- **0.4:** Benachrichtigungen (z. B. ntfy/Telegram), Hash-Verifikation nach dem Download, Export/Import der Einstellungen
- **0.5:** mehrere Hosts pro Client

## 4. Web-Design (responsive, Mobile-First)

### Breakpoints
| Gerät | Breite | Navigation | Inhalt |
|---|---|---|---|
| Handy | < 640 px | Tab-Leiste unten (max. 5 Icons) | 1 Spalte, Tabellen werden zu Karten |
| Tablet | 640–1024 px | schmale Icon-Leiste links | 2 Spalten |
| PC | > 1024 px | Sidebar links mit Text | 3–4 Spalten, Tabellen |

### Seiten – Host
1. **Dashboard:** Status, letzter Scan, Anzahl Dateien/Größe, verbundene Clients
2. **Freigaben:** Liste + „Neue Freigabe“
3. **Clients:** Liste, Token erzeugen/widerrufen, Freigaben zuweisen
4. **Aktivität:** Zugriffe und Logs
5. **Einstellungen**

### Seiten – Client
1. **Dashboard:** letzter/nächster Sync, laufende Downloads mit Fortschrittsbalken, Button „Jetzt synchronisieren“
2. **Durchsuchen:** PC/Tablet als Baum mit Checkboxen, Handy als Liste mit Antippen zum Öffnen und Checkbox pro Zeile
3. **Regeln:** Filter-Liste
4. **Aktivität:** Verlauf + Fehler
5. **Einstellungen:** Host-Verbindung, Zeitplan

### Design-Regeln
- Dark Mode als Standard, Light Mode umschaltbar
- Touch-Ziele mindestens 44 × 44 px, keine Funktion nur per Hover
- Wichtigste Aktion pro Seite als großer Button (auf dem Handy unten erreichbar)
- Status-Farben: grün = aktuell, blau = läuft, gelb = wartet, rot = Fehler
- Host- und Client-UI nutzen dieselben Komponenten, nur andere Menüpunkte

## 5. Arbeitsregeln für Claude Code
- Kleine Schritte: ein Feature pro Session / Pull Request
- Jedes Feature mit pytest-Tests, Tests müssen grün sein
- Erst die Daten freigeben, ohne Schreibzugriff auf Host-Daten (Mounts `:ro`)
- Erklärungen und Commit-Messages auf Deutsch
- Jede Anleitung für mich mit allen Befehlen und Klicks einzeln ausschreiben (ich habe kaum Linux-Erfahrung)
- Nach jedem Feature: kurze Anleitung, wie ich es in Dockhand teste

## 6. Projektstruktur
```
app/
  entrypoint.py    # Start im Container: wechselt bei PUID/PGID den Benutzer, startet dann die App
  netutil.py       # Herkunft einer Anfrage: echte Adresse hinter dem Proxy, „Heimnetz oder Internet?“,
                   #                  Schutz „Oberfläche nur aus Heimnetz/VPN“
  notify.py        # Benachrichtigungen (ntfy, Telegram): Einstellungen, Senden im Hintergrund, Nachrichtentexte
  notify_routes.py # Einstellungen dazu (Speichern, Testnachricht, Löschen), für Host und Client
  main.py          # FastAPI-App, bindet je nach ROLE die passenden Router ein (ROLE=both: beide Apps + Weiche)
  combined.py      # ROLE=both: Weiche zwischen Host- und Client-App (Cookie mediasync_mode, POST /switch/…)
  config.py        # Einstellungen aus Umgebungsvariablen
  auth.py          # Login (Admin-Passwort), Login-Bremse, Cookie-Schlüssel
  db.py            # SQLite in /config (Schema wird beim Öffnen sichergestellt)
  web.py           # Templates, Menü, /login und /logout (beide Rollen)
  api/health.py    # GET /api/health (beide Rollen, ohne Login)
  host/            # Host: routes.py (Seiten), shares.py (Freigaben), indexer.py (Scan + xxhash),
                   #       watcher.py (Änderungserkennung: Dateisystem-Überwachung + Ruhezeit),
                   #       clients.py (Clients, Tokens), locations.py (Standort-Bindung), client_routes.py (Seiten), api.py (Bearer-API),
                   #       bandwidth.py (Bandbreitenlimit, Zeitfenster), adaptive.py (Anpassung an die Auslastung der Fritz!Box),
                   #       metadata.py + metadata_routes.py (Poster/Angaben von AniList und TMDB),
                   #       settings_routes.py (Seite „Einstellungen“), accesslog.py + activity_routes.py (Seite „Aktivität“)
  client/          # Client: routes.py (Dashboard), settings_routes.py (Einstellungen),
                   #         connection.py (Host-Adresse/Token speichern, Verbindung testen),
                   #         hostapi.py (Abfragen beim Host), browse_routes.py + selection.py (Durchsuchen,
                   #         Auswahl), rules_routes.py + rules.py (Regeln, Filter), plan.py (Vorschau),
                   #         sync.py (Sync-Engine), syncstore.py (Sync-Zustand/Protokoll), sync_routes.py
                   #         (Start/Abbruch/Fortschritt, Aktivität, Zeitplan), kv.py (Einstellungen)
  templates/       # Jinja-Templates (base.html, login.html, host/, client/)
  static/          # app.css (Mobile-First, Farbschemas), theme.js (Schema wählen, merkt sich der Browser), pwa.js, icons/ (App-Icon)
docs/vpn/          # VPN (Tailscale): Stack-Vorlagen für Host und Client, Zugriffsregeln, Anleitung
docs/nginx/        # Direkte HTTPS-Verbindung über Nginx Proxy Manager (ohne VPN)
docs/benachrichtigungen/ # ntfy und Telegram einrichten
docs/metadaten/    # AniList/TMDB für Poster, Beschreibung, 18+ und Ecchi einrichten
docs/test/         # Testbetrieb auf einem einzigen Server (ROLE=both): Stack-Vorlage und Anleitung
tests/             # pytest-Tests
Dockerfile
docker-compose.yml # Beispiel-Stack für Dockhand/Portainer
.github/workflows/ci.yml  # Tests + Image nach ghcr.io
```

## 7. Umgebungsvariablen
| Variable | Bedeutung |
|---|---|
| `ROLE` | `host`, `client` oder `both` (Pflicht). `both`: ein Container ist Host und Client zugleich, die Oberfläche schaltet um (Knopf „Zu Client“/„Zu Host“ oben). `/api/…` gehört immer dem Host. Nützlich zum Testen auf einem einzigen Server (`docs/test/`) |
| `ADMIN_PASSWORD` | Passwort der Weboberfläche. Ohne Passwort ist keine Anmeldung möglich |
| `SECRET_KEY` | optional, signiert die Login-Cookies. Sonst wird `/config/secret_key` erzeugt |
| `CONFIG_DIR` | Standard `/config` (Datenbank, Schlüssel) |
| `DATA_DIR` | Standard `/data` (Host: Daten nur lesend; Client: Ziel). Bei `ROLE=both` nur die Daten des Hosts |
| `TARGET_DIR` | Nur `ROLE=both`: Ziel des Clients, Standard `/target` (muss als Volume eingebunden sein, sonst meldet der Client es). Der Client schreibt nie nach `DATA_DIR` |
| `PORT` | Standard `8000` im Container |
| `SCAN_INTERVAL_HOURS` | Host: Pause zwischen automatischen Scans, Standard `24`, `0` = nur manuell. Der erste Scan ist immer manuell |
| `HASH_FILES` | Host: `1` (Standard) berechnet Prüfsummen, `0` scannt nur die Dateiliste |
| `WATCH_CHANGES` | Host: `1` (Standard) scannt automatisch, wenn neue/geänderte Dateien erkannt werden, `0` = aus |
| `WATCH_SETTLE_SECONDS` | Host: so viele Sekunden Ruhe nach der letzten Änderung, bevor gescannt wird (Standard `60`) |
| `HASH_WORKERS` | Host: Prüfsummen parallel. `0` (Standard) = ein Arbeiter je Datenträger/Pool, `1` = nacheinander, `N` = höchstens N (max. 4) |
| `MIN_FREE_GB` | Client: so viel Platz (GB) muss auf dem Ziel nach einem Download noch frei bleiben (Standard `1`) |
| `PUBLIC_URL` | Host: Adresse, unter der Clients den Host erreichen (z. B. `http://100.x.y.z:8088`). Wird beim neuen Token angezeigt |
| `PUID` / `PGID` | Beide Rollen: Benutzer-/Gruppennummer, unter der die App läuft (PGID fehlt = PUID). Ohne PUID läuft sie als root. Übergeben wird nur der Konfigurationsordner, nie `/data`; der Benutzer braucht dort die Rechte (Host: lesen, Client: schreiben). Gilt NICHT für den Tailscale-Container |
| `UI_ALLOW_PUBLIC` | `1` erlaubt die Weboberfläche auch aus dem Internet. Standard `0`: aus dem Internet nur `/api/…`, Oberfläche nur aus Heimnetz/VPN/lokal |
| `UMASK` | optional, z. B. `002`: neue Dateien sind für die Gruppe beschreibbar |
| `TZ` | Zeitzone für Anzeigen, z. B. `Europe/Berlin` |

## 8. Stand der Umsetzung
- Grundgerüst, `/api/health`, CI und Image-Build: fertig
- Login für die Weboberfläche, Freigaben im Host (Anlegen, Ordner-Auswahl, Entfernen): fertig
- Indexer (Host): fertig. Scan der Metadaten, danach Prüfsummen (xxh3-64) nur für neue/geänderte Dateien,
  im Hintergrund mit Fortschritt, abbrechbar und fortsetzbar. Schutz: Bei nicht lesbaren oder
  plötzlich leeren Freigaben wird nichts aus dem Index gelöscht (wichtig für spätere Löschregeln)
- Änderungserkennung (Host): fertig. Überwacht die Freigaben per Dateisystem-Ereignissen (watchfiles/inotify),
  wartet auf Ruhe (Upload fertig) bzw. höchstens 30 Min., scannt dann nur die betroffenen Freigaben.
  Fällt zurück auf Abfrage alle 60 s, wenn die Überwachung nicht klappt. Sieht nur Änderungen über dieses
  System (SMB/NFS/Apps), nicht `zfs receive`/Rollback; dafür bleibt der Scan im Intervall. Der erste Scan
  ist immer manuell; nach „Abbrechen“ sind automatische Scans 10 Min. pausiert
- Clients und Tokens (Host): fertig. Client anlegen, Token wird nur einmal angezeigt und nur als
  SHA-256-Wert gespeichert, neuer Token (alter ungültig), Widerruf, Freigaben je Client zuweisen.
  API-Anmeldung per `Authorization: Bearer <Token>`; `GET /api/me` zeigt Client und erlaubte Freigaben.
  Falsche Tokens: nach 10 Fehlversuchen pro IP 1 Minute Sperre
- Download-API (Host): fertig. `GET /api/manifest` (ohne Parameter: erlaubte Freigaben mit Zahlen; mit
  `share`, `after`, `limit`: Dateiliste seitenweise) und `GET/HEAD /api/file?share=<id>&path=<pfad>` mit
  HTTP-Range (fortsetzbar). Angeboten werden nur Dateien aus dem Index, die fertig sind: seit
  `READY_MIN_AGE_SECONDS` (120 s) unverändert und, falls HASH_FILES=1, mit Prüfsumme. Die Datei wird vor
  dem Senden gegen den Index geprüft (Größe/Zeit; Symlink-Tausch); bei Abweichung 409. Fremde oder
  unbekannte Freigaben antworten gleich mit 404. Nur lesend (Schreib-Methoden: 405)
- Client-Verbindung: fertig. Einstellungen: Host-Adresse + Token, „Speichern und testen“ / „Nur Verbindung
  testen“ / entfernen. Test in Stufen: Host erreichbar und wirklich ein Host (`/api/health`, ohne Token),
  Token gültig (`/api/me`), Dateiliste abrufbar (`/api/manifest`); verständliche Meldungen bei Zeitüberschreitung,
  abgelehnter Verbindung, unbekanntem Namen, Zertifikatsproblemen, falschem Token, Client statt Host.
  Ergebnis wird gespeichert und im Dashboard gezeigt (Freigaben mit Dateizahl/Größe). Der Token liegt im
  Klartext in der Datenbank unter /config (der Client muss ihn senden können), wird aber nie angezeigt
  (nur die letzten 4 Zeichen). Tabelle `host_connections` ist für mehrere Hosts (Stufe 0.5) vorbereitet
- Host `GET /api/tree?share=&path=`: Unterordner (mit Zahl/Größe aller Dateien darunter) und Dateien direkt im
  Ordner, aus dem Index (nur fertige Dateien). Ordnergrenzen per Bereichsabfrage auf `path` („a/“ bis „a0“),
  damit „Serie“ nicht „Serie 2“ miterfasst
- Client „Durchsuchen“: fertig. Freigaben und Ordner des Hosts als Liste mit Kästchen (Tippen aufs Kästchen
  wählt, auf den Namen öffnet). Zustände: ausgewählt / über übergeordneten Ordner / enthält Auswahl. Wer einen
  übergeordneten Ordner wählt, ersetzt die Auswahlen darunter. Ausgewählt werden Ordner (rekursiv), die Auswahl
  hängt nicht an der Verbindung (Adresswechsel LAN -> VPN behält sie). Bewusste Abweichung: Auf dem PC gibt es
  vorerst dieselbe Listenansicht statt eines aufklappbaren Baums (das braucht HTMX)
- Client „Regeln“: fertig. Muster (Einschließen/Ausschließen), Dateitypen, maximale Größe. Reihenfolge der
  Prüfung: Ausschließen -> Dateityp -> Größe -> Einschließen (Ausschließen gewinnt immer). Muster ohne „/“ passen
  auf Datei- oder Ordnernamen, mit „/“ auf den Pfad ab der Freigabe; Groß-/Kleinschreibung egal. „Vorschau
  berechnen“ holt die Dateilisten vom Host und zeigt, was geladen würde (ohne etwas zu laden). Dieselben
  Bausteine (hostapi, selection, rules.Filter) nutzt später die Sync-Engine
- Sync-Engine (Client): fertig. Plan (Dateilisten vom Host + Auswahl + Regeln gegen den lokalen Stand),
  dann Laden Datei für Datei. Ziel: `<DATA_DIR>/<optionaler Unterordner>/<Freigabename>/<Pfad>`.
  Download in `<Name>.part`, danach Größe und Prüfsumme (xxh3-64, falls der Host eine hat) prüfen, erst dann
  umbenennen und die Änderungszeit des Hosts setzen. Fortsetzen per HTTP-Range, aber nur wenn das
  .part-Stück zur selben Version gehört (Tabelle `downloads`); sonst von vorn. Pro Datei 3 Wiederholungen
  mit Pause; 3 gescheiterte Dateien in Folge, ungültiger Token oder voller Speicher beenden den Lauf.
  Bei falscher Prüfsumme einmal neu laden. Dem Host wird nicht vertraut: Pfade mit „..“, absolute,
  Rückwärtsstriche, NUL, Namen auf „.part“ und alles, was über Verknüpfungen aus dem Ziel herausführt,
  werden abgelehnt. Vorhandene lokale Dateien ohne Eintrag werden nur übernommen, wenn sie gleich sind, sonst
  bleiben sie unangetastet (Konflikt im Protokoll); gelöschte oder abgeschnittene lokale Dateien werden neu
  geladen. Gelöschte und umbenannte Dateien siehe „Löschverhalten und Umbenennen“. Zeitplan: Intervall in den
  Einstellungen, der erste Sync ist immer manuell, nach Neustart wird ein unterbrochener Sync fortgesetzt.
  Pull-vorgezogen aus Stufe 0.4: Prüfsummen-Kontrolle nach dem Download
- VPN (Tailscale): Die App selbst bleibt VPN-neutral. Der Client kann seine Anfragen über einen optionalen
  Proxy (`socks5://…`, Feld in den Einstellungen, Spalte `host_connections.proxy`) schicken; Namen löst der Proxy
  auf (wie Tailscale es tut). Fehlermeldungen unterscheiden „Proxy nicht erreichbar“ und „Proxy erreicht den Host
  nicht“ (mit Hinweis, wenn in der Adresse der Port fehlt; Tailscale meldet jeden Fehlschlag als „General SOCKS
  server failure“). Vorlagen in `docs/vpn/`: Tailscale-Container im Userspace-Modus, kein /dev/net/tun und keine Rechte
  nötig (am Server ändert sich nichts). Host: Tailscale reicht Port 8088 aus dem VPN an die App weiter
  (`TS_SERVE_CONFIG`, TCP-Weiterleitung). Client: `TS_SOCKS5_SERVER`. Zugriffsregeln: Tag `mediasync-client`
  darf nur `mediasync-host:8088`. Mit Tests geprüft: der Proxy-Weg (echter SOCKS5-Testserver), die Vorlagen
  (gültig, Ports passen). NICHT geprüft: Tailscale selbst (Container-Variablen, TCP-Weiterleitung, Namen im VPN)
- Geschwindigkeitstest: Host `GET /api/speedtest?size=` (Zufallsdaten aus dem Arbeitsspeicher, max. 64 MB, mit
  Token). Client „Einstellungen → Geschwindigkeitstest“ misst (1) den Weg ohne Festplatte und (2) ein Stück einer
  echten Datei an zufälliger Stelle (der Zwischenspeicher soll das Ergebnis nicht verfälschen), je höchstens 8 s,
  und erklärt die Zahlen. Rate wird ab dem ersten Byte gerechnet. Die Festplatte gilt nur als Bremse, wenn sie
  langsamer als der Weg UND unter 30 MB/s ist. Dritte Messung: 4 gleichzeitige Verbindungen (Raten addiert); ab
  Faktor 1,4 gegenüber einer Verbindung lohnen sich mehrere gleichzeitige Downloads (noch nicht gebaut)
- Direkte Verbindung über Nginx Proxy Manager (`docs/nginx/`): HTTPS mit Token, ohne VPN. Schutz in `netutil.py`:
  Die echte Adresse des Anrufers ist der LETZTE Eintrag von `X-Forwarded-For` (vom Proxy angehängt, nicht
  fälschbar); Proxy-Header ohne `X-Forwarded-For` zählen als Internet. Aus dem Internet ist nur `/api/…` erreichbar
  (alles andere: 404, nicht einmal eine Sitzung). „Privat“ ist eine feste Liste (10/8, 172.16/12, 192.168/16, 127/8,
  169.254/16, Tailscale 100.64/10, ::1, fe80::/10, fc00::/7), nicht Pythons `is_private` (das zählt auch Test- und
  reservierte Bereiche). Login- und Token-Sperre laufen je echter Anrufer-Adresse
- Standort-Bindung (Host): fertig. Pro Client eine Liste erlaubter Adressen, Netze (CIDR, mindestens /16 bzw. /32
  bei IPv6) oder Namen (DDNS, Auflösung 60 s zwischengespeichert, bei DNS-Ausfall gilt die letzte Antwort höchstens
  1 h). Ohne Eintrag keine Einschränkung, mit Eintrag gilt nur die Liste; Unklares (Name nicht auflösbar, Adresse
  unlesbar, Proxy ohne X-Forwarded-For) gilt als nicht erlaubt. Maßgeblich ist die echte Anruferadresse
  (`netutil.client_ip`). Gültiger Token von falscher Adresse: HTTP 403 (zählt zur Sperre nach 10 Fehlversuchen),
  `last_ip` / `blocked_ip` werden gemerkt; die Client-Seite im Host bietet „Diese Adresse erlauben“. Der Client
  erklärt 403 als Standort-Bindung (Verbindungstest, Abfragen, Sync, Geschwindigkeitstest)
- Bandbreitenlimit (Host, Stufe 0.2, klassische Version): fertig. Seite „Einstellungen“: Standardlimit (MB/s,
  1 MB/s = 1024² Byte/s wie im Geschwindigkeitstest; leer/0 = unbegrenzt, mindestens 0,05) und Zeitfenster
  (Wochentage, von/bis, Limit; über Mitternacht möglich, gilt ab dem Starttag; bei Überlappung gilt das oberste;
  höchstens 20). Zeit nach `TZ`. Das Limit gilt für alle Clients zusammen (gemeinsame Warteschlange, `Throttle`),
  wird beim Senden in `ThrottledFileResponse` durchgesetzt (Range bleibt erhalten), wirkt sofort auch auf laufende
  Downloads (Einstellung 5 s zwischengespeichert, Speichern setzt sie sofort zurück). Der Geschwindigkeitstest ist
  ausgenommen. Die Seite zeigt das aktuell gültige Limit und die Sendegeschwindigkeit der letzten 5 s.
- Anpassung an die Auslastung (Host, Stufe 0.2): fertig. Der Host liest alle 2 s per UPnP (`GetAddonInfos`,
  Port 49000, nur lesend, ohne Passwort; in der Fritz!Box muss „Statusinformationen über UPnP übertragen“ an sein)
  den 64-Bit-Zähler der gesendeten Bytes und die Upload-Geschwindigkeit der Leitung. Upload der anderen =
  Zähler-Unterschied/Zeit − eigener Upload × 1,05 (Köpfe). Erlaubt für Media Sync = (Leitung × (1 − Reserve) −
  Upload der anderen) / 1,05, nie unter der Mindestgeschwindigkeit (Standard 0,5 MB/s, Reserve 15 %). Anstieg
  der anderen wirkt sofort, Abfall nur nach und nach (Faktor 0,7 je Messung). Das feste Limit (Standard/Zeitfenster)
  bleibt Obergrenze, es gilt das niedrigere. Ohne frische Messung (länger als 20 s) gilt die Mindestgeschwindigkeit.
  Zähler-Rücksetzung (Neustart der Box) wird übersprungen, 32-Bit-Zähler älterer Boxen laufen über. Adresse der
  Fritz!Box: nur Heimnetz-IPv4 oder `fritz.box`. Mit einem echten Serverstart gegen eine Fritz!Box-Attrappe geprüft
  (Fremd-Upload 0 → 4,38 MB/s, 3 MB/s → 1,52 MB/s). Mit einer echten Fritz!Box im Dauerbetrieb noch nicht
- Gemeinsamer Betrieb `ROLE=both`: fertig. Zwei vollständige Apps (Host, Client) im selben Prozess mit gemeinsamer
  Konfiguration, Datenbank und Anmeldung (gleicher Cookie-Schlüssel, gemeinsame Passwort-Bremse). Eine Weiche
  (`combined.py`) schickt `/api/…` immer an den Host, alles andere an die gewählte Oberfläche (Cookie
  `mediasync_mode`, Standard Host). `POST /switch/host|client` schaltet um (aus dem Internet: 404). Der Host liest
  `DATA_DIR` (`:ro`), der Client schreibt nach `TARGET_DIR`. Beide Dienste (Indexer, Sync-Planer, Fritz!Box-Messung)
  starten und stoppen zusammen. Ohne eingebundenes `TARGET_DIR` meldet der Client den Fehler (das Image legt `/target`
  bewusst nicht an). Mit echtem Server geprüft: ein Container gibt frei, der Client lädt sich selbst
- Löschverhalten und Umbenennen (Client, Stufe 0.2): fertig. Einstellung (Client → Einstellungen): Behalten
  (Standard) / In den Papierkorb / Sofort löschen; Papierkorb `<Ziel>/.papierkorb/<JJJJ-MM-TT>/<Freigabe>/<Pfad>`
  (neben den Freigabe-Ordnern, nicht darin), nach 30 Tagen (einstellbar) endgültig geleert, auch im Modus Behalten.
  Host: `GET /api/manifest?share=&all=1` liefert zusätzlich Dateien, die noch nicht fertig sind (`ready: false`,
  Antwort enthält `all: true`); ein Host ohne das gilt als „zu alt“: dann wird nichts erkannt, der Sync läuft normal.
  „Gelöscht“ = die Datei steht in `local_files` (der Client hat sie selbst geladen), fehlt in der vollständigen
  Liste des Hosts, ist noch ausgewählt und passt zu den Regeln. Abwählen von Ordnern oder neue Regeln löschen
  nichts. Nur lokal unveränderte Dateien (gleiche Größe) werden entfernt; eigene Dateien nie. Umbenennen auf dem
  Host zählt NICHT als Löschen: eine neue Datei mit gleicher Größe und Prüfsumme (ohne Prüfsumme: Größe und
  Änderungszeit) wie eine verschwundene wird lokal verschoben statt neu geladen (in jedem Modus, auch ganze Ordner;
  jede lokale Datei nur einmal zugeordnet, Ziel nie überschrieben, sonst normaler Download). Solange der Host unter dem neuen Namen noch die
  Prüfsumme berechnet (Eintrag `ready: false` mit gleicher Größe und Änderungszeit), wird die verschwundene Datei
  nicht entfernt, sondern zurückgestellt. Schutz: werden in einer
  Freigabe mehr als 20 % (einstellbar) der geladenen Dateien und mindestens 10 auf einmal entfernt, pausiert das
  Entfernen mit Warnung; Dashboard-Knopf „Trotzdem entfernen“ (`confirm_deletions`). Entfernt wird erst nach den
  Downloads und nur bei fehlerfreiem, nicht abgebrochenem Lauf. „Vorschau: Was wird beim nächsten Sync umbenannt oder entfernt?“
  (`/settings/deletions/preview`) verändert nichts. Mit echtem Host (Indexer, echtes Umbenennen auf der Platte) geprüft
- Sync-Zeitfenster (Client, Stufe 0.2): fertig. Einstellungen → Zeitplan: „Automatische Syncs nur in diesem
  Zeitfenster“ mit Wochentagen und von/bis (auch über Mitternacht, gilt ab dem Starttag; gleiche Bausteine wie das
  Bandbreitenlimit des Hosts), Zeit nach `TZ`. Außerhalb startet der Planer nichts. Läuft ein automatischer Sync
  („Zeitplan“), wenn das Fenster zu Ende geht, hält ihn der Planer an (Prüfung alle 30 s; `.part`-Stücke bleiben),
  Status „pausiert“; im nächsten Fenster geht es sofort dort weiter, wo es aufgehört hat. Von Hand gestartete Syncs
  ignorieren das Fenster und laufen durch. Der erste Sync bleibt immer manuell. Das Dashboard zeigt das Fenster und
  den nächsten Start (an das Fenster angepasst). Ungültige Eingaben speichern nichts (auch nicht den Abstand)
- Host-Aktivität (Host): fertig. Seite „Aktivität“ (Menüpunkt): gerade gesendet; je Client Status, zuletzt verbunden
  (Adresse), heute und in den letzten 7 Tagen geladene Menge und Dateien (Tabelle `traffic_daily`, 90 Tage, Datum nach
  `TZ`); Zugriffe (Tabelle `access_log`, die letzten 5.000, Filter Alles / Downloads / Abgewiesen) und die letzten
  Scans. Protokolliert werden: Downloads (am Ende, mit der wirklich gesendeten Menge, „abgebrochen“ bei Teilmengen,
  nicht bei HEAD), abgerufene Dateilisten, abgewiesene Versuche (falscher/widerrufener Token, falscher Standort mit
  Clientname) und Sperren. Gleiche abgewiesene Versuche innerhalb von 10 Minuten werden zu einem Eintrag mit Zähler
  (×N) zusammengefasst, damit Rauschen aus dem Internet das Protokoll nicht verdrängt; Anfragen ganz ohne Token werden
  nicht protokolliert, Token selbst nie. Ein Fehler im Protokoll stört nie die eigentliche Anfrage.
  Dabei behoben (seit 0.0.17): Legt der Empfänger mitten im Download auf, merkte der Host das nicht (uvicorn verwirft
  die Daten still, `FileResponse` achtet nicht darauf) und „sendete“ bis zum Dateiende weiter. Das hielt Plätze im
  gemeinsamen Bandbreitenlimit besetzt. `ThrottledFileResponse` hört jetzt auf das Auflegen und hört sofort auf
- Benachrichtigungen (Stufe 0.4): fertig. Einstellungen → Benachrichtigungen (Host und Client): Dienst Aus / ntfy
  (Server, Thema mit zufälligem Vorschlag, optional Zugangs-Token; Nachricht als JSON an den Server) / Telegram
  (Bot-Token, Chat-ID), Name in den Nachrichten, Ereignisse je Rolle, „Testnachricht senden“, „Alles löschen“.
  Client meldet: Sync mit Fehlern, Löschungen pausiert, Sync fertig (nur bei Änderungen / immer / nie; Abbruch,
  Pause und Neustart schweigen). Host meldet: abgewiesene Zugriffe (je Absender und Grund höchstens 1/Stunde, insgesamt
  höchstens 6/Stunde), fehlgeschlagene Scans (höchstens alle 6 Stunden). Versand im Hintergrund (Warteschlange,
  zweimal Wiederholung bei vorübergehenden Fehlern, keine bei falschen Zugangsdaten), Ergebnis in `notify_settings`
  (`last_result`). Nachrichten enthalten nie Dateinamen, Pfade oder Tokens; Fehlermeldungen nennen nie ein Token;
  Weiterleitungen werden nicht verfolgt; Tokens werden nie angezeigt (nur die letzten 4 Zeichen). Gemeinsame Tabelle
  `notify_settings` (bei `ROLE=both` teilen sich Host und Client die Zugangsdaten; Ereignisse bleiben je Rolle).
  Ein Fehler im Versand stört nie Sync, Scan oder Antwort. Mit Attrappen für ntfy/Telegram geprüft, NICHT mit den
  echten Diensten
- Neugestaltung Phase 1a (0.0.24): fertig. Entwurf: Demos in der Design-Leinwand (Sitzung vom 05.12.2026). Neues
  App-Icon (zwei Server + Pfeil nach unten, weiß auf Indigo-Violett) als Favicon (SVG, PNG 16/32, ICO), Apple-Touch-Icon
  und Manifest (`/manifest.webmanifest`, ohne Login, Icons 192/512) mit Mini-Service-Worker (`/sw.js`, speichert nichts) –
  dadurch „Zum Startbildschirm hinzufügen“. Farbschemas Mitternacht (Standard), OLED, Wald, Violett, Bernstein, Hell:
  Einstellungen → Darstellung (Host und Client), gemerkt je Browser (localStorage `theme`). Neues Aussehen (Karten,
  Seitenleiste mit Logo).
- Neugestaltung Phase 1b (0.0.25): fertig. Ringdiagramme (`app/charts.py`, `templates/_charts.html`): Host-Dashboard
  Prüfsummen (Ring) und Speicher je Freigabe (Kreis, höchstens 4 Teile, Rest „Weitere“), Client-Dashboard Speicher am Ziel
  (belegt in %, gelb ab 85 %, rot ab 95 %). Einstellungen in Tabs (`tabs.js`: Abschnitte `.tabpane`; ohne Skript alles
  untereinander; Sprungmarken wie `#geloescht` öffnen den richtigen Tab; letzter Tab wird je Sitzung gemerkt). Host-Aktivität:
  Scans stehen über den Zugriffen, die Zugriffe liegen in einer Box mit eigener Bildlaufleiste. NOCH NICHT: Danach
  Bibliothek/Neu/Metadaten/Automatik (MyAnimeList zuerst, dann AniList; eigene Zielordner je Tag wie „Anime R“)
- Neugestaltung Phase 2 (0.0.27): fertig. Client „Bibliothek“ (`/library`, `library_routes.py`) ersetzt die Menüpunkte
  „Durchsuchen“ und „Regeln“: jeder oberste Ordner einer Freigabe ist ein Titel (Kachel mit Platzhalter-Poster in stabiler
  Farbe je Name, Dateizahl, Größe), Suche, Filter „Nur ausgewählte“ und je Freigabe, Knopf „Synchronisieren“ je Titel (nutzt
  dieselbe Auswahl wie bisher, `selections`). Tippen aufs Bild öffnet „Ordner und Dateien“ (`/browse`, Dateien jetzt offen
  sichtbar). Regeln (`/rules`) bleiben als Seite erreichbar (Link in der Bibliothek), nur nicht mehr im Menü. Noch keine
  Poster/Tags (Phase 4). Dieselbe Auswahl und derselbe Sync wie vorher: nichts am Sync geändert
- Neugestaltung Phase 3 (0.0.28): fertig. Host: Spalte `files.added_at` (UTC, wann die Datei zum ersten Mal gesehen
  wurde). Der erste vollständige Scan einer Freigabe ist die Ausgangslage (NULL = nicht „neu“; Merker `baseline_share_<id>`
  in `host_settings`, ein abgebrochener erster Scan zählt noch nicht), ebenso alles, was schon vor dem Update da war.
  `GET /api/new?days=30` (1–90; nur Freigaben des Clients, nur fertige Dateien, neueste zuerst, höchstens 5.000, `truncated`).
  Client: Menüpunkt „Neu“ (`/new`, `new_routes.py`, `news.py`): neue Dateien werden zu Titeln gruppiert (oberster Ordner;
  Datei direkt in der Freigabe = eigener Titel; zweiter Ordner = Staffel), nach Heute/Gestern/Diese Woche/Älter (Zeitzone TZ),
  Zeitraum 30/7/1 Tage, „Nur, was ich noch nicht habe“. Auswahl je Titel: einzelne Folgen (Auswahl der Datei, einmalig),
  Staffel (Auswahl des Staffel-Ordners = Abonnement: spätere Folgen kommen mit), Serie/Film (Titel-Ordner). Das sind dieselben
  `selections` wie in der Bibliothek (ein Eintrag darf jetzt auch eine einzelne Datei sein; `covers()` und der Sync
  verstehen das schon). Rückgängig nimmt genau diese Einträge heraus, nie Einträge eines größeren Ordners. Der Client holt
  die Liste bei jedem Klick neu vom Host und vertraut keinen Pfaden aus dem Formular. Ein Host ohne `/api/new` gilt als „zu alt“.
  Mit echtem Host und echtem Client geprüft (Ausgangslage, neue Folge, Staffel abonnieren, Sync lädt nur diese Staffel).
  Noch ohne Zähler am Menüpunkt
- Einzelne Dateien wählen (0.0.29): fertig. In „Ordner und Dateien“ hat jede Datei ein Kästchen (Auswahl der Datei, zum
  Beispiel nur eine Folge). Gleiche Regeln wie bei Ordnern: unter einem gewählten Ordner „geerbt“, ein gewählter Ordner
  ersetzt Dateiauswahlen darunter, der Titel in der Bibliothek zeigt „Teilweise gewählt“
- Neugestaltung Phase 4a (0.0.30): fertig. Host holt Angaben zu Titeln (oberster Ordner einer Freigabe) von AniList
  (Anime, kein Schlüssel, liefert `isAdult` und das Genre „Ecchi“) oder TMDB (Filme/Serien, kostenloser Schlüssel, liefert
  FSK/Altersfreigabe; 18+ = Filmflag `adult`, FSK 18 oder US NC-17). Quelle je Freigabe (Einstellungen → Metadaten), Tabelle
  `media_titles`, Poster in `/config/posters/` (nur von den beiden Dienst-Adressen, nur echte Bilder, höchstens 3 MB).
  Zuordnung nach Namensähnlichkeit (Mindestwert 0,72; Ordnername als Anfang des Titels zählt 0,85; Hauptnamen vor Synonymen;
  Jahr aus „(2019)“ hilft; bei Gleichstand gilt die Reihenfolge des Dienstes), von Hand korrigierbar (Suchbegriff oder ID,
  Von-Hand-Treffer werden nie überschrieben). Hintergrunddienst prüft alle 10 Minuten auf Neues; gefunden: nach 90 Tagen
  erneut, nichts passendes: nach 7 Tagen, Fehler: nach 1 Stunde; bei „bremst“/„nicht erreichbar“/falschem Schlüssel bricht der
  Durchlauf ab. Schnittstellen: `GET /api/meta?share=` (gefundene Titel mit Name, Jahr, Beschreibung, Genres, Altersfreigabe,
  adult, ecchi) und `GET /api/poster?share=&title=`. Der TMDB-Schlüssel steht nie in Meldungen (nur letzte 4 Zeichen).
  Mit dem ECHTEN AniList geprüft (Treffer, Tags, Poster); TMDB nur mit Attrappe nach der Dokumentation, NICHT mit echtem
  Schlüssel. Phase 4b (Client zeigt Poster/Tags/Info, 18+ ausblenden) und 4c (Sperre je Client am Host) folgen
- Neugestaltung Phase 4b (0.0.31): fertig. Client zeigt die Angaben des Hosts: Bibliothek mit Poster, Name vom Dienst, Tags
  „18+“ (rot) und „Ecchi“ (violett); Suche findet auch über den Ordnernamen. Schalter „18+ ausblenden“ / „Ecchi ausblenden“
  (`client_settings` hide_adult/hide_ecchi; nur sichtbar, wenn der Host Angaben liefert; bereits gewählte Titel bleiben
  sichtbar; gilt auch in „Neu“). Poster holt der Client über `GET /poster` (der Browser hat keinen Token; nur echte Bilder
  ≤ 3 MB; ein Host ohne Angaben/älterer Host: Platzhalter statt Poster). Neue Info-Seite `/title?share=&title=`: Poster,
  Name, Jahr, Altersfreigabe, Genres, Beschreibung, ganzen Titel wählen, Staffeln mit Kästchen, Link zu allen Dateien.
  Das 18+ Ausblenden ist nur eine Ansicht des Clients. Eine Sperre am Host je Client folgt in 4c
- Neugestaltung Phase 4c (0.0.32): fertig. Sperre je Client am Host: Client-Seite → „Sperre für 18+ und Ecchi“ (Spalten
  `clients.block_adult` / `block_ecchi`). Für einen gesperrten Client sind Titel (oberster Ordner), die der Host als 18+ bzw.
  Ecchi erkannt hat, unsichtbar UND nicht ladbar: `/api/manifest` (Liste, Zahlen, auch `all=1`), `/api/tree` (Ordner fehlt,
  darin 404), `/api/file` (404 wie „gibt es nicht“), `/api/new`, `/api/meta`, `/api/poster`. Umsetzung: `blocked_folders()` +
  `block_sql()` (Namen als Wert über `json_each`, nie in SQL eingesetzt). Titel ohne Treffer und Dateien direkt in der
  Freigabe sind nie gesperrt. Wirkt sofort und gilt je Client. Achtung: Hat der Client gesperrte Titel schon geladen, sieht er
  sie als auf dem Host gelöscht (Behalten: bleiben; Papierkorb/Sofort löschen: werden entfernt; der Schutz „mehr als 20 %“
  greift). Hinweis steht in der Oberfläche
- Prüfsummen laufen parallel je Datenträger (Pool). Engpass ist das Lesen der Platten, nicht CPU/RAM
  (xxh3 schafft ~11 GB/s je Kern, eine HDD ~0,2 GB/s)
- Fortschritt wird vorerst per Abfrage alle 2 s aktualisiert (kein SSE); Wechsel auf SSE/HTMX später möglich
- Bewusste Abweichung: Das Design ist vorerst eigenes CSS statt Tailwind und ohne HTMX
  (Formulare mit Weiterleitung). HTMX und Fortschritts-Updates kommen mit dem Sync.
- MVP-Funktionen (Version 0.1) sind komplett, das VPN ist eingerichtet, sobald der Test mit Tailscale bestanden ist.
  Danach Stufe 0.2 (Bandbreitenlimit, Zeitfenster, Verhalten bei auf dem Host gelöschten Dateien)

## 9. Lokale Befehle
- Abhängigkeiten: `pip install -r requirements-dev.txt`
- Tests: `pytest`
- Starten: `ROLE=host ADMIN_PASSWORD=test CONFIG_DIR=./config DATA_DIR=./data uvicorn app.main:app --reload --port 8000`
