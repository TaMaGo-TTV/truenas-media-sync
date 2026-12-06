# Testbetrieb auf einem einzigen Server (Host und Client in einem Container)

Du brauchst keinen zweiten Server. Mit `ROLE=both` ist ein Container Host und Client zugleich. Oben in der Oberfläche
wechselst du mit dem Knopf **Zu Client** / **Zu Host** zwischen beiden. Der Client im Container holt die Dateien vom Host
im selben Container, so wie es später ein echter Client am anderen Standort tut (nur ohne Internet dazwischen).

Der Testcontainer ist ein eigener Container (`media-sync-test`, Port 8099, eigene Einstellungen). Dein echter Host
`media-sync-host` bleibt unberührt.

## Was sich so testen lässt
- Ganzer Ablauf: Freigabe anlegen, Scan, Client mit Token anlegen, verbinden, Ordner wählen, synchronisieren
- Filterregeln, Vorschau, Fortsetzen nach Abbruch, Prüfsummen
- Bandbreitenlimit und Zeitfenster (die Geschwindigkeit des Clients siehst du im Dashboard)
- Token widerrufen und erneuern, Standort-Bindung (der Client im Container meldet sich als `127.0.0.1`)
- Anpassung an die Auslastung: Verbindung zur Fritz!Box und die Anzeige. Hinweis: Der Download im selben Container geht
  nicht über die Leitung, die Fritz!Box sieht ihn nicht. Das Tempo wird deshalb auf den Wert begrenzt, den die Leitung
  ohne fremde Last erlauben würde (etwa 4,4 MB/s bei deiner Leitung). Fremde Last (Plex-Stream) senkt es wie im Betrieb.

Nicht testbar ohne zweiten Standort: die echte Strecke durch das Internet (Nginx Proxy Manager, DDNS, Adresse des Clients).

## Schritt 1: Ordner anlegen
TrueNAS-Weboberfläche → **System → Shell**. Diese beiden Befehle einzeln eingeben:
```
sudo mkdir -p /mnt/DockerApps/docker/data/media-sync-test/config
```
```
sudo mkdir -p /mnt/DockerApps/docker/data/media-sync-test/ziel
```

## Schritt 2: Einen kleinen Quellordner wählen
Such dir einen **kleinen** Ordner aus deinen Daten (eine Serie mit ein paar GB reicht, zum Beispiel einen Ordner in
`/mnt/UpscaledAnime14TB/Animes/`). Die Auflistung zeigt dir, was es gibt:
```
ls /mnt/UpscaledAnime14TB/Animes | head -30
```
Die Größe eines Ordners (ersetze den Namen):
```
du -sh "/mnt/UpscaledAnime14TB/Animes/NAME-DES-ORDNERS"
```
Der Container sieht diesen Ordner nur **lesend** (`:ro`). Prüfsummen werden nur für diesen einen Ordner berechnet.

## Schritt 3: Stack in Dockhand anlegen
1. Dockhand öffnen (`http://192.168.178.41:3080`) → **Stacks** → neuen Stack anlegen.
2. Name: `media-sync-test`.
3. Den Inhalt von `docs/test/stack-testbetrieb.yml` einfügen (zu finden im Repository, siehe unten).
4. Zwei Dinge ändern:
   - `ADMIN_PASSWORD: bitte-aendern` → ein eigenes Passwort
   - `HIER-EINEN-KLEINEN-ORDNER` → der Name des Ordners aus Schritt 2
5. Stack starten (**Deploy**). Er muss den Status „läuft“ bekommen.

Der Inhalt der Datei:
```yaml
services:
  media-sync-test:
    image: ghcr.io/tamago-ttv/truenas-media-sync:latest
    container_name: media-sync-test
    restart: unless-stopped
    environment:
      ROLE: both
      TZ: Europe/Berlin
      ADMIN_PASSWORD: bitte-aendern
      HASH_FILES: "1"
      WATCH_CHANGES: "0"
      SCAN_INTERVAL_HOURS: "0"
    ports:
      - "8099:8000"
    volumes:
      - /mnt/DockerApps/docker/data/media-sync-test/config:/config
      - "/mnt/UpscaledAnime14TB/Animes/HIER-EINEN-KLEINEN-ORDNER:/data/Test:ro"
      - /mnt/DockerApps/docker/data/media-sync-test/ziel:/target
```

## Schritt 4: Öffnen und anmelden
Im Browser `http://192.168.178.41:8099` öffnen und mit dem Passwort aus Schritt 3 anmelden. Oben links steht **Host**,
daneben der Knopf **Zu Client**.

## Schritt 5: Als Host freigeben
1. **Freigaben → Neue Freigabe**: Name `Test`, den Ordner `Test` auswählen, speichern.
2. **Dashboard → Jetzt scannen**. Warten, bis der Scan fertig ist und die Prüfsummen berechnet sind (Anzeige 100 %).
3. **Clients → Neuer Client**: Name `Testclient`, die Freigabe `Test` anhaken, anlegen.
4. Der Token wird **einmal** angezeigt. Kopiere ihn.

## Schritt 6: Als Client verbinden
1. Oben auf **Zu Client** klicken.
2. **Einstellungen → Verbindung zum Host**:
   - **Adresse des Hosts:** `http://127.0.0.1:8000`  (der Port im Container, nicht 8099)
   - **Token:** der kopierte Token
3. **Speichern und testen**. Es müssen alle Stufen grün sein: „Verbunden als Testclient“, „1 Freigabe sichtbar“.

## Schritt 7: Ordner wählen und synchronisieren
1. **Bibliothek**: den Titel mit „Synchronisieren“ anhaken (oder aufs Bild tippen für Staffeln und einzelne Folgen).
2. **Dashboard → Jetzt synchronisieren** (der erste Sync ist immer manuell).
3. Die Dateien landen in `/mnt/DockerApps/docker/data/media-sync-test/ziel/Test/…`. Nachsehen:
   ```
   ls -R /mnt/DockerApps/docker/data/media-sync-test/ziel | head -30
   ```
4. Ein zweiter Sync darf nichts mehr laden („0 Dateien geplant“).

## Weitere Tests
**Bandbreitenlimit:** Zu Host wechseln → **Einstellungen** → Standardlimit `2` → Speichern. Dann beim Client einen
neuen Sync starten (vorher unter **Aktivität** oder im Ziel Dateien löschen). Das Tempo im Dashboard des Clients liegt
bei etwa 2 MB/s. Danach das Limit leeren und speichern: Das Tempo steigt.

**Fortsetzen:** Während ein größerer Download läuft, den Stack in Dockhand stoppen und wieder starten. Der Sync wird
fortgesetzt, die `.part`-Datei bleibt erhalten.

**Standort-Bindung:** Zu Host → **Clients → Testclient → Standort**. Trage `192.168.178.0/24` ein und speichere. Beim
Client **Nur Verbindung testen**: Es muss die Meldung „Standort-Bindung“ kommen. Beim Host steht jetzt „Zuletzt
abgewiesen: 127.0.0.1“ mit dem Knopf **Diese Adresse erlauben**. Klicke ihn, danach klappt der Test wieder.

**Token:** **Clients → Testclient → Token widerrufen**. Der Client meldet, dass der Token abgelehnt wird. **Neuen Token
erzeugen** und beim Client eintragen.

## Metadaten, „Neu“ und Sperre testen (ab Version 0.0.30)
Dafür brauchst du **keinen echten Client**: Der Test-Container ist Host und Client zugleich. Vorher beim Stack **Pull & Redeploy**.

**Metadaten (nur Host):**
1. Oben **Host** wählen → **Einstellungen → Metadaten**.
2. Bei der Freigabe `Test` die Quelle **AniList (Anime)** wählen → **Speichern** → **Jetzt abgleichen**.
3. Ein paar Sekunden warten, Seite mit F5 neu laden. Es steht zum Beispiel „1 gefunden“. Titel ohne Treffer stehen unter „Titel prüfen“.
4. Zu **Client** wechseln → **Bibliothek**: Poster, Name und die Marken „18+“ / „Ecchi“ müssen erscheinen. Tippe aufs Bild für die Info-Seite.

**Neu:**
1. Zu **Host** wechseln und **Dashboard → Jetzt scannen**. Das ist die Ausgangslage (noch nichts ist „neu“).
2. Kopiere eine kleine Datei in den Quellordner (TrueNAS-Shell, Pfade anpassen):
   ```
   sudo cp /pfad/zu/einer/kleinen/datei.mkv "/mnt/UpscaledAnime14TB/Animes/HIER-EINEN-KLEINEN-ORDNER/Neutest.mkv"
   ```
   Der Stack liest den Ordner nur lesend, du legst die Datei von außen an.
3. Dashboard → **Jetzt scannen**, danach etwa 2 Minuten warten (Dateien gelten erst dann als fertig) und nochmal scannen.
4. Zu **Client** → **Neu**: Die neue Datei muss unter „Heute“ stehen.

**Sperre:**
1. Zu **Host** → **Clients → Testclient** → bei „Sperre für 18+ und Ecchi“ ein Häkchen setzen → **Speichern**. Darunter steht, wie viele Titel betroffen sind.
2. Zu **Client** → **Bibliothek**: Der gesperrte Titel muss verschwunden sein, auch bei „Alle“. Häkchen wieder entfernen: Er ist zurück.
   (Gesperrt wird nur, was der Host als 18+ oder Ecchi erkannt hat. Hast du keinen solchen Titel im kleinen Testordner, siehst du keinen Unterschied. Die Zahl „Zurzeit betroffen“ sagt dir, ob es einen gibt.)

## Aufräumen
1. In Dockhand den Stack `media-sync-test` löschen.
2. Die Ordner entfernen:
   ```
   sudo rm -r /mnt/DockerApps/docker/data/media-sync-test
   ```
Dein echter Host und seine Daten werden dadurch nicht verändert.
