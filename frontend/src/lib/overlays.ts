export const sources = ["alerts", "chat", "activity"] as const;
export type Source = typeof sources[number];
export const sourceNames: Record<Source, string> = {
  alerts: "Alerts",
  chat: "Chatbox",
  activity: "Letzte Aktivitäten",
};

export const events = {
  follow: { label: "Follow", symbol: "♡", name: "Mondfuchs", amount: 1, subscription: "channel.follow" },
  sub: { label: "Abo", symbol: "✦", name: "Nachtpixel", amount: 1, subscription: "channel.subscribe" },
  resub: { label: "Resub", symbol: "↻", name: "Sternfalter", amount: 6, subscription: "channel.subscription.message" },
  gift: { label: "Geschenkabo", symbol: "◇", name: "MochiMaus", amount: 5, subscription: "channel.subscription.gift" },
  cheer: { label: "Bits", symbol: "⚡︎", name: "Nova", amount: 500, subscription: "channel.cheer" },
  raid: { label: "Raid", symbol: "↗", name: "Pixelparty", amount: 24, subscription: "channel.raid" },
};
export type Kind = keyof typeof events;
export const kinds = Object.keys(events) as Kind[];

export const positions = {
  "top-left": "Oben links", top: "Oben mittig", "top-right": "Oben rechts",
  left: "Mittig links", center: "Mitte", right: "Mittig rechts",
  "bottom-left": "Unten links", bottom: "Unten mittig", "bottom-right": "Unten rechts",
};

export type Appearance = {
  enabled: boolean;
  accent: string;
  text_color: string;
  background: string;
  opacity: number;
  radius: number;
  font: "sans" | "serif" | "mono" | "rounded";
  font_size: number;
  animation: "none" | "fade" | "slide" | "pop";
  position: keyof typeof positions;
  width: number;
  height: number;
};
export type AlertDesign = { enabled: boolean; title: string; image: string };
export type AlertSettings = Appearance & {
  duration: number;
  sound: "off" | "chime" | "sparkle";
  volume: number;
  events: Record<Kind, AlertDesign>;
};
export type ChatSettings = Appearance & {
  duration: number;
  limit: number;
  hide_bots: boolean;
  hide_commands: boolean;
  name_colors: boolean;
};
export type ActivitySettings = Appearance & { limit: number; types: Kind[] };
export type SettingsBySource = { alerts: AlertSettings; chat: ChatSettings; activity: ActivitySettings };
export type Settings = SettingsBySource[Source];

export type Alert = { id: number; created: number; kind: Kind; name: string; amount: number; test?: boolean };
export type Chat = { id: number; created: number; name: string; color: string | null; parts: { text: string; emote?: string }[] };
export type Feed = {
  [S in Source]: {
    source: S;
    settings: SettingsBySource[S];
    revision: number;
    cursor: number;
    server_time: number;
    events: S extends "chat" ? Chat[] : Alert[];
  }
}[Source];

export function example(kind: Kind, id = 1): Alert {
  return { kind, id, created: Date.now() / 1000, name: events[kind].name, amount: events[kind].amount };
}

let audio: AudioContext | undefined;

export function alertSound(sound: AlertSettings["sound"], volume: number) {
  if (sound === "off" || volume === 0 || !window.AudioContext) return;
  try {
    const context = audio ??= new AudioContext();
    const play = () => {
      const start = context.currentTime + 0.015;
      const notes = sound === "chime" ? [587, 880] : [659, 831, 988, 1319];
      notes.forEach((frequency, index) => {
        const note = context.createOscillator();
        const level = context.createGain();
        const at = start + index * 0.095;
        note.type = "sine";
        note.frequency.value = frequency;
        level.gain.setValueAtTime(0.0001, at);
        level.gain.exponentialRampToValueAtTime(volume * 0.0015, at + 0.018);
        level.gain.exponentialRampToValueAtTime(0.0001, at + 0.35);
        note.connect(level);
        level.connect(context.destination);
        note.start(at);
        note.stop(at + 0.36);
        note.onended = () => { note.disconnect(); level.disconnect(); };
      });
    };
    if (context.state === "running") play();
    else {
      const requested = performance.now();
      void context.resume().then(() => { if (performance.now() - requested < 1000) play(); }).catch(() => undefined);
    }
  } catch {
    // Some browser sources disable audio. The visual alert still runs.
  }
}
