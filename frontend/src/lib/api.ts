// Schmaler Fetch-Client gegen die Bot-API. Alle Discord-IDs sind Strings.

export type Rarity = { key: string; label: string; color: string };
export type Guild = { id: string; name: string };

export type Me = {
  authenticated: boolean;
  user_id?: string;
  username?: string;
  avatar?: string | null;
  can_edit_cards?: boolean;
  can_manage_global_assets?: boolean;
  csrf?: string;
  guilds?: Guild[];
  member_guilds?: Guild[];
  rarities: Rarity[];
};

export type Card = {
  id: string;
  name: string;
  rarity: string;
  rarity_label: string;
  color: string;
  url: string | null;
  game?: string;
  count?: number;
};

export type Overview = {
  guild: Guild;
  stats: {
    card_types: number;
    games: number;
    collectors: number;
    total_owned: number;
    channel_label: string;
  };
  rarity_distribution: { key: string; label: string; color: string; count: number }[];
};

export type GameCfg = {
  name: string;
  interval: number;
  cap: number;
  emoji: string;
  emoji_display: string;
  aliases: string[];
};
export type GamesData = {
  guild: Guild;
  games: GameCfg[];
  channels: { id: string; name: string }[];
  channel_id: string | null;
};

export type EconomyRow = {
  rank: number;
  user_id: string;
  name: string;
  avatar?: string | null;
  level: number;
  xp: number;
  coins: number;
};
/** Wer Coins bekommen kann. `users_more`: Es gibt mehr Treffer, als hier stehen. */
export type CoinUsers = { users: { id: string; name: string }[]; users_more: boolean };
export type EconomyData = CoinUsers & {
  leaderboard: EconomyRow[];
  /** Die Rangliste ist abgeschnitten. */
  more: boolean;
};

export type Collector = {
  user_id: string;
  name: string;
  avatar?: string | null;
  game_count: number;
  yami_count: number;
};
export type InventoryUser = {
  user_id: string;
  name: string;
  avatar?: string | null;
  game_cards: Card[];
  yami_cards: Card[];
};

export class ApiError extends Error {
  constructor(public status: number, public code: string) {
    super(code);
  }
}

let csrfToken = "";
let userId = "";
export function setSession(me: Me) {
  csrfToken = me.csrf ?? "";
  userId = me.user_id ?? "";
}

async function send(path: string, init: RequestInit) {
  const res = await fetch(path, { credentials: "include", ...init }).catch(() => {
    throw new ApiError(0, "network");
  });
  if (!res.ok) {
    let code = `http_${res.status}`;
    try {
      const j = await res.json();
      if (j?.error) code = j.error;
    } catch {
      /* kein JSON-Body */
    }
    throw new ApiError(res.status, code);
  }
  return res.json();
}

/**
 * Schickt eine Änderung ab. Hat sich die Person inzwischen in einem anderen Tab neu
 * angemeldet, passt nur das Token nicht mehr: Dann wird es geholt und einmal wiederholt,
 * statt dass der eingegebene Text beim Neuladen verloren geht.
 */
async function change(path: string, body: BodyInit, headers: Record<string, string> = {}) {
  const attempt = () =>
    send(path, { method: "POST", headers: { ...headers, "X-CSRF-Token": csrfToken }, body });
  try {
    return await attempt();
  } catch (error) {
    if (!(error instanceof ApiError && error.code === "bad_csrf")) throw error;
  }
  const me: Me = await send("/api/me", {});
  if (!me.authenticated) throw new ApiError(401, "unauthorized");
  // Ein anderes Konto darf nicht abschicken, was für das bisherige gedacht war.
  if ((me.user_id ?? "") !== userId) throw new ApiError(403, "other_account");
  setSession(me);
  return attempt();
}

export const api = {
  async get(path: string) {
    return send(path, {});
  },
  async post(path: string, body?: unknown) {
    return change(path, JSON.stringify(body ?? {}), { "Content-Type": "application/json" });
  },
  // Multipart-Upload (Datei).
  async upload(path: string, form: FormData) {
    return change(path, form);
  },
};

export const UPLOAD_ERRORS: Record<string, string> = {
  size: "Datei zu groß — maximal 70 MB, 50 Megapixel und 1500 Einzelbilder.",
  type: "Dateityp nicht unterstützt — erlaubt sind PNG, JPG, GIF und WebP.",
  fields: "Bitte alle Felder ausfüllen.",
  noimg: "Bitte ein Bild auswählen.",
  name: "Ungültiger Name — mindestens ein Buchstabe oder eine Ziffer nötig.",
  bad_csrf: "Deine Sitzung passt nicht mehr. Melde dich in einem neuen Tab neu an und versuche es dann hier noch einmal.",
  card_editor_only: "Das Verwalten von Karten ist auf bestimmte Personen beschränkt.",
  not_enough: "Du brauchst 5 Karten dieser Seltenheit.",
  no_target: "Es gibt keine Karte der nächsthöheren Seltenheit in diesem Pool.",
  no_next: "Diese Seltenheit lässt sich nicht fusionieren (Legendary ist das Maximum).",
  no_cards: "Hier gibt es keine Karten.",
  no_duplicate: "Nur Duplikate können zerlegt werden — ein Exemplar bleibt immer im Album.",
  card_not_found: "Diese Spielkarte existiert nicht mehr.",
  game_not_found: "Dieses Spiel hat keinen Kartenpool.",
  not_enough_shards: "Du hast nicht genügend Arkansplitter für diesen Booster.",
  global_owner_only: "Nur globale Owner dürfen Guthaben und Inventare ändern.",
  forbidden: "Kein Zugriff.",
  cooldown: "Bitte warte ein paar Minuten, bevor du die nächste Anfrage sendest.",
  no_owners: "Für diesen Server sind keine WebOwner hinterlegt.",
  no_delivery: "Kein WebOwner konnte erreicht werden (DMs evtl. gesperrt).",
  already_editor: "Du kannst Spiele direkt anlegen — eine Anfrage ist nicht nötig.",
  bad_channel: "Bitte einen gültigen Text-Channel wählen.",
  forbidden_channel: "Ich darf in diesem Channel nicht schreiben.",
  too_many: "Maximal 25 Themen möglich.",
  no_guild: "Server nicht erreichbar — läuft der Bot?",
  forbidden_nick: "Dem Bot fehlt die Berechtigung zum Ändern des Nicknames.",
  nick_failed: "Nickname konnte nicht gesetzt werden.",
  avatar_unsupported: "Server-Avatar wird von Discord für Bots hier nicht unterstützt.",
  send_failed: "Nachricht konnte nicht gesendet werden.",
  empty: "Bitte gib einen Text (oder Titel) ein.",
  not_found: "Dieser Eintrag existiert nicht mehr.",
  msg_gone: "Die Nachricht gibt es auf Discord nicht mehr.",
  // Validierung / Härtung
  too_long: "Text ist zu lang — bitte kürzen (Discord-Limit überschritten).",
  bad_url: "Bitte eine gültige http(s)-Bild-URL angeben.",
  welcome_channel: "Bitte einen Willkommens-Channel wählen, wenn das System aktiviert ist.",
  boost_channel: "Bitte einen Channel wählen, wenn die Boost-Nachricht aktiviert ist.",
  twitch_config: "Für Twitch Live bitte einen gültigen Twitch-Kanal und Discord-Channel wählen.",
  amount_range: "Betrag außerhalb des erlaubten Bereichs.",
  bad_category: "Ungültige Kategorie.",
  bad_kind: "Ungültige Auswahl.",
  bad_user: "Ungültige Nutzer-Auswahl.",
  bad_guild: "Server nicht gefunden.",
  cog_missing: "Modul ist nicht geladen.",
  message_not_found: "Die angegebene Nachricht wurde nicht gefunden.",
  forbidden_reaction: "Dem Bot fehlt die Berechtigung, Reaktionen hinzuzufügen.",
  invalid_emoji: "Das ist kein gültiges Emoji (oder das Server-Emoji ist nicht nutzbar).",
  role_unassignable: "Der Bot kann diese Rolle nicht vergeben. Sie steht über der Bot-Rolle oder wird von einer Integration verwaltet.",
  role_forbidden: "Du kannst nur Rollen unter deiner eigenen höchsten Rolle auswählen und brauchst „Rollen verwalten“.",
  role_privileged: "Rollen mit Verwaltungs- oder Moderationsrechten vergibt Yami nicht automatisch. Gib sie den Mitgliedern von Hand.",
  needs_manage_channels: "Für die Voice-Einstellungen brauchst du das Recht „Kanäle verwalten“.",
  needs_ban_members: "Für einen Honeypot, der bannt, brauchst du das Recht „Mitglieder bannen“.",
  channel_forbidden: "In diesem Channel darfst du selbst nicht schreiben, deshalb schreibt Yami dort auch nicht für dich.",
  ping_forbidden: "Mindestens eine der gewählten Rollen darfst du in diesem Channel selbst nicht erwähnen.",
  channel_unknown: "Diesen Channel gibt es auf dem Server nicht (mehr).",
  bot_starting: "Yami verbindet sich gerade mit Discord. Versuche es gleich noch einmal.",
  required_role_unknown: "Die gewählte Voraussetzungs-Rolle existiert nicht (mehr).",
  unauthorized: "Nicht angemeldet. Melde dich in einem neuen Tab an, dann bleibt hier alles stehen.",
  bad_request: "Die Anfrage war ungültig. Lade die Seite neu und versuche es noch einmal.",
  bad_id: "Ungültige ID.",
  card_exists: "Diese Karte gibt es schon. Ein neues Bild setzt du bei der vorhandenen Karte über „Bild ersetzen“.",
  unknown_game: "Dieses Spiel ist nicht eingetragen.",
  same_alias: "Der Alias ist derselbe Name wie das Spiel.",
  guild_not_found: "Server nicht erreichbar — läuft der Bot?",
  invalid_voice_category: "Diese Voice-Kategorie gibt es auf dem Server nicht (mehr).",
  invalid_voice_lobby: "Diesen Voice-Channel gibt es auf dem Server nicht (mehr).",
  voice_cog_unavailable: "Das Voice-Modul ist nicht geladen.",
  bot_missing_voice_permissions: "Dem Bot fehlen die Rechte „Kanäle verwalten“ oder „Mitglieder verschieben“.",
  discord_voice_setup_failed: "Discord hat die Einrichtung abgelehnt. Versuche es gleich noch einmal.",
  discord_voice_disable_failed: "Discord konnte die Lobby nicht löschen. Versuche es gleich noch einmal.",
  network: "Keine Verbindung zum Server. Prüfe dein Internet und versuche es noch einmal.",
  too_many_reactions: "An der Nachricht hängen schon 20 verschiedene Emojis, mehr erlaubt Discord nicht.",
  thread_archived: "Der Thread ist archiviert. Öffne ihn in Discord wieder und versuche es dann noch einmal.",
  discord_busy: "Discord hat gerade eine Störung. Versuche es gleich noch einmal.",
  reaction_rejected: "Discord hat die Reaktion abgelehnt. Prüfe Nachrichten-ID und Emoji.",
  image_size: "Das Bild ist zu groß. Als Anhang erlaubt Discord 10 MB (ab Boost-Level 2: 50 MB), im Embed gehen bis zu 50 MB und 50 Megapixel.",
  avatar_size: "Das Bild ist zu groß. Für Avatare erlaubt Discord höchstens 10 MB.",
  storage_full: "Der Platz für Nachrichtenbilder ist voll (500 MB pro Server). Lösche zuerst ältere Nachrichten mit Bild.",
  upload_busy: "Es werden schon mehrere Bilder von dir hochgeladen. Warte kurz, bis sie fertig sind.",
  delete_failed: "Discord hat die Nachricht gerade nicht gelöscht. Versuche es gleich noch einmal.",
  delete_forbidden: "Yami kommt nicht mehr an die Nachricht. Gib dem Bot im Channel „Kanal anzeigen“ und „Nachrichtenverlauf anzeigen“ und versuche es noch einmal.",
  channel_hidden: "Diesen Channel kannst du selbst nicht sehen, deshalb nutzt Yami ihn auch nicht für dich.",
  discord_down: "Discord antwortet gerade nicht. Versuche es in ein paar Minuten noch einmal.",
  other_account: "Du bist inzwischen mit einem anderen Konto angemeldet. Lade die Seite neu, um damit weiterzumachen.",
  voice_forbidden: "Diese Lobby oder Kategorie darfst du selbst nicht verwalten, deshalb ändert Yami dort auch nichts für dich.",
  disk_full: "Yamis Speicherplatz ist fast voll, deshalb wurde das Bild nicht gespeichert. Sag dem Betreiber des Bots Bescheid.",
};

export function errText(e: unknown): string {
  if (e instanceof ApiError) {
    if (UPLOAD_ERRORS[e.code]) return UPLOAD_ERRORS[e.code];
    if (e.status === 429) return "Zu viele Anfragen. Warte einen Moment und versuche es noch einmal.";
    if (e.status >= 500) return "Der Server hat gerade ein Problem. Versuche es gleich noch einmal.";
    return `Fehler (${e.code}).`;
  }
  return "Unerwarteter Fehler.";
}
