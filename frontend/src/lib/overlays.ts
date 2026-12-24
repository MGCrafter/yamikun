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
  reward: { label: "Kanalpunkte", symbol: "✧", name: "Mondfuchs", amount: 500, subscription: "channel.channel_points_custom_reward_redemption.add" },
};
export type Kind = keyof typeof events;
export type StandardKind = Exclude<Kind, "reward">;
export const kinds = Object.keys(events) as Kind[];
export const standardKinds = kinds.filter((kind): kind is StandardKind => kind !== "reward");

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
export type SoundMode = "inherit" | "off" | "chime" | "sparkle" | "clip";
export type AlertDesign = { enabled: boolean; title: string; image: string; clip: string; sound_mode: SoundMode };
export type Reward = { id: string; label: string; cost: number; enabled: boolean };
export type RewardDesign = AlertDesign & Pick<Reward, "label" | "cost">;
export const rewardTitle = "{name} löst {reward} ein!";
export type AlertSettings = Appearance & {
  duration: number;
  sound: "off" | "chime" | "sparkle";
  volume: number;
  events: Record<StandardKind, AlertDesign>;
  rewards: Record<string, RewardDesign>;
};
export type ChatSettings = Appearance & {
  duration: number;
  limit: number;
  hide_bots: boolean;
  hide_commands: boolean;
  name_colors: boolean;
  message_layout: "compact" | "block";
  show_badges: boolean;
};
export type ActivitySettings = Appearance & { limit: number; types: StandardKind[] };
export type SettingsBySource = { alerts: AlertSettings; chat: ChatSettings; activity: ActivitySettings };
export type Settings = SettingsBySource[Source];

export type AlertAudio = { mode: Exclude<SoundMode, "inherit">; clip: string; volume: number };
type AlertInfo = { id: number; created: number; name: string; amount: number; test?: boolean; test_audio?: AlertAudio };
export type Alert = AlertInfo & ({ kind: StandardKind } | { kind: "reward"; reward: string; reward_id: string });
export type ChatBadge = { url: string; title: string };
export type Chat = {
  id: number; created: number; name: string; color: string | null;
  parts: { text: string; emote?: string }[]; badges?: ChatBadge[];
};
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

export function example(kind: Kind, id = 1, rewardId = "", info?: Pick<Reward, "label" | "cost">): Alert {
  if (kind === "reward") return {
    kind, id, created: Date.now() / 1000, name: events.reward.name, amount: info?.cost ?? events.reward.amount,
    reward_id: rewardId, reward: info?.label ?? "Sound-Effekt",
  };
  return { kind, id, created: Date.now() / 1000, name: events[kind].name, amount: events[kind].amount };
}

export function alertDesign(settings: AlertSettings, value: Alert): AlertDesign | undefined {
  return value.kind === "reward" ? settings.rewards[value.reward_id] : settings.events[value.kind];
}

let audio: AudioContext | undefined;

export function selectedSound(settings: AlertSettings, design: AlertDesign): Exclude<SoundMode, "inherit"> {
  const mode = design.sound_mode ?? (design.clip ? "clip" : "inherit");
  return mode === "inherit" ? settings.sound : mode;
}

export function alertAudio(settings: AlertSettings, design: AlertDesign): AlertAudio {
  const mode = selectedSound(settings, design);
  return { mode, clip: mode === "clip" ? design.clip : "", volume: settings.volume };
}

export async function playAlertSound({ mode, clip, volume }: AlertAudio, duration: number, signal: AbortSignal, key?: string, upload?: Blob) {
  if (mode !== "clip") {
    alertSound(mode, volume, signal);
    return;
  }
  if (volume === 0 || !window.AudioContext) return;
  const context = audio ??= new AudioContext();
  const ready = context.state === "running" ? Promise.resolve(true) : context.resume().then(() => true, () => false);
  const source = upload ?? await fetch(`/api/overlay/sounds/${encodeURIComponent(clip)}`, {
    signal, cache: "no-store",
    credentials: key ? "omit" : "same-origin",
    headers: key ? { Authorization: `Bearer ${key}` } : undefined,
  });
  if (source instanceof Response && !source.ok) throw new Error("sound_missing");
  const buffer = await context.decodeAudioData(await source.arrayBuffer());
  if (signal.aborted || !(await ready) || signal.aborted) return;
  const track = context.createBufferSource();
  const gain = context.createGain();
  track.buffer = buffer;
  gain.gain.value = volume / 100;
  track.connect(gain);
  gain.connect(context.destination);
  const stop = () => track.stop();
  signal.addEventListener("abort", stop, { once: true });
  track.onended = () => {
    signal.removeEventListener("abort", stop);
    track.disconnect();
    gain.disconnect();
  };
  track.start(0, 0, Math.min(duration, buffer.duration));
}

function alertSound(sound: AlertSettings["sound"], volume: number, signal: AbortSignal) {
  if (sound === "off" || volume === 0 || !window.AudioContext) return;
  try {
    const context = audio ??= new AudioContext();
    const play = () => {
      if (signal.aborted) return;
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
        const stop = () => note.stop();
        signal.addEventListener("abort", stop, { once: true });
        note.start(at);
        note.stop(at + 0.36);
        note.onended = () => {
          signal.removeEventListener("abort", stop);
          note.disconnect();
          level.disconnect();
        };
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
