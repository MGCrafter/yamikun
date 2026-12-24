import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Icon } from "../components/Icon";
import { Field } from "../components/ui/Field";
import { ThemeToggle } from "../components/ui/ThemeToggle";
import { ActivityOverlay, AlertOverlay, ChatOverlay } from "../components/TwitchOverlay";
import { useUnsavedWarning } from "../lib/useUnsavedWarning";
import {
  alertAudio, events, example, kinds, playAlertSound, positions, rewardTitle, selectedSound, sourceNames, sources, standardKinds,
  type AlertDesign, type Appearance, type Chat, type Kind, type Reward, type Settings, type SoundMode, type Source,
} from "../lib/overlays";
import "./twitch-overlays.css";

type Connection = "connected" | "connecting" | "permission" | "bot" | "error";
type Widget = { settings: Settings; version: string; url: string | null; issued: boolean; events: Record<string, Connection> };
type Dashboard = {
  csrf: string; login: string; configured: boolean; needs_permission: boolean;
  reward_permission: boolean; sounds: Record<string, string>; bot_ready: boolean; widgets: Record<Source, Widget>;
};
type Feedback = { message: string; error?: boolean };
// Eingaben merken sich, auf welchem gespeicherten Stand sie beruhen.
type Draft = { settings: Settings; base: Settings; version: string };
// Der Server ordnet die Felder anders an als ein neuer Entwurf.
const sorted = (_: string, value: unknown) => value && typeof value === "object" && !Array.isArray(value) ? Object.fromEntries(Object.entries(value).sort()) : value;
const same = (a: unknown, b: unknown) => JSON.stringify(a, sorted) === JSON.stringify(b, sorted);
const sourceIcons: Record<Source, string> = { alerts: "sparkle", chat: "twitch", activity: "scroll" };
const eventLabels: Record<string, string> = {
  ...Object.fromEntries(kinds.map(kind => [events[kind].subscription, events[kind].label])),
  "channel.chat.message": "Nachrichten",
  "channel.chat.message_delete": "Gelöschte Nachrichten",
  "channel.chat.clear": "Chat leeren",
  "channel.chat.clear_user_messages": "Timeouts und Banns",
};
const connectionLabels: Record<Connection, string> = {
  connected: "Verbunden", connecting: "Verbindet", permission: "Freigabe fehlt",
  error: "Verbindung gestört", bot: "Botkonto fehlt",
};
const presets = [
  { title: "Yami", colors: { accent: "#c4a4ff", text_color: "#ffffff", background: "#190e29", opacity: 92, radius: 16 } },
  { title: "Hell", colors: { accent: "#5b21b6", text_color: "#271444", background: "#fbf7ff", opacity: 96, radius: 10 } },
  { title: "Transparent", colors: { accent: "#fce29b", text_color: "#ffffff", background: "#151021", opacity: 0, radius: 0 } },
];
const sampleChat: Chat[] = [
  { id: 1, created: 0, color: "#fca5c5", name: "Mondfuchs", parts: [{ text: "Guten Abend zusammen!" }] },
  { id: 2, created: 0, color: "#9cebc9", name: "Nachtpixel", parts: [{ text: "Die Musik ist perfekt für heute." }],
    badges: [{ title: "VIP", url: "https://static-cdn.jtvnw.net/badges/v1/b817aba4-fad8-49e2-b88a-7cc744dfa6ec/3" }] },
  { id: 3, created: 0, color: "#fce29b", name: "MochiMaus", parts: [
    { text: "Die Idee fürs nächste Spiel gefällt mir! Wenn noch Platz ist, bin ich in der nächsten Runde gerne dabei. " },
    { text: "Kappa", emote: "25" },
  ] },
];
const sampleReward: AlertDesign = { enabled: true, title: rewardTitle, image: "", clip: "", sound_mode: "inherit" };
const soundModes: Record<SoundMode, string> = {
  inherit: "Standardton verwenden", off: "Stumm", chime: "Glocke", sparkle: "Funkeln", clip: "Eigene Audiodatei",
};

const errors: Record<string, string> = {
  unauthorized: "Deine Twitch-Sitzung ist abgelaufen. Melde dich erneut an.",
  bad_csrf: "Deine Twitch-Sitzung hat sich geändert. Lade die Seite neu.",
  invalid_overlay: "Prüfe die Eingaben. Aktive Alerts brauchen mindestens ein Ereignis. Bild-URLs müssen HTTPS verwenden.",
  not_configured: "Die Twitch-Anbindung wird noch eingerichtet.",
  source_disabled: "Aktiviere und speichere zuerst die Alerts-Quelle.",
  test_cooldown: "Warte einen Moment, bevor du den nächsten Test sendest.",
  sound_size: "Wähle eine Audiodatei bis 2 MB.",
  sound_format: "Die Datei konnte nicht gelesen werden. Unterstützt werden MP3, WAV und OGG.",
  sound_storage: "Dein Speicher für Alert-Sounds (16 MB) ist belegt. Entferne einen Sound, speichere und lade den neuen dann hoch, oder verwende eine kleinere Datei.",
  network: "Keine Verbindung zum Server. Prüfe dein Internet und versuche es noch einmal.",
  settings_changed: "Nicht gespeichert: Diese Quelle wurde inzwischen an anderer Stelle geändert, zum Beispiel in einem zweiten Tab.",
  sound_missing: "Der ausgewählte Sound ist nicht mehr verfügbar. Lade ihn erneut hoch.",
  reward_permission: "Erneuere die Twitch-Freigabe, damit Yami deine Kanalpunkte-Belohnungen lesen kann.",
  rewards_unavailable: "Twitch stellt für diesen Kanal keine Kanalpunkte-Belohnungen bereit.",
  reward_alert_missing: "Speichere zuerst den Alert für diese Kanalpunkte-Belohnung.",
  denied: "Die Twitch-Anmeldung wurde abgebrochen.",
  missing_scopes: "Twitch hat die benötigten Freigaben nicht bestätigt. Versuche es erneut.",
  twitch_unavailable: "Twitch ist gerade nicht erreichbar. Versuche es erneut.",
};

class RequestError extends Error {
  constructor(public code: string) {
    super(errors[code] ?? "Die Overlay-Einstellungen konnten nicht geladen oder gespeichert werden.");
  }
}

const savedMessage = "Gespeichert. Geöffnete OBS-Quellen übernehmen deine Änderungen automatisch.";
const clipIds = (designs: AlertDesign[]) => designs.map(design => design.clip).filter(Boolean);

async function api<T>(path = "", options: RequestInit = {}): Promise<T> {
  const response = await fetch(`/api/twitch/overlays${path}`, { ...options, cache: "no-store" })
    .catch(() => { throw new RequestError("network"); });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new RequestError(body.error);
  }
  return response.json();
}

function Toggle({ label, checked, onChange, disabled = false }: {
  label: string; checked: boolean; onChange: (value: boolean) => void; disabled?: boolean;
}) {
  return <label className="studio-toggle"><input type="checkbox" checked={checked} disabled={disabled} onChange={event => onChange(event.target.checked)} />{label}</label>;
}

function Range({ id, label, value, min, max, unit, hint, onChange }: {
  id: string; label: string; value: number; min: number; max: number; unit: string; hint?: string; onChange: (value: number) => void;
}) {
  return (
    <Field label={label} htmlFor={id} hint={hint}>
      <div className="studio-range">
        <input id={id} type="range" min={min} max={max} value={value} onChange={event => onChange(event.target.valueAsNumber)} />
        <output htmlFor={id}>{value}{unit}</output>
      </div>
    </Field>
  );
}

function Select<T extends string>({ id, label, choices, value, onChange }: {
  id: string; label: string; choices: Record<T, string>; value: T; onChange: (value: T) => void;
}) {
  return (
    <Field label={label} htmlFor={id}>
      <select id={id} className="field" value={value} onChange={event => onChange(event.target.value as T)}>
        {Object.entries(choices).map(([key, text]) => <option key={key} value={key}>{String(text)}</option>)}
      </select>
    </Field>
  );
}

function Preview({ width, height, children }: { width: number; height: number; children: ReactNode }) {
  const stage = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState({ width: 0, height: 0 });
  useEffect(() => {
    if (!stage.current) return;
    const observer = new ResizeObserver(([entry]) => setSize(entry.contentRect));
    observer.observe(stage.current);
    return () => observer.disconnect();
  }, []);
  const scale = Math.min((size.width - 22) / width, (size.height - 22) / height, 1.5);
  return (
    <div className="studio-stage" ref={stage} style={{ aspectRatio: `${width} / ${height}` }}>
      {scale > 0 && <div className="studio-canvas" style={{ width, height, transform: `translate(-50%, -50%) scale(${scale})` }}>{children}</div>}
    </div>
  );
}

function connection(widget: Widget) {
  if (!widget.settings.enabled) return { text: "Aus", tone: "off" };
  const states = Object.values(widget.events);
  if (states.some(state => ["permission", "bot", "error"].includes(state))) {
    return { text: states.includes("connected") ? "Teilweise verbunden" : "Einrichtung nötig", tone: "warn" };
  }
  if (states.length && states.every(state => state === "connected")) return { text: "Verbunden", tone: "ready" };
  return { text: "Verbindet", tone: "pending" };
}

export default function TwitchOverlays() {
  const [params] = useSearchParams();
  const [dashboard, setDashboard] = useState<Dashboard | null>(null);
  const [loading, setLoading] = useState(true);
  const [source, setSource] = useState<Source>("alerts");
  const [kind, setKind] = useState<Kind>("follow");
  const [chosenReward, setRewardId] = useState("");
  const [rewards, setRewards] = useState<Reward[] | null>(null);
  const [rewardError, setRewardError] = useState("");
  const [rewardAttempt, setRewardAttempt] = useState(0);
  const [drafts, setDrafts] = useState<Partial<Record<Source, Draft>>>({});
  // Zählt hoch, wenn der aktuelle Stand geladen wird, damit auch halb getippte Maße verschwinden.
  const [formKey, setFormKey] = useState(0);
  // Hochgeladene, noch nicht gespeicherte Sounds. Der Server darf sie jederzeit für andere Uploads löschen.
  const uploads = useRef<Record<string, File>>({});
  const [notice, setNotice] = useState<Feedback | null>(() => {
    const error = params.get("error");
    return error ? { message: errors[error] ?? "Die Twitch-Anmeldung ist fehlgeschlagen. Versuche es erneut.", error: true } : null;
  });
  const [busy, setBusy] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [previewId, setPreviewId] = useState(1);
  const [previewPlaying, setPreviewPlaying] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [previewError, setPreviewError] = useState("");
  const previewDialog = useRef<HTMLDialogElement>(null);
  const previewControl = useRef<AbortController>();
  const [showUrl, setShowUrl] = useState(false);
  const [rotateConfirm, setRotateConfirm] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const response = await fetch("/api/twitch/overlays", { signal: controller.signal, cache: "no-store" });
        if (response.status === 401) return;
        if (!response.ok) throw new Error();
        setDashboard(await response.json());
      } catch {
        if (!controller.signal.aborted) setNotice({ message: "Die Overlay-Einstellungen konnten nicht geladen werden.", error: true });
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }
    void load();
    return () => controller.abort();
  }, [loadAttempt]);

  const loggedIn = dashboard !== null;
  useEffect(() => {
    // Während einer Aktion nicht laden: Die Antwort darauf ist neuer als eine Abfrage von davor.
    if (!loggedIn || busy) return;
    const controller = new AbortController();
    async function refresh() {
      try {
        const next = await api<Dashboard>("", { signal: controller.signal });
        if (controller.signal.aborted) return;
        setDashboard(current => current && current.login === next.login ? next : current);
      } catch {
        // Explicit mutations report expired sessions if the login changes.
      }
    }
    const visible = () => { if (!document.hidden) void refresh(); };
    const timer = window.setInterval(visible, 6000);
    // Beim Zurückkommen sofort laden, sonst beginnt die nächste Änderung auf einem alten Stand.
    document.addEventListener("visibilitychange", visible);
    return () => { controller.abort(); window.clearInterval(timer); document.removeEventListener("visibilitychange", visible); };
  }, [loggedIn, busy]);

  const loadRewards = source === "alerts" && kind === "reward" && dashboard?.reward_permission === true;
  useEffect(() => {
    if (!loadRewards) return;
    const controller = new AbortController();
    setRewardError("");
    void api<{ rewards: Reward[] }>("/rewards", { signal: controller.signal }).then(
      data => setRewards(data.rewards),
      error => { if (!controller.signal.aborted) setRewardError(error.message); },
    );
    return () => controller.abort();
  }, [loadRewards, rewardAttempt]);
  useEffect(() => () => previewControl.current?.abort(), []);
  useEffect(() => {
    if (!previewPlaying) return;
    const timer = window.setTimeout(() => setPreviewPlaying(false), 350);
    return () => window.clearTimeout(timer);
  }, [previewId, previewPlaying]);

  const current = dashboard?.widgets[source];
  // Nur echte Änderungen zählen. Ohne sie gilt immer der gespeicherte Stand, auch wenn ihn ein anderer Tab geändert hat.
  const changes = (item: Source) => {
    const draft = drafts[item];
    return draft && !same(draft.settings, draft.base) ? draft : undefined;
  };
  // Genau diese Eingaben sind schon gespeichert, zum Beispiel weil beim Speichern nur die Antwort verloren ging.
  const stored = busy || !dashboard ? [] : sources.filter(item => {
    const { settings, version } = dashboard.widgets[item], draft = changes(item);
    return draft && draft.version !== version && same(draft.settings, settings);
  });
  if (stored.length) {
    setDrafts(previous => ({ ...previous, ...Object.fromEntries(stored.map(item => [item, undefined])) }));
    setNotice({ message: savedMessage });
  }
  const draft = changes(source);
  const settings = draft?.settings ?? current?.settings;
  const alertSettings = settings && "events" in settings ? settings : null;
  const rewardId = alertSettings?.rewards[chosenReward] ? chosenReward : "";
  const rewardSettings = alertSettings?.rewards[rewardId];
  const design = kind === "reward" ? rewardSettings : alertSettings?.events[kind];
  const activeSound = alertSettings && design ? selectedSound(alertSettings, design) : "off";
  const selectedReward = rewards?.find(reward => reward.id === rewardId) ?? rewardSettings;
  const previewAlert = example(kind, previewId, rewardId, selectedReward);
  const currentAlert = current && "events" in current.settings ? current.settings : null;
  const dirty = Boolean(draft);
  const outdated = !busy && draft !== undefined && draft.version !== current?.version;
  const status = current && connection(current);
  useUnsavedWarning(sources.some(changes));

  function update(patch: Partial<Settings>) {
    if (!settings || !current) return;
    const { base, version } = draft ?? { base: current.settings, version: current.version };
    setDrafts(previous => ({ ...previous, [source]: { settings: { ...settings, ...patch } as Settings, base, version } }));
  }

  function loadCurrent() {
    previewControl.current?.abort();
    setDrafts(previous => ({ ...previous, [source]: undefined }));
    setFormKey(key => key + 1);
    setNotice(null);
  }

  function switchSource(next: Source) {
    previewControl.current?.abort();
    setPreviewError("");
    setSource(next);
    setShowUrl(false);
    setRotateConfirm(false);
    setNotice(null);
  }

  function chooseReward(id: string) {
    previewControl.current?.abort();
    setPreviewError("");
    setRewardId(id);
    if (!alertSettings || !id || alertSettings.rewards[id]) return;
    const reward = rewards?.find(item => item.id === id);
    if (!reward) return;
    update({ rewards: {
      ...alertSettings.rewards,
      [id]: { ...sampleReward, label: reward.label, cost: reward.cost },
    } });
  }

  function updateDesign(patch: Partial<AlertDesign>) {
    if (!alertSettings || !design) return;
    if (kind === "reward" && rewardSettings) {
      update({ rewards: { ...alertSettings.rewards, [rewardId]: { ...rewardSettings, ...patch } } });
    } else if (kind !== "reward") {
      update({ events: { ...alertSettings.events, [kind]: { ...design, ...patch } } });
    }
  }

  // `keep` sind die Sounds, die dieser Entwurf noch braucht. Ungenutzte löscht der Server, wenn der Platz fehlt.
  async function sendSound(file: File, keep: string[]) {
    const { id, name } = await api<{ id: string; name: string }>("/alerts/sounds", {
      method: "POST",
      headers: { "X-CSRF-Token": dashboard?.csrf ?? "", "X-Sound-Name": encodeURIComponent(file.name), "X-Sound-Keep": keep.join(",") },
      body: file,
    });
    uploads.current = { ...Object.fromEntries(Object.entries(uploads.current).filter(([clip]) => keep.includes(clip))), [id]: file };
    setDashboard(current => current && { ...current, sounds: { ...current.sounds, [id]: name } });
    return id;
  }

  async function uploadSound(selected: File) {
    if (!alertSettings || busy) return;
    if (selected.size > 2 * 1024 * 1024) {
      setNotice({ message: errors.sound_size, error: true });
      return;
    }
    setBusy(true);
    setNotice(null);
    try {
      // Als Kopie, damit der Entwurf auch noch funktioniert, wenn die Datei verschoben wird.
      const content = await selected.arrayBuffer().catch(() => { throw new RequestError("sound_format"); });
      const others = [...Object.values(alertSettings.events), ...Object.values(alertSettings.rewards)].filter(item => item !== design);
      const id = await sendSound(new File([content], selected.name), clipIds(others));
      updateDesign({ clip: id, sound_mode: "clip" });
      setNotice({ message: "Sound hochgeladen. Spiele die Vorschau ab oder speichere den Alert für OBS." });
    } catch (error) {
      setNotice({ message: (error as Error).message, error: true });
    } finally {
      setBusy(false);
    }
  }

  // Ein anderer Tab kann ungespeicherte Sounds verdrängt haben. Dann lädt sie der Entwurf mit neuer ID wieder hoch.
  async function restoreSounds(body: string) {
    if (!alertSettings || !draft) return body;
    const { sounds } = await api<Dashboard>();
    let keep = clipIds([...Object.values(alertSettings.events), ...Object.values(alertSettings.rewards)]);
    let restored = JSON.stringify(draft.settings);
    for (const clip of keep.filter(id => !(id in sounds) && uploads.current[id])) {
      const id = await sendSound(uploads.current[clip], keep);
      keep = keep.map(item => item === clip ? id : item);
      restored = restored.split(clip).join(id);
      body = body.split(clip).join(id);
      setDrafts(previous => ({ ...previous, alerts: { ...draft, settings: JSON.parse(restored) } }));
    }
    return body;
  }

  function replay() {
    if (!alertSettings) return;
    setPreviewId(id => id + 1);
    setPreviewPlaying(true);
    setPreviewError("");
    previewControl.current?.abort();
    const controller = new AbortController();
    previewControl.current = controller;
    const audio = alertAudio(alertSettings, design ?? sampleReward);
    void playAlertSound(audio, alertSettings.duration, controller.signal, undefined, uploads.current[audio.clip]).catch(() => {
      if (!controller.signal.aborted) setPreviewError("Der Sound konnte im Browser nicht abgespielt werden.");
    });
  }

  function openPreview() {
    setPreviewPlaying(false);
    previewDialog.current?.showModal();
    setExpanded(true);
  }

  async function mutate<T>(path: string, value: unknown, apply: (data: T) => void, message: string, version?: string) {
    if (!dashboard || busy) return;
    setBusy(true);
    setNotice(null);
    const send = (body: string) => api<T>(path, {
      method: "POST",
      headers: {
        "Content-Type": "application/json", "X-CSRF-Token": dashboard.csrf,
        ...(version === undefined ? {} : { "X-Settings-Version": version }),
      },
      body,
    });
    try {
      const body = JSON.stringify(value);
      const result = await send(body).catch(async error => {
        const restored = error instanceof RequestError && error.code === "sound_missing" ? await restoreSounds(body) : body;
        if (restored === body) throw error;
        return send(restored);
      });
      apply(result);
      setNotice({ message });
    } catch (error) {
      // Vielleicht hat ein anderer Tab gespeichert, oder nur die Antwort ging verloren.
      if (version !== undefined) await api<Dashboard>().then(setDashboard, () => undefined);
      setNotice({ message: error instanceof Error ? error.message : "Die Änderung konnte nicht gespeichert werden.", error: true });
    } finally {
      setBusy(false);
    }
  }

  function save(form: FormEvent) {
    form.preventDefault();
    void mutate<Dashboard>(`/${source}`, settings, result => {
      setDashboard(result);
      setDrafts(previous => ({ ...previous, [source]: undefined }));
    }, savedMessage, (draft ?? current)?.version);
  }

  async function copyUrl() {
    if (!current?.url) return;
    try {
      await navigator.clipboard.writeText(current.url);
      setNotice({ message: "OBS-URL kopiert." });
    } catch {
      setShowUrl(true);
      setNotice({ message: "Wähle die Browser-URL aus und kopiere sie." });
    }
  }

  const soundName = (clip: string) => dashboard?.sounds[clip] ?? uploads.current[clip]?.name ?? "Eigener Sound";

  function testInObs() {
    if (!alertSettings || !design) return;
    const audio = alertAudio(alertSettings, design);
    const label = audio.mode === "clip" ? soundName(audio.clip) : soundModes[audio.mode];
    void mutate("/alerts/test", { kind, reward_id: rewardId, audio }, () => {}, `Test-Alert mit „${label}“ an OBS gesendet.`);
  }

  const preview = settings && (
    <Preview width={settings.width} height={settings.height}>
      {"events" in settings && <AlertOverlay settings={settings} value={previewAlert} previewDesign={design ?? sampleReward} animate={previewPlaying} />}
      {"hide_bots" in settings && <ChatOverlay settings={settings} messages={sampleChat} />}
      {"types" in settings && <ActivityOverlay settings={settings} items={settings.types.map((item, index) => example(item, index + 1))} />}
    </Preview>
  );
  const canTest = currentAlert?.enabled === true && (kind !== "reward" || !!currentAlert.rewards[rewardId]);

  return (
    <div className="twitch-page studio-page">
      <div className="studio-shell">
        <header className="studio-header">
          <Link to="/" className="studio-brand"><img src="/assets/YamiKun.webp" alt="" />Yamikun</Link>
          <nav aria-label="Twitch-Navigation">
            <Link to="/twitch" className="btn btn-ghost"><Icon name="twitch" size={17} /> Twitch-Dashboard</Link>
            <ThemeToggle />
          </nav>
        </header>
        <main>
          <div className="studio-intro">
            <div><h1>OBS-Overlays</h1><p>Gestalte deine Alerts, die Twitch-Chatbox und deine letzten Stream-Aktivitäten.</p></div>
            {dashboard && <a className="studio-channel" href={`https://www.twitch.tv/${dashboard.login}`} target="_blank" rel="noreferrer"><Icon name="twitch" />{dashboard.login}</a>}
          </div>
          {notice && <div className={`twitch-feedback studio-notice${notice.error ? " twitch-feedback-error" : ""}`} role={notice.error ? "alert" : "status"}>{notice.message}</div>}
          {loading && <p className="studio-login" role="status">Overlays werden geladen…</p>}
          {!loading && !dashboard && (
            <section className="studio-login">
              <h2>Deinen Twitch-Kanal verbinden</h2>
              <p>Melde dich mit dem Konto an, für dessen Stream du Overlays einrichten möchtest.</p>
              <a href="/twitch/login?overlays=1" className="btn-primary"><Icon name="twitch" /> Mit Twitch anmelden</a>
              {notice?.error && <button className="btn btn-ghost" onClick={() => { setNotice(null); setLoading(true); setLoadAttempt(value => value + 1); }}>Erneut laden</button>}
            </section>
          )}
          {dashboard && current && settings && status && (
            <>
              <nav className="studio-sources" aria-label="Overlay-Quellen">
                {sources.map(item => {
                  const state = connection(dashboard.widgets[item]);
                  return <button key={item} type="button" disabled={busy} aria-pressed={source === item} onClick={() => switchSource(item)}>
                    <Icon name={sourceIcons[item]} size={20} /><span>{sourceNames[item]}</span><small data-tone={state.tone}>{state.text}</small>
                  </button>;
                })}
              </nav>
              <div className="studio-grid">
                <section className="studio-panel studio-preview" aria-label={`Vorschau für ${sourceNames[source]}`}>
                  <div className="studio-preview-bar">
                    <div><h2>Live-Vorschau</h2><p>{alertSettings ? events[kind].label : sourceNames[source]} <span aria-hidden="true">·</span> {settings.width} × {settings.height} px</p></div>
                    <button className="btn btn-ghost" type="button" onClick={openPreview}>Vergrößern</button>
                  </div>
                  {preview}
                  <div className="studio-preview-actions">
                    {alertSettings ? <>
                      <button className="btn-primary" type="button" onClick={replay}>Vorschau abspielen</button>
                      <button className="btn btn-ghost" type="button" disabled={busy || !canTest} title="Verwendet den aktuell ausgewählten Ton"
                        onClick={testInObs}>Test an OBS senden</button>
                    </> : <span className="text-sm text-muted">Vorschau mit Beispieldaten</span>}
                    {!expanded && previewError && <p className="studio-preview-error" role="alert">{previewError}</p>}
                  </div>
                </section>

                <form className="studio-panel studio-editor" onSubmit={save} key={`${source}-${formKey}`}>
                  <fieldset disabled={busy || !dashboard.configured}>
                    <div className="studio-editor-head">
                      <div><h2>{sourceNames[source]}</h2><Toggle label="Quelle aktivieren" checked={settings.enabled} onChange={enabled => update({ enabled })} /></div>
                      <div className="studio-editor-actions">
                        <button className="btn btn-ghost" type="button" onClick={openPreview}>Vorschau öffnen</button>
                        <button className="btn-primary" type="submit" disabled={!dirty && current.issued}>Speichern</button>
                      </div>
                      {outdated && <div className="studio-outdated" role="alert">
                        <p>Diese Quelle wurde inzwischen an anderer Stelle geändert, deine Eingaben lassen sich so nicht speichern. Merke dir, was du behalten möchtest, und lade dann den aktuellen Stand.</p>
                        <button className="btn btn-ghost" type="button" onClick={loadCurrent}>Meine Eingaben verwerfen und aktuellen Stand laden</button>
                      </div>}
                    </div>
                    {!dashboard.configured && <p className="studio-hint">{errors.not_configured}</p>}
                    {source !== "chat" && dashboard.needs_permission && <p className="studio-permission">Für Follows, Abos und Bits <a href="/twitch/login?overlays=1">Twitch-Freigabe erneuern</a>.</p>}
                    {source === "chat" && !dashboard.bot_ready && <p className="studio-permission">Für Live-Chat muss <Link to="/twitch?setup=bot">Yamis Botkonto verbunden</Link> sein.</p>}

                    {alertSettings && <section className="studio-controls">
                      <h3>Ereignis bearbeiten</h3>
                      <div className="studio-event-picker" aria-label="Ereignis für Vorschau und Einstellungen">
                        {kinds.map(item => <button key={item} type="button" className="studio-choice" aria-pressed={kind === item}
                          onClick={() => { previewControl.current?.abort(); setPreviewError(""); setKind(item); }}>{events[item].label}</button>)}
                      </div>
                      {kind === "reward" && (
                        <div className="studio-rewards">
                          {!dashboard.reward_permission ? <p className="studio-hint"><a href="/twitch/login?overlays=1">Twitch-Freigabe für Kanalpunkte erneuern</a>.</p> :
                            rewardError ? <p className="studio-hint" role="status">{rewardError} <button type="button" className="btn btn-ghost" onClick={() => setRewardAttempt(value => value + 1)}>Neu laden</button></p> :
                            rewards === null ? <p className="studio-hint" role="status">Belohnungen werden geladen…</p> :
                            !rewards.length ? <p className="studio-hint">Erstelle im Twitch-Creator-Dashboard eine eigene Kanalpunkte-Belohnung und lade die Liste neu.</p> : null}
                          {((rewards?.length ?? 0) > 0 || Object.keys(alertSettings.rewards).length > 0) && (
                            <Field label="Twitch-Belohnung" htmlFor="ov-reward">
                              <select id="ov-reward" className="field" value={rewardId} onChange={e => chooseReward(e.target.value)}>
                                <option value="">Belohnung wählen</option>
                                {rewards?.map(reward => <option key={reward.id} value={reward.id}>{reward.label} · {reward.cost} Punkte{reward.enabled ? "" : " (pausiert)"}</option>)}
                                {Object.entries(alertSettings.rewards).filter(([id]) => !rewards?.some(reward => reward.id === id)).map(([id, reward]) =>
                                  <option key={id} value={id}>{reward.label}{rewards ? " (nicht verfügbar)" : ""}</option>)}
                              </select>
                            </Field>
                          )}
                          {dashboard.reward_permission && rewards && !rewardError && <button className="btn btn-ghost" type="button" onClick={() => setRewardAttempt(value => value + 1)}>Twitch-Liste aktualisieren</button>}
                        </div>
                      )}
                      {design && <>
                        <Toggle label={`${events[kind].label}-Alert anzeigen`} checked={design.enabled} onChange={enabled => updateDesign({ enabled })} />
                        <Field label="Alert-Text" htmlFor="ov-title" hint={kind === "reward" ? "Platzhalter {name}, {reward} und {amount}" : "Verfügbare Platzhalter {name} und {amount}"}>
                          <input id="ov-title" className="field" value={design.title} maxLength={140} required onChange={e => updateDesign({ title: e.target.value })} />
                        </Field>
                        <Field label="Bild oder GIF (optional)" htmlFor="ov-image">
                          <input id="ov-image" className="field" type="url" pattern="https://.+" placeholder="https://…" value={design.image} maxLength={1024}
                            onChange={e => updateDesign({ image: e.target.value })} />
                        </Field>
                        <Field label="Ton für diesen Alert" htmlFor="ov-event-sound">
                          <select id="ov-event-sound" className="field" value={design.sound_mode}
                            onChange={e => updateDesign({ sound_mode: e.target.value as SoundMode })}>
                            {Object.entries(soundModes).map(([mode, label]) => (
                              <option key={mode} value={mode} disabled={mode === "clip" && !design.clip}>{label}</option>
                            ))}
                          </select>
                        </Field>
                        <Field label="Eigener Sound" htmlFor="ov-clip" hint="MP3, WAV oder OGG bis 2 MB. Beim Hochladen wird die Datei als Ton ausgewählt.">
                          <input id="ov-clip" className="field studio-file" type="file" accept=".mp3,.wav,.ogg,audio/mpeg,audio/wav,audio/ogg"
                            onChange={e => { const file = e.target.files?.[0]; e.target.value = ""; if (file) void uploadSound(file); }} />
                          {design.clip && <div className="studio-clip">
                            <span>{soundName(design.clip)}</span>
                            <button type="button" className="btn btn-ghost" onClick={() => updateDesign({
                              clip: "", sound_mode: design.sound_mode === "clip" ? "inherit" : design.sound_mode,
                            })}>Sound entfernen</button>
                          </div>}
                        </Field>
                        <div className="studio-clip">
                          <button type="button" className="btn btn-ghost" disabled={activeSound === "off" || alertSettings.volume === 0} onClick={replay}>Ton testen</button>
                          {dirty && <p className="studio-hint">Speichere den Ton für echte Twitch-Ereignisse.</p>}
                        </div>
                        {kind === "reward" && rewardSettings && (
                          <button type="button" className="btn btn-ghost studio-remove-reward" onClick={() => {
                            const next = { ...alertSettings.rewards };
                            delete next[rewardId];
                            update({ rewards: next });
                            setRewardId("");
                          }}>Verknüpfung entfernen</button>
                        )}
                      </>}
                      <div className="studio-fields">
                        <Range id="ov-alert-duration" label="Anzeigedauer" value={alertSettings.duration} min={2} max={15} unit=" s" onChange={duration => update({ duration })} />
                        <Select id="ov-sound" label="Standardton für Alerts" value={alertSettings.sound} choices={{ off: "Aus", chime: "Glocke", sparkle: "Funkeln" }} onChange={sound => update({ sound })} />
                      </div>
                      {(alertSettings.sound !== "off" || activeSound !== "off") && <Range id="ov-volume" label="Lautstärke" value={alertSettings.volume} min={0} max={100} unit=" %" onChange={volume => update({ volume })} />}
                    </section>}

                    {"hide_bots" in settings && <section className="studio-controls">
                      <h3>Chat-Anzeige</h3>
                      <Select id="ov-chat-layout" label="Nachrichtenlayout" value={settings.message_layout}
                        choices={{ compact: "Kompakt", block: "Blöcke · Name über Nachricht" }}
                        onChange={message_layout => update({ message_layout })} />
                      <div className="studio-fields">
                        <Range id="ov-chat-duration" label="Nachrichten ausblenden nach" value={settings.duration} min={5} max={180} unit=" s" onChange={duration => update({ duration })} />
                        <Range id="ov-chat-limit" label="Max. Nachrichten" value={settings.limit} min={1} max={15} unit="" onChange={limit => update({ limit })} />
                      </div>
                      <div className="studio-toggles">
                        <Toggle label="Yamis Nachrichten ausblenden" checked={settings.hide_bots} onChange={hide_bots => update({ hide_bots })} />
                        <Toggle label="Commands ausblenden" checked={settings.hide_commands} onChange={hide_commands => update({ hide_commands })} />
                        <Toggle label="Twitch-Namensfarben verwenden" checked={settings.name_colors} onChange={name_colors => update({ name_colors })} />
                        <Toggle label="Twitch-Abzeichen anzeigen" checked={settings.show_badges} onChange={show_badges => update({ show_badges })} />
                      </div>
                    </section>}

                    {"types" in settings && <section className="studio-controls">
                      <h3>Aktivitäten anzeigen</h3>
                      <div className="studio-toggles">
                        {standardKinds.map(item => <Toggle key={item} label={events[item].label} checked={settings.types.includes(item)}
                          disabled={settings.types.length === 1 && settings.types[0] === item}
                          onChange={enabled => update({ types: enabled ? [...settings.types, item] : settings.types.filter(type => type !== item) })} />)}
                      </div>
                      <Range id="ov-activity-limit" label="Max. Einträge" value={settings.limit} min={1} max={6} unit=""
                        hint="Einträge, die nicht mehr ganz in die Quelle passen, werden ausgeblendet. Mach die Quelle höher, um mehr zu sehen." onChange={limit => update({ limit })} />
                    </section>}

                    <section className="studio-controls">
                      <h3>Darstellung</h3>
                      <div className="studio-event-picker" aria-label="Designvorlagen">
                        {presets.map(preset => <button key={preset.title} className="studio-choice" type="button" onClick={() => update(preset.colors)}
                          aria-pressed={Object.entries(preset.colors).every(([key, value]) => settings[key as keyof Appearance] === value)}>
                          <span style={{ backgroundColor: preset.colors.accent }} aria-hidden="true" />{preset.title}
                        </button>)}
                      </div>
                      <div className="studio-colors">
                        {([["accent", "Akzent"], ["text_color", "Text"], ["background", "Hintergrund"]] as const).map(([key, label]) => (
                          <label key={key}><input type="color" value={settings[key]} onChange={e => update({ [key]: e.target.value })} />{label}</label>
                        ))}
                      </div>
                      <div className="studio-fields">
                        <Range id="ov-opacity" label="Hintergrund-Deckkraft" value={settings.opacity} min={0} max={100} unit=" %" onChange={opacity => update({ opacity })} />
                        <Range id="ov-radius" label="Eckenradius" value={settings.radius} min={0} max={40} unit=" px" onChange={radius => update({ radius })} />
                        <Select id="ov-font" label="Schrift" value={settings.font} choices={{ sans: "Sans", serif: "Serif", mono: "Mono", rounded: "Rund" }} onChange={font => update({ font })} />
                        <Range id="ov-font-size" label="Schriftgröße" value={settings.font_size} min={12} max={72} unit=" px" onChange={font_size => update({ font_size })} />
                        <Select id="ov-animation" label="Einblenden" value={settings.animation} choices={{ none: "Ohne Animation", fade: "Verblassen", slide: "Hereingleiten", pop: "Aufpoppen" }} onChange={animation => update({ animation })} />
                        <Select id="ov-position" label="Position in der Quelle" value={settings.position} choices={positions} onChange={position => update({ position })} />
                      </div>
                    </section>
                    <section className="studio-controls">
                      <h3>Quellgröße in OBS</h3>
                      <div className="studio-fields">
                        <Dimension id="ov-width" label="Breite (px)" min={240} max={1920} value={settings.width} onChange={width => update({ width })} />
                        <Dimension id="ov-height" label="Höhe (px)" min={100} max={1080} value={settings.height} onChange={height => update({ height })} />
                      </div>
                    </section>
                  </fieldset>
                </form>
                <div className="studio-obs-slot">
                  <section className="studio-panel studio-obs">
                    <div className="studio-section-title"><h2>In OBS einbinden</h2><span className="studio-state" data-tone={status.tone}>{status.text}</span></div>
                    <p>Füge in OBS eine <strong>Browser</strong>-Quelle hinzu. Übernimm URL, Breite und Höhe.</p>
                    <div className="studio-dimensions"><span>Breite <strong>{current.settings.width} px</strong></span><span>Höhe <strong>{current.settings.height} px</strong></span></div>
                    <div className="studio-obs-actions">
                      <button className="btn-primary" type="button" disabled={!current.url} onClick={() => void copyUrl()}>OBS-URL kopieren</button>
                      {current.url && <button className="btn btn-ghost" type="button" aria-expanded={showUrl} onClick={() => setShowUrl(value => !value)}>{showUrl ? "URL ausblenden" : "URL anzeigen"}</button>}
                      {current.issued && <button className="btn btn-ghost" type="button" aria-expanded={rotateConfirm} onClick={() => setRotateConfirm(value => !value)}>URL erneuern</button>}
                    </div>
                    {!current.issued && <p className="studio-hint">Speichere die Quelle, um ihre Browser-URL zu erstellen.</p>}
                    {showUrl && current.url && <input className="field studio-url" aria-label="Private OBS-URL" value={current.url} onFocus={event => event.currentTarget.select()} readOnly spellCheck={false} />}
                    {rotateConfirm && <div className="studio-rotate">
                      <p>Die alte URL wird ungültig. Ersetze sie anschließend in deinen OBS-Szenen.</p>
                      <button className="btn btn-ghost" type="button" disabled={busy} onClick={() => void mutate<Dashboard>(`/${source}/rotate`, {}, result => { setDashboard(result); setRotateConfirm(false); setShowUrl(false); }, "Neue OBS-URL erstellt.")}>Neue URL erstellen</button>
                    </div>}
                    {current.settings.enabled && <details className="studio-connection" open={status.tone === "warn" ? true : undefined}>
                      <summary>Twitch-Verbindung im Detail</summary>
                      <ul>{Object.entries(current.events).map(([type, state]) => <li key={type}><span>{eventLabels[type] ?? type}</span><span>{connectionLabels[state]}</span></li>)}</ul>
                    </details>}
                  </section>
                </div>
              </div>
              <dialog className="studio-preview-dialog" ref={previewDialog} aria-labelledby="studio-preview-title" onClose={() => {
                previewControl.current?.abort();
                setExpanded(false);
              }}>
                {expanded && <>
                  <div className="studio-preview-bar">
                    <div><h2 id="studio-preview-title">Live-Vorschau</h2><p>{sourceNames[source]} · {settings.width} × {settings.height} px</p></div>
                    <button className="btn btn-ghost" type="button" autoFocus onClick={() => previewDialog.current?.close()}>Schließen</button>
                  </div>
                  {preview}
                  {alertSettings && <div className="studio-preview-actions">
                    <button className="btn-primary" type="button" onClick={replay}>Vorschau abspielen</button>
                    {previewError && <p className="studio-preview-error" role="alert">{previewError}</p>}
                  </div>}
                </>}
              </dialog>
            </>
          )}
        </main>
      </div>
    </div>
  );
}

function Dimension({ id, label, min, max, value, onChange }: {
  id: string; label: string; min: number; max: number; value: number; onChange: (value: number) => void;
}) {
  const [draft, setDraft] = useState(String(value));
  useEffect(() => { setDraft(String(value)); }, [value]);
  return <Field label={label} htmlFor={id}>
    <input id={id} className="field" type="number" min={min} max={max} required value={draft} onChange={event => {
      setDraft(event.target.value);
      const next = event.target.valueAsNumber;
      if (Number.isInteger(next) && next >= min && next <= max) onChange(next);
    }} />
  </Field>;
}
