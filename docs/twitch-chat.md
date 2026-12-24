# Yamikun im Twitch-Chat

`https://yamikun.eu/twitch` ist eine eigene Seite mit Twitch-Anmeldung. Sie ist
unabhängig von den Discord-Servereinstellungen unter `/g/:gid/twitch`.
Die bisherigen Live-Benachrichtigungen laufen unverändert weiter.

Eine technische Bestandsaufnahme mit Vergleich zu Twitch, Nightbot,
StreamElements und TwitchIO steht in [Twitch-Prüfung vom 28.09.2026](twitch-review-2026-09-28.md).

## Einmalige Einrichtung in CapRover

1. Ein separates Twitch-Konto für Yami anlegen bzw. das vorhandene Botkonto nutzen.
2. In der [Twitch Developer Console](https://dev.twitch.tv/console/apps) die
   bestehende **vertrauliche / confidential** App verwenden. Als OAuth-Redirect
   zusätzlich exakt `https://yamikun.eu/twitch/callback` eintragen.
   Bei einer anderen Domain gilt `<WEB_BASE_URL>/twitch/callback`.
3. Das neue Image mit den aktualisierten `requirements.txt` deployen.
   Der Docker-Build erstellt auch die neue React-Seite. Das persistente `/data`
   und die bestehende `bot.db` bleiben erhalten; Tabellen werden ergänzt.
4. Folgende Umgebungsvariablen setzen:

   | Variable | Wert |
   | --- | --- |
   | `WEB_ENABLED` | `1` |
   | `WEB_BASE_URL` | `https://yamikun.eu` |
   | `TWITCH_CLIENT_ID` / `TWITCH_CLIENT_SECRET` | Bereits vorhandene Twitch-App |
   | `TWITCH_CHAT_ENABLED` | `1` |
   | `TWITCH_BOT_USER_ID` | Numerische Twitch-ID des Botkontos |
   | `TWITCH_EVENTSUB_SECRET` | Zufälliges Geheimnis, 32–100 ASCII-Zeichen |
   | `TWITCH_TOKEN_KEY` | Dauerhafter Fernet-Schlüssel |

   Das vorhandene Discord-Webpanel benötigt weiterhin seine
   `OAUTH_CLIENT_ID` / `OAUTH_CLIENT_SECRET`.

   Geheimnisse einmal erzeugen und sicher in CapRover sowie im Backup ablegen:

   ```bash
   python -c 'import secrets; print(secrets.token_hex(32))'
   python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
   ```

   `TWITCH_TOKEN_KEY` bei normalen Deployments **nicht neu generieren**: damit
   sind die gespeicherten Twitch-Zugangsdaten verschlüsselt. Bei Schlüsselverlust
   müssen Botkonto und Streamer ihre Twitch-Freigaben erneuern.
   Die Bot-ID lässt sich mit den App-Zugangsdaten aus der Umgebung bestimmen:
   `python scripts/twitch_bot_id.py bot_login_name`.

5. HTTPS in CapRover aktivieren. Twitch muss den Endpunkt
   `POST https://yamikun.eu/twitch/eventsub` über Port 443 erreichen können.
   Kein zusätzlicher Basic-Auth-/Login-Schutz oder Browser-Challenge auf diesem
   Pfad. Der Handler prüft selbst Twitchs Signatur und Zeitstempel.
6. `https://yamikun.eu/twitch?setup=bot` öffnen, **Botkonto verbinden** wählen und
   mit genau dem Konto aus `TWITCH_BOT_USER_ID` anmelden. Andere Konten werden
   abgewiesen. Bot-Scopes: `user:read:chat`, `user:write:chat`, `user:bot`.
   Wer sich mit dem Botkonto zunächst über die normale Twitch-Anmeldung einloggt,
   sieht im Dashboard automatisch den Bereich **Yamis Botkonto** mit dem Button
   **Botkonto verbinden**. Der Bereich wird anhand der bestätigten Twitch-ID
   erkannt. Die normale Anmeldung allein erteilt die Bot-Freigabe noch nicht.
   Den gesamten Vorgang im selben Browser starten und abschließen.
7. Mit dem eigenen Streamer-Konto `/twitch` öffnen, Twitch-Freigabe erteilen und
   **Bot zu meinem Channel hinzufügen** wählen. Die Verbindung wird normalerweise
   innerhalb einer Minute bestätigt. Twitch vergibt dafür `channel:bot` sowie
   die Freigaben zum Löschen von Nachrichten und Vergeben von Timeouts sowie
   `channel:manage:broadcast` für Streamtitel und Kategorie.

Yami liest Chat-Nachrichten über EventSub-Webhooks und antwortet über die Send
Chat Message API unter dem Botkonto. AutoMod nutzt die Freigabe des Broadcasters
und führt Aktionen in dessen Namen aus; eine zusätzliche manuelle Moderatorrolle
für das Botkonto ist dafür nicht erforderlich.

### Chat-Ereignisse kommen an, aber Yami antwortet nicht

`POST /twitch/eventsub` mit Status `204` bestätigt nur den Empfang des Ereignisses.
Die anschließende Chat-Antwort kann Twitch separat ablehnen. Im Dashboard und
in der Logzeile `Twitch-Chat: Zustellung fehlgeschlagen` stehen deshalb der
Fehlercode, Status und gegebenenfalls Twitchs `drop_reason.code`. Beispielsweise
zeigt `status=200, reason=automod_held`, dass Twitch die Anfrage verarbeitet,
die Nachricht aber zur AutoMod-Prüfung zurückgehalten hat.

- `bot_authorization_missing`: Als Botkonto **Botkonto verbinden** bzw.
  **Botkonto-Freigabe erneuern** wählen.
- `channel_authorization_missing`: Die Anmeldung/Freigabe mit dem Streamer-Konto
  erneuern.
- `msg_verified_email` / `msg_requires_verified_phone_number`: Die verlangte
  Verifizierung in den Twitch-Sicherheitseinstellungen des **Botkontos** erledigen.
- `automod_held`: Die Moderationswarteschlange bei Twitch prüfen.
- `msg_banned` / `msg_timedout`: Bann oder Timeout des Botkontos im Zielchannel prüfen.

Ein Verbindungsabgleich löscht solche Fehler nicht. Sie verschwinden nach einer
erfolgreichen Aktion desselben Typs oder beim Pausieren des Bots. Chat-Antworten
und AutoMod-Aktionen werden getrennt überwacht. Tokens, Chat-Texte und rohe
Twitch-Fehlerantworten werden dabei nicht ins Log geschrieben.

Referenz: [Twitch Send Chat Message](https://dev.twitch.tv/docs/api/reference/#send-chat-message).

## OBS-Overlays

Im Twitch-Dashboard **OBS-Overlays** öffnen und die gewünschte Quelle auswählen.

- **Alerts** für Follows, neue Abos, geteilte Resubs, Geschenkabos, Bits, Raids und
  benutzerdefinierte Kanalpunkte-Belohnungen. Pro Ereignis lassen sich Text,
  ein Bild oder GIF per HTTPS-URL und ein eigener Sound einstellen. Der Upload
  akzeptiert MP3, PCM-WAV und OGG bis 2 MB. Unter **Ton für diesen Alert**
  zwischen Standardton, Glocke, Funkeln, Stumm und deiner Datei wählen.
  **Ton testen** spielt die aktuelle Auswahl im Editor ab. Nach dem Speichern
  übernimmt OBS die Auswahl. `{name}` steht für den Anzeigenamen, `{amount}` für
  die jeweilige Anzahl, etwa verschenkte Abos, Monate oder Raid-Zuschauer.
  Pro Kanal ist Platz für 16 MB und 64 Sounds. Hochgeladene Sounds, die kein
  Alert mehr verwendet, werden bei Platzmangel automatisch entfernt.
  Mehrere Alerts laufen nacheinander, bis zu 100 warten in der geöffneten Quelle.
  Schaltest du ein Ereignis aus, entfallen auch seine wartenden Alerts.
- **Chatbox** mit Twitch-Emotes, optionalen Namensfarben und Twitch-Abzeichen
  sowie einstellbarer Nachrichtenanzahl und Anzeigedauer. Unter
  **Chatbox → Nachrichtenlayout** zeigt **Blöcke** den Namen über dem Text.
  Lange Nachrichten brechen innerhalb der Quellbreite um. Ältere Nachrichten, die
  nicht mehr vollständig in die Quelle passen, werden ausgeblendet. Bei neuen
  Quellen sind Abzeichen eingeschaltet; vorher angelegte Quellen zeigen sie erst,
  wenn **Twitch-Abzeichen anzeigen** aktiviert und gespeichert ist. Die Chatbox übernimmt
  Löschungen, Timeouts und Chat-Clears. Wenn Yami AutoMod aktiv ist, blendet
  sie nur Nachrichten ein, die diese Prüfung passieren.
- **Letzte Aktivitäten** mit eigener Auswahl der Ereignisse. Die Liste zeigt
  den Verlauf aus der Zeit, in der eine passende Quelle aktiv war. Einträge, die
  nicht mehr vollständig in die Quelle passen, werden ausgeblendet.

1. Quelle aktivieren, Gestaltung einstellen und **Speichern** wählen. Über
   **Live-Vorschau** und **Vergrößern** lässt sich das Design mit Beispieldaten
   ansehen und abspielen.
2. **OBS-URL kopieren**. In OBS unter **Quellen** eine **Browser**-Quelle
   anlegen, die URL einfügen und die angezeigte Breite und Höhe übernehmen.
   Änderungen am Design werden automatisch übernommen. Stellst du eine neue
   Breite oder Höhe ein, passe auch die Browser-Quelle in OBS an.
   Nach einem Yami-Update laden sich geöffnete Quellen selbst neu, laufende
   Alerts werden vorher zu Ende gezeigt.
3. Für Alerts **Test an OBS senden** wählen, während die Browser-Quelle offen
   ist. Der Test spielt den gerade im Editor ausgewählten Ton. Speichere den
   Ton für echte Twitch-Ereignisse. Die Quelle bleibt zwischen Alerts transparent.

Hast du die Seite mehrfach offen, übernimmt sie Änderungen aus anderen Tabs
von selbst, solange du dort nichts geändert hast. Beruhen deine Eingaben auf
einem älteren Stand, lehnt Yami das Speichern ab und bietet an, den aktuellen
Stand zu laden. Das gilt auch für die Einstellungen im Twitch-Dashboard.

Für **Kanalpunkte** im Twitch-Creator-Dashboard zuerst eine eigene Belohnung
anlegen. In Yami unter **Alerts → Kanalpunkte** einmal die Twitch-Freigabe
erneuern, die Belohnung auswählen und deren Alert speichern. `{reward}` setzt
den Namen der Belohnung ein, `{amount}` deren Punktwert. Yami zeigt den Alert
bei der Einlösung an. Die weitere Bearbeitung der Einlösung erfolgt in Twitch.
Die Alerts laufen über die vorhandene OBS-Quelle. [Twitch-Kanalpunkte](https://dev.twitch.tv/docs/eventsub/reference/channel-points)

Bestehende Twitch-Verbindungen benötigen einmal **Twitch-Freigabe erneuern**
für Follows, Abos und Bits. Die Chatbox verwendet Yamis verbundenes Botkonto.
Der Schalter für Chat-Commands kann für die Chatbox ausgeschaltet bleiben.

Jede URL gibt Lesezugriff auf genau eine Quelle. Behandle sie wie einen
privaten Link. **URL erneuern** stellt eine neue URL aus und beendet den
Zugriff über die vorherige. Chatbox-Nachrichten werden für höchstens zehn
Minuten vorgehalten. Stream-Aktivitäten sind bis zu sieben Tage und auf die
letzten 120 Ereignisse pro Kanal begrenzt.

[OBS-Browserquelle](https://obsproject.com/kb/browser-source) ·
[Twitch EventSub](https://dev.twitch.tv/docs/eventsub/reference/)

## Streamer und Zuschauer

- Streamer verwalten ausschließlich ihren eigenen Channel. Social-Commands,
  Gambling und AutoMod sind getrennt schaltbar. AutoMod ist zunächst aus.
- **Bot pausieren / entfernen** stoppt die Verarbeitung sofort und entfernt das
  EventSub-Abo beim nächsten Abgleich. Einstellungen und Guthaben bleiben erhalten.
  Offene Blackjack-Hände werden abgerechnet und unbeantwortete Duelle erstattet.
- **Abmelden** beendet nur die Browser-Sitzung; der Bot bleibt im Channel aktiv.
- Zuschauer brauchen keine Website-Anmeldung für normale Chat-Commands.
- Ohne Website verbinden: In Discord `/twitch-link twitch_name:DEIN_LOGIN`
  ausführen. Den nur dir angezeigten Code innerhalb von zehn Minuten als
  `!link CODE` im Twitch-Chat mit Yami senden. Der Code ist einmalig und an
  deinen angegebenen Twitch-Login gebunden. Neue Codes ersetzen alte Codes.
  `!link` zeigt den Verknüpfungsstatus; `!coins` kennzeichnet das verwendete Guthaben.
- Für eine optionale Discord-Verknüpfung auf `/twitch` zuerst mit Twitch, dann
  zusätzlich mit Discord anmelden. Vor dem Verbinden wird das Discord-Konto
  angezeigt. Dafür muss der Zuschauer den Bot nicht im eigenen Channel aktivieren.
- Nach der Verknüpfung verwenden alle Twitch-Channels das bestehende globale
  Discord-Guthaben. Lokale Twitch-Coins werden weder übertragen noch addiert;
  nach dem Trennen stehen sie wieder zur Verfügung. Ein Discord-Konto kann nur
  mit einem Twitch-Konto verbunden sein.
- Jede zugelassene Chatnachricht schreibt ein verfügbares Daily automatisch und ohne
  zusätzliche Chatmeldung gut. `!daily` bleibt zur manuellen Abfrage verfügbar.
- Das Daily teilt bei verknüpften Konten den Discord-Cooldown und die
  Streak-Belohnung. Einstellbare Channel-Dailys gelten ausschließlich für lokale
  Twitch-Coins. Überweisungen und Duelle sind nur zwischen demselben Coin-Typ
  möglich. Während offener Twitch-Spiele kann die Verknüpfung nicht geändert werden.
- Freundschaften, Ehen, Friendship-XP und Spielrunden bleiben pro Twitch-Channel.
  Discord-Profile, Achievements und Shop-Effekte werden nicht übernommen.

## Commands

Standard-Präfix ist `!`; erlaubt sind 1–3 Zeichen aus `! ? . $`.

| Command | Funktion |
| --- | --- |
| `!help`, `!commands` | Übersicht aktivierter Module |
| `!coins`, `!balance` | Aktuelles Guthaben und Coin-Typ |
| `!link [CODE]` | Discord per privatem Einmalcode verbinden oder Status prüfen |
| `!daily` | Daily-Status prüfen; Coins automatisch bei der ersten Chatnachricht nach Ablauf von 24 Stunden |
| `!pay @name 50` | Überweisung |
| `!leaderboard`, `!top` | Top 5 im Channel |
| `!hug`, `!pat`, `!kiss`, `!slap`, `!highfive @name` | Social-Aktionen |
| `!friend add / accept / remove / level @name` | Freundschaften mit Zustimmung |
| `!friend list / requests` | Freunde / eingehende Anfragen |
| `!marry @name`, `!marry accept / decline @name` | Heiratsantrag / Antwort |
| `!marriages`, `!divorce @name` | Ehen anzeigen / beenden |
| `!coinflip 50 kopf`, `!cf 50 zahl` | Auszahlung bei Treffer: 2× Einsatz |
| `!slots 50` | Drei Gleiche; Auszahlungen und Grundwahrscheinlichkeiten wie im Discord-Bot |
| `!roulette 50 rot` | Europäisches Rad, 0–36 |
| `!roulette 50 zahl 17` | Einzelzahl, auch `!roulette 50 17` |
| `!blackjack 50`, `!bj 50` | Gegen den Dealer |
| `!hit`, `!stand`, `!double`, `!split` | Blackjack steuern |
| `!blackjackduel @name 50` | Einsatz reservieren und Duell anbieten |
| `!blackjackduel accept / decline @name` | Angebot beantworten; danach `!hit` / `!stand` |

Roulette kennt auch `schwarz`, `gerade`, `ungerade`, `tief`, `hoch`,
`dutzend1`–`dutzend3` und `spalte1`–`spalte3`. 0 verliert Außenwetten.
Blackjack: Dealer bleibt ab 17 stehen, Natural zahlt 3:2 Gewinn (halbe Coins
werden abgerundet), Gleichstand gibt den Einsatz zurück. Bis zu vier Split-Hände;
Split braucht gleiche Ränge. Pro Person und Channel nur eine offene Runde bzw.
Duellanfrage. Nach 120 Sekunden automatisch Stand; Duelle sind offen sichtbare
Hände ohne Split/Double. Der konfigurierbare Höchsteinsatz gilt je Anfangseinsatz,
Split und Double erfordern zusätzliches Guthaben.

Andere Personen müssen zuvor im Chat geschrieben haben, damit ihre stabile
Twitch-ID bekannt ist. Namen allein werden nicht als dauerhafte Identität genutzt.
Übernimmt jemand einen frei gewordenen Twitch-Namen, gehört er in diesem Channel ab
der ersten Nachricht der neuen Person. Die frühere erscheint bis zu ihrer nächsten
Nachricht als „name (früher)“; Coins und Freundschaften bleiben bei ihr.
Alle Beträge sind virtuelle Coins ohne Echtgeldkäufe oder Auszahlung.

## Streamtitel und Kategorie per Chat

| Command | Wirkung |
| --- | --- |
| `!title` / `!titel` | Aktuellen Streamtitel anzeigen |
| `!title Neuer Streamtitel` / `!titel Neuer Streamtitel` | Streamtitel ändern (maximal 140 Zeichen) |
| `!game` / `!kategorie` | Aktuelle Kategorie anzeigen |
| `!game Just Chatting` / `!kategorie Minecraft` | Spiel bzw. Kategorie ändern |

Änderungen dürfen ausschließlich Twitch-Moderatoren (auch Lead-Moderatoren) des jeweiligen Channels und
der Streamer selbst ausführen. Zuschauer, VIPs und Abonnenten können den aktuellen
Stand abfragen. `!spiel` und `!category` sind weitere Aliasse für `!game`.
Es gilt das im Dashboard eingestellte Präfix und der normale Command-Cooldown.
Die Commands funktionieren auch, wenn Social und Gambling ausgeschaltet sind,
und können die Informationen für den nächsten Stream auch offline ändern.

Bei bestehenden Verbindungen muss der Streamer im Twitch-Dashboard einmal
**Twitch-Freigabe für Titel und Kategorie erneuern** wählen und mit seinem
Streamer-Konto die zusätzliche Berechtigung bestätigen. Mods brauchen keine
eigene Bot-Anmeldung. Bestehende Chat-Freigaben bleiben für die übrigen Funktionen
gültig. Die Änderung nutzt den Token des Streamers für genau dessen Channel.

Kategorien werden bei Twitch gesucht. Ein exakter Name oder ein einzelner
eindeutiger Treffer wird übernommen; bei mehreren Treffern nennt Yami Vorschläge
und ändert die Kategorie erst nach einem eindeutigen Command. Vor dem
Änderungsaufruf wird der Versuch gespeichert, danach die bestätigte Antwort.
Ein Neustart oder erneuter Chat-Versand wiederholt dadurch keine möglicherweise
bereits abgeschlossene Änderung. Bei einem Verbindungsabbruch ohne Bestätigung
sollte der aktuelle Stand auf Twitch geprüft werden.

Referenz: [Twitch Modify Channel Information](https://dev.twitch.tv/docs/api/reference/#modify-channel-information).

## Aktueller Spotify-Song und Playlist

Mit `!spotify` postet Yami einen Link zum gerade laufenden Song und, wenn
eine öffentliche Playlist läuft, den Link zur Playlist. Die Songseite auf
Spotify zeigt Titel und Interpret. Bei Wiedergabe aus einem Album erscheint
der Songlink ebenfalls. Während einer Pause oder einer Spotify-Privatsitzung
erscheint kein Link. Yami fragt den Wiedergabestand bei jedem Aufruf ab und
verwendet das Kanalpräfix sowie den normalen Command-Cooldown.

1. Im [Spotify Developer Dashboard](https://developer.spotify.com/dashboard)
   eine App mit Web API einrichten. Die App-Inhaberin oder der App-Inhaber
   benötigt Spotify Premium. Im Personal-Tarif funktioniert die App nur für
   dieses Konto und **höchstens fünf weitere**, die in **User Management** mit der
   E-Mail-Adresse ihres Spotify-Kontos eingetragen sind. Alle anderen lehnt Spotify ab.
   Mehr Konten erlaubt nur der Business-Tarif.
2. Als Spotify-Redirect-URI exakt `https://yamikun.eu/twitch/callback/spotify`
   eintragen (bei eigener Domain `<WEB_BASE_URL>/twitch/callback/spotify`).
   `SPOTIFY_CLIENT_ID` und `SPOTIFY_CLIENT_SECRET` in der Serverumgebung setzen.
3. Im [Yami-Twitch-Dashboard](https://yamikun.eu/twitch) als Streamer unter
   **Spotify** auf **Spotify verbinden** klicken und die
   Lesefreigabe für die Wiedergabe erteilen. Sie gilt sechs Monate, danach muss
   der Streamer Spotify dort erneut verbinden.

Solange Yami im Kanal aktiv bleibt, funktioniert der Befehl auch außerhalb
eines Livestreams. **Spotify trennen** löscht die Zugangsdaten bei Yami. Ein
bereits vorhandener eigener Command oder Alias mit dem Namen `spotify` behält
seine Funktion, bis er umbenannt oder entfernt wird.

Referenzen: [Spotify-Zugriffstarife](https://developer.spotify.com/personal/documentation/web-api/concepts/access-tiers)
und [Spotify-Wiedergabestatus](https://developer.spotify.com/personal/documentation/web-api/reference/get-information-about-the-users-current-playback).

## Eigene Commands

Im Twitch-Dashboard unter **Eigene Commands → Command hinzufügen** lassen sich
bis zu 50 eigene Text-Commands pro Channel verwalten. Anschließend
**Einstellungen speichern** wählen.

- **Name:** ohne Präfix, 1–25 ASCII-Buchstaben, Ziffern oder Unterstriche;
  der erste Buchstabe darf auch eine Ziffer sein. Beispiel: `discord` für `!discord`.
  Namen werden kleingeschrieben. Standard-Commands und deren Aliasse sind reserviert.
- **Antwort:** bis zu 500 Zeichen, einschließlich Links und Emotes, als eine Zeile.
  Die Vorschau zeigt ein Beispiel mit den eingesetzten Platzhaltern.
- **Aliasse:** bis zu fünf weitere Namen für denselben Command, etwa `dc, community`.
  Namen müssen im gesamten Channel eindeutig sein, auch bei pausierten Commands.
- **Rechte:** alle Zuschauer, Abonnenten einschließlich VIPs/Moderatoren,
  VIPs einschließlich Moderatoren, Moderatoren oder nur der Broadcaster.
  Lead-Moderatoren gelten als Moderatoren.
  Founder zählen als Abonnenten; der Broadcaster darf alle eigenen Commands nutzen.
- **Channel-Cooldown:** 0–3.600 Sekunden zwischen Nutzungen durch beliebige Personen.
- **Persönlicher Cooldown:** zusätzlich 0–86.400 Sekunden pro Zuschauer.
  Standard sind 10 bzw. 30 Sekunden; `0` deaktiviert die jeweilige Wartezeit.
  Aliasse teilen sich beide Cooldowns, andere Commands bleiben unabhängig.

| Platzhalter | Beispiel |
| --- | --- |
| `{user}` | `@luna`, die Person, die den Command auslöst |
| `{channel}` | Twitch-Login des Channels |
| `{target}` | Erster angegebener Twitch-Name, sonst die auslösende Person |
| `{args}` | Text nach dem Command |

Beispiel: `Hallo {user}! Unser Discord: https://discord.gg/dein-code`.
Eigene Antworten bekommen keinen zusätzlichen automatischen Namens-Ping; dafür
`{user}` einsetzen. Unbekannte Platzhalter bleiben wörtlich erhalten. Es werden
keine Skripte oder externen Anfragen ausgeführt. Nach dem Ersetzen gilt weiterhin
das Limit von 500 Zeichen. Eigene Commands erscheinen auch in `!help`, soweit die
Person sie nutzen darf und die Antwortlänge reicht.

AutoMod prüft eingehende Nachrichten weiterhin zuerst. Pausierte Commands,
fehlende Rechte und aktive Cooldowns erzeugen keine Antwort. Commands und
Cooldowns überstehen Neustarts. Bearbeiten, Pausieren oder Entfernen eines
Commands verwirft noch wartende Antworten dieses Commands und setzt seine
Cooldowns zurück. Das Speichern anderer Einstellungen lässt sie bestehen.
Ältere geöffnete Dashboard-Tabs ohne das neue Feld löschen keine Commands.

Die Blackjack-Anzeige nennt die eigenen Punkte und markiert die verdeckte
Dealer-Karte ausdrücklich. `double` und `split` erscheinen nur, wenn Karten,
Handanzahl und Guthaben die Aktion erlauben. Nach einem Split steht dort etwa
`Hand 2/3`; das Ergebnis zeigt Gewinn, Verlust, Gleichstand oder Überkauft.

## Automatische Chatnachrichten

Unter `/twitch` im eigenen Dashboard **Automatische Nachrichten → Nachricht
hinzufügen** wählen. Bis zu 20 Nachrichten sind pro Channel möglich:

- **Name:** interne Bezeichnung, maximal 60 Zeichen.
- **Nachricht im Chat:** bis zu 500 Zeichen einschließlich Links und Emotes,
  als eine Zeile. Die Vorschau zeigt den Text; Platzhalter werden nicht ersetzt.
- **Intervall:** 1–1.440 Minuten, standardmäßig 15 Minuten.
- **Mindestens Chatnachrichten:** 0–1.000 neue, nicht durch Yamis AutoMod
  gefilterte Nachrichten seit dem letzten Versandversuch, standardmäßig 5.
  Eigene Botnachrichten, doppelte Zustellungen und Shared-Chat-Weiterleitungen
  zählen nicht. `0` deaktiviert diese zusätzliche Bedingung.
- **Nur senden, wenn ich live bin:** standardmäßig aktiviert. Der Livestatus
  wird bei fälligen Nachrichten über [Get Streams](https://dev.twitch.tv/docs/api/reference/#get-streams)
geprüft und höchstens eine Minute zwischengespeichert. Ohne bestätigten
Livestatus wird eine solche Nachricht nicht versendet.
- Jede Nachricht kann einzeln pausiert, bearbeitet oder entfernt werden.

Mit **Einstellungen speichern** übernehmen. Intervall und Mindestaktivität
müssen beide erfüllt sein. Nach Anlegen, Bearbeiten oder erneutem Aktivieren
beginnt das Intervall neu. Das Speichern anderer Einstellungen setzt bestehende
Timer nicht zurück. **Bot pausieren / entfernen** stoppt alle Timer und verwirft
wartende Kopien; gespeicherte Nachrichtentexte bleiben erhalten.

Timer und Aktivitätszähler liegen in SQLite und überstehen Neustarts. Der Worker
prüft etwa alle 15 Sekunden; Autonachrichten nutzen die bestehende begrenzte
Versandwarteschlange. Pro Channel wird höchstens eine Autonachricht pro Minute
eingeplant und zwischen erfolgreichen Sendungen liegt ebenfalls mindestens eine
Minute. Verpasste Intervalle werden nicht gesammelt nachgesendet. Bei Ablehnung
oder unklarem Timeout gelten dieselben Regeln wie für Chatantworten; Fehler
erscheinen im Dashboard. Für die nächste Wiederholung gelten erneut das Intervall
und die Mindestaktivität. Es sind keine zusätzlichen Twitch-Freigaben erforderlich.

Die neuen Tabellen werden beim Start automatisch ergänzt; bestehende Channels
beginnen ohne Autonachrichten.

Wenn Twitchs Livestatus-Abfrage ausfällt, warten nur Nachrichten mit
Live-Bedingung. Andere fällige Timer können weiter eingeplant werden.

## AutoMod und Betrieb

Eigene Filter ergänzen Twitchs eingebauten AutoMod: Links, Caps (mindestens
12 Buchstaben, davon 80 % groß), Spam (6 Nachrichten oder 3 identische Nachrichten
in 8 Sekunden) und bis zu 100 gesperrte Begriffe. Begriffe werden ohne Beachtung
der Groß-/Kleinschreibung und auch innerhalb längerer Wörter erkannt. Unsichtbare
Zeichen und mehrfache Leerzeichen spielen beim Vergleich keine Rolle. Keine
frei eingebbaren regulären Ausdrücke. Broadcaster, Moderatoren und Lead-Moderatoren
sind ausgenommen.
Timeout `0` löscht nur die einzelne Nachricht; sonst gilt die eingestellte Dauer.
Das Dashboard zeigt Erfolg oder Fehler der letzten Aktionen. Moderationsprotokolle
werden 30 Tage aufbewahrt. Der Spam-Zähler liegt im Arbeitsspeicher und beginnt
nach einem Neustart neu.

**Spam:** In einer offenen Blackjack-Runde oder einem Duell gelten `!hit`, `!stand`,
`!double` und `!split` nicht als identische Nachrichten. Die Grenze von 6 Nachrichten
gilt auch dort.

**Caps:** Gezählt werden nur selbst geschriebene Buchstaben. Twitch-Emotes wie
`LUL`, Cheermotes und Erwähnungen (auch der Name, den Twitch beim Antworten
voranstellt) zählen nicht mit. Emotes aus Erweiterungen wie BTTV oder 7TV liefert
Twitch als normalen Text; sie zählen deshalb als Buchstaben.

**Links:** Als Link zählt

1. alles mit `https://`, `http://` oder `www.`,
2. eine Adresse mit Pfad, bei jeder Endung: `discord.gg/abc`, `gg.gg/abc`,
   `about.me/abc`. Ausgenommen ist nur ein Schrägstrich zwischen gewöhnlichen Wörtern
   wie in `geht.so/lala`, `1.Liga/2.Liga` oder `gut gespielt.gg/wp`. Enthält der Teil
   dahinter Ziffern, einen Bindestrich oder einen weiteren Schrägstrich, ist es ein
   Link. `gg.gg/…` und `.me/…` zählen immer, `.gg/…` außer bei `gg/wp` und `gg/ez`.
   Port und Parameter (`example.gg:8080`, `example.gg?ref=1`) zählen bei den Endungen
   aus 3 bis 6 und einigen weiteren wie `.gg`, `.me` und `.so`. Dateinamen wie
   `main.py:42`, `config.json#L10` oder `index.php?id=3` sind kein Link,
3. ein Name mit einer Endung, die in keinem Satz als Wort vorkommt: `.com`, `.net`,
   `.org`, `.de`, `.ch`, `.eu`, `.tv`, `.io`, `.xyz` und ähnliche,
4. ein Name vor `.shop`, `.store`, `.site`, `.website`, `.club`, `.click`, `.casino`,
   `.app`, `.dev`, `.online`, `.info` oder `.fr`, auch mitten im Satz:
   `win big with luckyspin.casino today`, `mein neuer nezuna.shop ist da`,
5. ein Name vor `.at` und `.to`: `orf.at`, `kinox.to stream movies`. Kein Link sind
   nur feste Wendungen wie `.at least` oder `.to be honest`,
6. ein Name vor einer Endung, die im Chat auch oft das nächste Wort ist: `.live`,
   `.top`, `.pro`, `.link`, `.vip`, `.fun`, `.win`, `.ai`, `.bet` und ähnliche. Hier
   entscheidet, was drum herum steht, siehe unten,
7. eine Adresse mit Lücke vor der Endung, wenn die Nachricht eindeutig wirbt:
   `Best viewers on streamboo .com`, `streamboo .live ( remove the space )`. Eindeutig
   ist der Hinweis auf das Leerzeichen, „visit“ oder ein Angebot direkt vor oder hinter
   der Adresse („cheap viewers“, „free skins“). `ich mag .com domains`,
   `.net 8 ist schnell` und `krunker .io hat gratis skins` sind kein Link.

Bei 4 bis 6 fehlt oft nur ein Leerzeichen nach dem Punkt. Steht vor dem Punkt ein
gewöhnliches deutsches oder englisches Wort, ein bekanntes Spiel oder eine Uhrzeit, ist
es deshalb kein Link: `bin wieder da.online bis 8`, `look.at this`, `Absolut.top`,
`um 20uhr.online`. Bei 4 und 5 muss es ein echtes Wort aus der Liste oder eine gebeugte
Form davon sein (`der server ist abgestürzt.online geht nix`). Erfundene Namen, die nur
so klingen, zählen als Seite: `spinbig.casino`, `slotozen.casino`. Besteht die ganze
Nachricht nur aus einem gewöhnlichen Wort und einer Endung wie `.casino` oder `.shop`,
ist sie trotzdem ein Link: `mega.casino`. Bei `.at` und `.to` muss der Satz danach
weitergehen.

Bei 6 zählt ein Name,

- wenn er allein steht oder die Nachricht damit nach „schau“, „hier“, „link“ und
  ähnlichen Wörtern endet: `bestviewers.live`, `schau mal nezuna.fun`. Nach „auf“,
  „bei“, „on“ oder „at“ gilt das nur zusammen mit einer Aufforderung: `komm auf
  nezuna.live`, aber nicht `freu mich auf Hamburg.live`. Mit einem Fragezeichen
  dahinter ist es eine Frage und kein Link: `mauspad.link?`,
- wenn er selbst nach Werbung klingt oder auf `.bet`, `.porn`, `.sex` oder `.icu` endet
  und am Anfang, am Ende oder nach einem dieser Wörter steht: `csgo-skins.bet`,
- wenn das Angebot direkt davor oder dahinter steht: `cheap viewers on viewzone.live`,
  `nezuna.fun is the best`, `nezuna.live für 5 euro`. Wörter wie „geld“, „viewer“ oder
  „gratis“ an anderer Stelle im Satz genügen nicht.

Mitten in einem Satz ohne Werbung ist es kein Link: `danke Kevin.top stream`,
`zocke grad bg3.top game, the best rpg ever`, `Spider-Man.top game`. Das gilt auch nach
einem Komma oder Doppelpunkt (`der war gut, Marcel.top`) und für einen Namen direkt
hinter einem `@` (`danke @Kevin.top`). Plattformen wie Twitch, YouTube oder Netflix
gelten im Satz als Wort (`auf Youtube.live auch`), allein als Link (`twitch.live`).
Stehen vor der Adresse nur Erwähnungen und Grüße, ändert das nichts:
`@luna hellcase.bet` und `hey leute bestviewers.live` zählen wie die Adresse allein.

Alle übrigen Endungen brauchen Regel 1 oder 2, zum Beispiel `.gg`, `.me`, `.so`
oder `.stream`. Die Listen stehen in `twitch_chat/text.py`. Ganz ohne Fehler geht
es nicht: Eine Nachricht, die nur aus einem seltenen Wort und `.live` oder `.top`
besteht, kann als Link gelten, ebenso ein seltenes Wort vor `.online` oder `.shop`.
Durchrutschen können ein unauffälliger Name vor einer Endung aus 6 mitten im Satz, ein
gewöhnliches Wort als Seitenname (`heute lucky.casino spielen`) und Schreibweisen wie
`streamboo dot com`. Gegen solche Texte hilft ein gesperrter Begriff.

Webhooks werden schnell bestätigt und dauerhaft zwischengespeichert. Chat-ID,
Spielmutation und Ergebnis werden atomar verarbeitet; doppelte Twitch-Zustellungen
zahlen nicht erneut aus. Offene Spiele überstehen Neustarts. Ergebnisse werden
24 Stunden aufbewahrt, der ursprüngliche Chat-Text wird nach erfolgreicher oder
endgültig fehlgeschlagener Zustellung entfernt. Für noch ausstehende Wiederholungen
bleibt er verfügbar. Weitergeleitete Shared-Chat-Nachrichten lösen keine
Commands oder Moderation in fremden Channels aus.

Antworten werden konservativ auf etwa 20 Nachrichten pro 30 Sekunden begrenzt,
AutoMod hat einen eigenen Zustellungs-Worker. Versandbereite Channels kommen
abwechselnd zum Zug; Command-Antworten haben Vorrang vor automatischen Nachrichten.

AutoMod bearbeitet Channels nebeneinander und innerhalb eines Channels bis zu fünf
Personen gleichzeitig. Ein langsames Konto oder eine Person, die sehr viel schreibt,
hält die übrigen nicht auf. Ein erfolgreicher Timeout entfernt bei Twitch alle
Nachrichten der Person; ihre übrigen offenen Aktionen gelten damit als erledigt.
Ist Twitchs Anmeldeserver langsam, betrifft das nur Konten, deren Token gerade
abläuft; die stündliche Prüfung läuft getrennt davon.

Lässt sich die Datenbank gerade nicht beschreiben (voll, gesperrt), wartet die
Chat-Verarbeitung, meldet das im Log und versucht es nach spätestens fünf Sekunden
erneut. Jede Nachricht wird danach genau einmal verarbeitet. Hat Twitch eine Aktion
schon bestätigt, merkt sich der Bot das, bis es gespeichert ist, und wiederholt sie
nicht. Eine Antwort, die beim Stoppen des Bots gerade unterwegs war, wird nach dem
Neustart nicht noch einmal gesendet.

Temporäre API-Fehler werden begrenzt wiederholt, bei AutoMod auch
Verbindungsfehler; bei HTTP 429 berücksichtigt der Zustellungs-Worker Twitchs
`Ratelimit-Reset` statt schon nach fünf Sekunden erneut zu senden.
Wiederholungszeitpunkte und die globale Sendepause werden in SQLite gespeichert.
Eine fehlerhafte Nachricht blockiert während ihrer Wartezeit keine anderen
Channels. Twitchs gemeinsames Chat-Limit pausiert weiterhin alle Chat-Sendungen;
ein Moderationslimit gilt für den betroffenen Broadcaster.
Bei unklarem Netzwerk-Timeout wird eine Chat-Antwort nicht erneut
gesendet. Eine gebuchte Spielauszahlung wird dadurch nicht erneut ausgeführt.
Über zwei Minuten alte Nachrichten/Aktionen werden nicht nachträglich ausgeführt.
Bereits verbuchte Spiele bleiben auch bei einer fehlgeschlagenen Chat-Antwort
verbucht; `!coins` zeigt den aktuellen Stand. Bei sehr großen Channels kann
deshalb ein höherer Command-Cooldown sinnvoll sein.

Bei zehn ausstehenden Antworten in einem Channel oder 50 insgesamt werden neue
Commands vor ihrer Ausführung übersprungen und Timer vorerst nicht eingeplant.
Solche übersprungenen Commands führen keine Spiel- oder Überweisungsbuchungen aus.
Das automatische Daily wird unabhängig von der Antwort-Warteschlange gutgeschrieben.
Im Chat wird dafür keine weitere Meldung erzeugt, die die Warteschlange zusätzlich
füllen würde. Bereits angenommene Commands können bei einem späteren Ausfall
trotzdem ohne zugestellte Antwort bleiben; ihre gespeicherten Ergebnisse werden
nicht erneut ausgeführt.

**Verbindung & Versand** im Dashboard zeigt getrennt den Empfangsstatus, letzte
empfangene Chatnachricht, letzten erfolgreichen Versand, letzte ausgeführte
Moderation, letzte Live-Prüfung, wartende Nachrichten und deren Alter. Fehler,
abgelaufene Aufträge und wegen Auslastung übersprungene Commands werden für die
letzten 24 Stunden gezählt. Ein fehlender Zeitstempel bedeutet „noch nicht
bestätigt“, nicht automatisch eine kaputte Verbindung. Live-Prüfungen erfolgen
bei fälligen Live-Timern. AutoMod-Protokolle unterscheiden auch abgelaufene und
abgebrochene Aktionen. „Bot pausieren“ verwirft alle wartenden Aufträge und bleibt
auch mit einem unvollständigen Command-Entwurf bedienbar; der Entwurf bleibt im
Formular erhalten.

Die Datenbank wird beim Start automatisch erweitert; vorhandene Einstellungen,
Guthaben und wartende Nachrichten bleiben erhalten. Der Versand ist für einen
aktiven Botprozess ausgelegt.

Access-/Refresh-Tokens liegen verschlüsselt in SQLite und werden nicht an den
Browser ausgeliefert. Twitch-Tokens werden beim Start und mindestens stündlich
validiert; Refresh-Tokens werden bei Bedarf erneuert. Bei widerrufener Freigabe
wird der Channel deaktiviert und die Web-Sitzung ungültig. Sessions und OAuth-State
werden nur als Hash gespeichert; mutierende APIs benötigen ein CSRF-Token.

Tests: `bash scripts/check.sh`. Der automatisierte Testlauf verwendet temporäre
Datenbanken und simulierte Twitch-Antworten. Für den Live-Test nach Einrichtung:
Anmeldung → Bot hinzufügen → `!daily`, `!coins`, `!hug`, Gambling → AutoMod mit
einem gewöhnlichen Zuschauer testen → pausieren. Der reale OAuth-/Webhook-Rundlauf
braucht die Produktions-Credentials und eine öffentlich erreichbare HTTPS-URL.

Technische Referenzen: [Chat-Autorisierung](https://dev.twitch.tv/docs/chat/authenticating/),
[EventSub-Webhooks](https://dev.twitch.tv/docs/eventsub/handling-webhook-events/),
[Token-Validierung](https://dev.twitch.tv/docs/authentication/validate-tokens/),
[Chat- und Moderations-API](https://dev.twitch.tv/docs/api/reference/).
