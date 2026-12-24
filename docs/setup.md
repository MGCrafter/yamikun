# Einrichtung & Konfiguration

[Zurück zur README](../README.md)

## Server-übergreifendes Verhalten

Der Bot ist für mehrere Discord-Server gedacht.

Global pro User gespeichert werden:

- Coins
- XP und Level
- Karten-Inventare
- Booster-Packs
- Daily/Shop-Effekte
- Freundschaften und Friendship-XP
- Achievement-Freischaltungen

Pro Server gespeichert werden:

- Channels
- Rollen
- WebPanel-/Feature-Einstellungen
- getrackte Spiele
- Ticket-Konfiguration und Transcripts (kopierte Anhänge liegen unter `static/transcripts/`, siehe [Ticket-Anhänge](#ticket-anhänge))
- Audit-/Welcome-/Boost-/ReactionRole-Einstellungen

## Voraussetzungen lokal

- Python 3.12 empfohlen (wie im Docker-Image)
- Node.js 22
- npm
- Discord Developer Portal Zugriff

Empfohlen mit venv:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

Frontend installieren:

```bash
cd frontend
npm ci
npm run build
```

## Discord Developer Portal

1. Discord Developer Portal öffnen: https://discord.com/developers/applications
2. New Application erstellen.
3. Unter Bot einen Bot anlegen und Token kopieren.
4. Unter Bot → Privileged Gateway Intents aktivieren:
   - Message Content Intent
   - Server Members Intent
5. Optional für Spiel-/Presence-Karten:
   - Presence Intent aktivieren
   - `PRESENCE_INTENT=1` setzen
6. Unter OAuth2 → URL Generator:
   - Scopes: `bot`, `applications.commands`
   - Bot Permissions mindestens:
     - View Channels, Send Messages, Embed Links und Read Message History
     - Manage Messages
     - Use Application Commands
     - Manage Roles und Add Reactions, falls Reaction Roles/Auto-Rollen genutzt werden
     - Connect, Speak, Manage Channels, Move Members und Manage Roles für das Join-to-Create-Voice-System
       (ohne Manage Roles entstehen Channels, aber Sperren, Verstecken und Freigeben schlagen fehl;
       ohne Speak kann der Bot Sprechsperren aus der Kategorie nicht übernehmen)
     - Create Private Threads, Send Messages in Threads und Manage Threads für Tickets
       (ohne Manage Threads bleiben geschlossene Tickets beschreibbar, ohne Read Message History
       lassen sie sich nicht schließen)
     - Mention @everyone, @here, and All Roles („Alle Rollen erwähnen“) für Rollen-Pings bei Tickets,
       LFG, Twitch Live und Ankündigungen. Ohne das Recht steht der Ping bei Rollen, die nicht für alle
       erwähnbar sind, nur als Text da. @everyone pingt der Bot nie von sich aus.
     - Ban Members, falls der Honeypot bannen soll

## Konfiguration

Kopiere die Vorlage:

```bash
cp .env.example .env
```

Wichtige Variablen:

```env
DISCORD_TOKEN=
GUILD_ID=
PRESENCE_INTENT=1
WEB_ENABLED=1
WEB_BASE_URL=https://deine-domain.example
OAUTH_CLIENT_ID=
TWITCH_CLIENT_ID=
TWITCH_CLIENT_SECRET=
OAUTH_CLIENT_SECRET=
WEB_HOST=0.0.0.0
WEB_PORT=8080
WEB_OWNER_IDS=

# Optional; Standardwerte für schnelle Discord-Kartenbilder
CARD_IMAGE_WEBP_QUALITY=82
CARD_IMAGE_MAX_DIMENSION=1200
CARD_IMAGE_ANIMATED_MAX_DIMENSION=960
CARD_IMAGE_MAX_FRAMES=80
CARD_IMAGE_MAX_BYTES=6291456
```

> **`GUILD_ID` leer lassen, sobald der Bot auf mehr als einem Server ist.** Der Eintrag ist nur für einen einzelnen Test-Server gedacht: Slash-Commands gibt es dann ausschließlich dort, **auf allen anderen Servern verschwinden sie**. Der Bot schreibt beim Start eine Warnung ins Log, solange `GUILD_ID` gesetzt ist.

Mit `GUILD_ID` erscheinen Slash-Commands sofort auf diesem Server. Ohne `GUILD_ID` synchronisiert Discord sie global, was bis zu etwa einer Stunde dauern kann. Entfernst du den Eintrag wieder, räumt der Bot beim nächsten Start die Commands des Test-Servers auf, damit sie dort nicht doppelt stehen. Beim ersten Start nach dem Update sucht er einmalig auf allen Servern nach solchen Resten.

Hochgeladene Sammel- und Yami-Karten werden automatisch als kompakte WebP-Dateien gespeichert. Zu große Bilder werden verkleinert, lange Animationen auf höchstens 80 Frames begrenzt und Animationen über dem Dateilimit als schnelles Standbild abgelegt. Originale über 50 Megapixel, mit mehr als 1500 Einzelbildern oder mit insgesamt über 800 Megapixeln in allen Einzelbildern lehnt das Panel ab. Beim ersten Start nach dem Update migriert der Bot vorhandene lokale PNG-, JPEG-, GIF- und übergroße WebP-Karten unter `/data/static/` und aktualisiert deren URLs in der Datenbank. Die `CARD_IMAGE_*`-Variablen sind optional; ohne Einträge gelten die oben gezeigten Standardwerte.

## WebPanel/OAuth

Für das WebPanel brauchst du im Discord Developer Portal unter OAuth2 → Redirects:

```text
<WEB_BASE_URL>/callback
```

Beispiel:

```text
https://yumikun.example/callback
```

`WEB_BASE_URL` muss öffentlich erreichbar sein, damit Discord OAuth und hochgeladene Bilder funktionieren.

Zugriff im Admin-Panel bekommt, wer auf einem Server mit dem Bot die Berechtigung „Server verwalten“ hat. Die Rechte werden bei jedem Zugriff neu geprüft; wer sie verliert, verliert auch den Panel-Zugriff sofort.

Karten, Coins und Inventare gelten auf allen Servern. Nur die Discord-User-IDs in `WEB_OWNER_IDS` dürfen sie ändern: Karten anlegen, bearbeiten, löschen und vergeben (Panel, `/gamereward addcard`, `removecard`, `givecard`, `/yamicard add`, `remove`), Guthaben ändern (auch `/level coins`) und fremde Inventarkarten löschen. Bei leerer Liste sind diese Aktionen gesperrt. Normale Admins können Karten weiterhin ansehen und serverbezogene Funktionen nutzen.

Reaction Roles, Auto-Rollen und die LFG-Rolle kann nur einrichten, wer selbst „Rollen verwalten“ hat, und nur für Rollen unter der eigenen höchsten Rolle. Rollen mit Verwaltungs- oder Moderationsrechten vergibt der Bot nie automatisch, auch nicht über ältere Einträge.

Der Bot tut nichts, was der Admin selbst nicht dürfte. Im Panel brauchst du deshalb zusätzlich:

- „Kanäle verwalten“ für die Voice-Einstellungen, auch in der Lobby und der Kategorie, die du neu auswählst, umbenennst oder löschen lässt
- „Mitglieder bannen“, um einen Honeypot mit Ban einzuschalten
- Schreibrechte im Ziel-Channel für alles, was der Bot dort von sich aus schreibt: Ankündigungen (auch zum Löschen), Ticket-Panel, Willkommen, Boost, Level-Up, Twitch Live, Booster-Meldungen, Audit- und Ticket-Log. Geprüft wird nur, was du änderst; Abschalten geht immer
- das Recht, eine Rolle selbst zu erwähnen, wenn der Bot sie für dich pingen soll (Ankündigungen, Twitch Live, Support-Rolle)

Für Slash-Commands, die festlegen, wo oder was der Bot schreibt, gilt dasselbe. Das Recht für den Command selbst („Kanäle verwalten“ oder „Server verwalten“) zählt nur, wenn du es auf dem ganzen Server hast, nicht nur in einem Channel.

Booster gelten auf allen Servern. Kürzere Intervalle als 30 Minuten oder mehr als 12 Booster pro Tag wirken deshalb nur auf Servern, deren Besitzer in `WEB_OWNER_IDS` steht.

## Ticket-Anhänge

Beim Schließen eines Tickets kopiert der Bot die Anhänge nach `static/transcripts/`, weil Discord-Links nach etwa einem Tag ablaufen. Dafür gelten feste Grenzen:

- 10 MB pro Datei und 50 MB pro Ticket. Größere Dateien behalten nur den Discord-Link.
- 500 MB pro Server. Darüber löscht der Bot die ältesten Anhänge. Der Text der Transcripts bleibt.
- Ist der Server voll, weichen zuerst die ältesten Anhänge von Mitgliedern, deren Tickets zusammen mehr als 50 MB belegen. So kann niemand mit vielen Tickets die Anhänge der anderen verdrängen.
- Sind auf dem Datenträger weniger als 200 MB frei, kopiert der Bot keine Anhänge mehr, und auch das Panel nimmt keine Bilder an. Den Rest braucht die Datenbank.

Bilder aus dem Panel haben eigene Grenzen, siehe [Speicherplatz](deployment.md#daten--backups).

## Lokal starten

Backend/Bot:

```bash
. .venv/bin/activate
python bot.py
```

Frontend nur entwickeln:

```bash
cd frontend
npm run dev
```

Gebautes Frontend erzeugen:

```bash
cd frontend
npm run build
```

## Troubleshooting

### Bot startet nicht wegen Intents

Im Discord Developer Portal prüfen:

- Message Content Intent aktiv
- Server Members Intent aktiv
- Presence Intent nur nötig, wenn `PRESENCE_INTENT=1` gesetzt ist

### Slash-Commands erscheinen nicht

- Ist `GUILD_ID` gesetzt? Dann gibt es die Commands nur auf diesem einen Server. Eintrag entfernen und den Bot neu starten.
- Ohne `GUILD_ID` kann Discord globale Commands erst nach bis zu etwa einer Stunde anzeigen.
- Nur für einen Bot auf einem einzelnen Test-Server: Mit `GUILD_ID` erscheinen sie sofort.
- Bot muss mit Scope `applications.commands` eingeladen sein.

### WebPanel Login schlägt fehl

Prüfen:

- `WEB_ENABLED=1`
- `WEB_BASE_URL` korrekt und öffentlich erreichbar
- Discord OAuth Redirect exakt `<WEB_BASE_URL>/callback`
- `OAUTH_CLIENT_ID` und `OAUTH_CLIENT_SECRET` korrekt
- Browser-Cookies nicht blockiert

### Uploads/Bilder funktionieren nicht

Prüfen:

- `WEB_BASE_URL` ist öffentlich erreichbar
- `/data` ist persistent gemountet
- `static/` bzw. `/data/static/` ist beschreibbar
- Dateityp ist PNG, JPG, GIF oder WebP

### CapRover verliert Daten nach Deploy

Dann fehlt fast immer das Persistent Directory auf `/data`. Ohne `/data`-Mount verschwindet SQLite-Datenbestand beim Container-Wechsel.
