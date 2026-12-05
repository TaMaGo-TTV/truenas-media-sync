# Benachrichtigungen aufs Handy (ntfy oder Telegram)

Host und Client können dir eine Nachricht schicken, damit du nicht nachsehen musst. Beides geht auf der Seite
**Einstellungen → Benachrichtigungen**, getrennt für Host und Client.

## Was gemeldet wird
**Client**
- Ein Sync ist mit Fehlern beendet worden oder fehlgeschlagen (mit dem Grund, ohne Dateinamen)
- Löschungen wurden pausiert (der Schutz bei vielen Löschungen hat angeschlagen)
- Ein Sync ist fertig, einstellbar: nur wenn etwas geladen, umbenannt oder entfernt wurde (Standard), nach jedem Sync
  oder nie

**Host**
- Ein Zugriff wurde abgewiesen (falscher oder widerrufener Token, falscher Standort, Sperre nach zu vielen
  Fehlversuchen). Pro Absender und Grund höchstens einmal pro Stunde, insgesamt höchstens 6 Nachrichten pro Stunde
- Ein Scan der Freigaben ist fehlgeschlagen (zum Beispiel ein Datenträger ist nicht eingehängt), höchstens alle 6 Stunden

Nachrichten enthalten nur Zusammenfassungen. Nie Dateinamen, Pfade oder Tokens.

## Weg 1: ntfy (einfach, kostenlos)
1. Auf dem Handy die App **ntfy** installieren (Android: Play Store oder F-Droid, iPhone: App Store).
2. In der App auf **+** tippen, **Thema abonnieren**, und genau das Thema eintragen, das in den Einstellungen steht
   (zum Beispiel `mediasync-u1O-aDoIVNcM`). Der Server bleibt `ntfy.sh`.
3. In Media Sync unter **Einstellungen → Benachrichtigungen** den Dienst **ntfy** wählen. Das Thema ist als zufälliger
   Vorschlag schon eingetragen, lass es so.
4. **Speichern**, dann **Testnachricht senden**. Auf dem Handy muss sie in wenigen Sekunden erscheinen.

**Wichtig:** Beim öffentlichen Server `ntfy.sh` ist das Thema wie ein Passwort. Wer den Namen kennt, kann alles
mitlesen. Nimm deshalb ein langes, zufälliges Thema (der Vorschlag ist eins) und erzähl es niemandem. Wer mehr
Sicherheit will, betreibt einen eigenen ntfy-Server (siehe docs.ntfy.sh) und trägt dessen Adresse und bei Bedarf ein
Zugangs-Token ein.

## Weg 2: Telegram
1. In Telegram den Kontakt **@BotFather** öffnen und `/newbot` schreiben. Name und Benutzername wählen. Am Ende schickt er
   dir ein **Token** (sieht aus wie `123456789:ABC…`). Das Token nicht weitergeben.
2. Deinem neuen Bot **eine Nachricht schreiben** (zum Beispiel „hallo“). Sonst darf er dir nicht schreiben.
3. Die **Chat-ID** erfährst du bei **@userinfobot** (er antwortet mit einer Zahl).
4. In Media Sync den Dienst **Telegram** wählen, Bot-Token und Chat-ID eintragen, **Speichern**, **Testnachricht senden**.

## Sicherheit
- Tokens (Telegram-Bot, ntfy-Zugang) liegen im Klartext in der Datenbank unter `/config` (sie müssen zum Senden gelesen
  werden), werden aber nie angezeigt, nur die letzten 4 Zeichen. Leeres Tokenfeld beim Speichern = gespeichertes behalten.
- **Alles zu Benachrichtigungen löschen** entfernt alle Angaben samt Tokens.
- Die App folgt keinen Weiterleitungen des Dienstes, damit ein Token nicht an eine andere Adresse mitgeschickt wird.
- Ein Fehler beim Senden (Dienst nicht erreichbar) stört weder Sync noch Zugriffe. Bei vorübergehenden Fehlern wird
  zweimal wiederholt. Das letzte Ergebnis steht oben im Bereich.
