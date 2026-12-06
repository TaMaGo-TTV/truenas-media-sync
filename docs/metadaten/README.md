# Metadaten: Poster, Beschreibung, 18+ und Ecchi

Der **Host** holt die Angaben zu deinen Titeln und gibt sie an die Clients weiter. Die Clients brauchen keinen eigenen Schlüssel.

| Quelle | Wofür | Schlüssel |
|---|---|---|
| AniList | Anime (liefert auch „Ecchi“ und „18+“) | keiner nötig |
| TMDB | Filme und Serien (liefert Altersfreigabe, zum Beispiel FSK 12) | kostenlos, siehe unten |

## Einschalten (Host)
1. Host-Oberfläche öffnen, links auf **Einstellungen** klicken.
2. Oben den Tab **Metadaten** anklicken.
3. Unter **Quelle je Freigabe** bei jeder Freigabe eine Quelle wählen (zum Beispiel „Animes“ → AniList, „Filme“ → TMDB) und auf **Speichern** klicken.
4. Auf **Jetzt abgleichen** klicken. Der Host arbeitet im Hintergrund, etwa einen Titel pro Sekunde. Bei 1.000 Titeln dauert das knapp 20 Minuten. Du kannst die Seite schließen.
5. Seite mit F5 neu laden, um den Stand zu sehen. Unten steht „Titel prüfen“ mit allen, bei denen nichts Passendes gefunden wurde.

## Falschen oder fehlenden Treffer korrigieren
1. Im Tab **Metadaten** unter „Titel prüfen“ den Titel suchen.
2. Bei „Suchbegriff oder ID“ den richtigen Namen eintragen, oder die ID:
   - AniList: die Zahl aus der Adresse, zum Beispiel `https://anilist.co/anime/101921` → `101921`
   - TMDB: `tv/1399` (Serie) oder `movie/603` (Film), aus der Adresse `https://www.themoviedb.org/tv/1399`
3. Die passende Quelle wählen und auf **Zuordnen** klicken. Von Hand Gesetztes wird nie mehr automatisch geändert.

## TMDB-Schlüssel besorgen (kostenlos, nur für TMDB nötig)
1. Auf https://www.themoviedb.org ein Konto anlegen und die E-Mail bestätigen.
2. Oben rechts auf dein Profilbild → **Einstellungen** → links **API**.
3. Auf „Create“ bzw. „Anfordern“ klicken, **Developer** wählen, die Bedingungen bestätigen.
4. Formular ausfüllen: Typ **Personal**, Name zum Beispiel „Media Sync“, Adresse zum Beispiel `http://localhost`, Beschreibung: „Private Medienbibliothek“.
5. Den **API-Schlüssel** (kurz, Buchstaben und Ziffern) kopieren. Der lange „API Read Access Token“ geht auch.
6. In der Host-Oberfläche: Einstellungen → Metadaten → **TMDB-Schlüssel** einfügen → **Speichern**.

TMDB verlangt für die Nutzung die Nennung: „Diese Anwendung nutzt TMDB, ist aber nicht von TMDB unterstützt oder zertifiziert.“ Für den privaten Gebrauch genügt das als Hinweis in der Projektbeschreibung.
Der Schlüssel liegt nur auf dem Host in `/config` und wird nie angezeigt (nur die letzten 4 Zeichen).

## Was der Host sendet
Nur Anfragen an `graphql.anilist.co` und `api.themoviedb.org` (Titelname, Jahr) und das Laden der Poster von `s4.anilist.co` und `image.tmdb.org`. Deine Dateinamen darüber hinaus, Pfade oder Clients werden nicht gesendet.
Im Docker-Stack müssen diese Adressen erreichbar sein (normalerweise ist ausgehender Verkehr erlaubt).
