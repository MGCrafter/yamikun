import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Icon } from "../components/Icon";
import { Field } from "../components/ui/Field";
import { ThemeToggle } from "../components/ui/ThemeToggle";
import { ActivityOverlay, AlertOverlay, ChatOverlay } from "../components/TwitchOverlay";
import {
  alertSound, events, example, kinds, positions, sourceNames, sources,
  type Appearance, type Chat, type Kind, type Settings, type Source,
} from "../lib/overlays";
import "./twitch-overlays.css";

type Connection = "connected" | "connecting" | "permission" | "bot" | "error";
type Widget = { settings: Settings; url: string | null; issued: boolean; events: Record<string, Connection> };
type Dashboard = {
  csrf: string; login: string; configured: boolean; needs_permission: boolean;
  bot_ready: boolean; widgets: Record<Source, Widget>;
};
type Feedback = { message: string; error?: boolean };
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
  { id: 2, created: 0, color: "#9cebc9", name: "Nachtpixel", parts: [{ text: "Die Musik ist perfekt für heute." }] },
  { id: 3, created: 0, color: "#fce29b", name: "MochiMaus", parts: [{ text: "Bin dabei! " }, { text: "Kappa", emote: "25" }] },
];

const errors: Record<string, string> = {
  unauthorized: "Deine Twitch-Sitzung ist abgelaufen. Melde dich erneut an.",
  bad_csrf: "Deine Twitch-Sitzung hat sich geändert. Lade die Seite neu.",
  invalid_overlay: "Prüfe die Eingaben. Aktive Alerts brauchen mindestens ein Ereignis. Bild-URLs müssen HTTPS verwenden.",
  not_configured: "Die Twitch-Anbindung wird noch eingerichtet.",
  source_disabled: "Aktiviere und speichere zuerst die Alerts-Quelle.",
  test_cooldown: "Warte einen Moment, bevor du den nächsten Test sendest.",
  denied: "Die Twitch-Anmeldung wurde abgebrochen.",
  missing_scopes: "Twitch hat die benötigten Freigaben nicht bestätigt. Versuche es erneut.",
  twitch_unavailable: "Twitch ist gerade nicht erreichbar. Versuche es erneut.",
};

async function api<T>(path = "", options: RequestInit = {}): Promise<T> {
  const response = await fetch(`/api/twitch/overlays${path}`, { ...options, cache: "no-store" });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(errors[body.error] ?? "Die Overlay-Einstellungen konnten nicht geladen oder gespeichert werden.");
  }
  return response.json();
}

function Toggle({ label, checked, onChange, disabled = false }: {
  label: string; checked: boolean; onChange: (value: boolean) => void; disabled?: boolean;
}) {
  return <label className="studio-toggle"><input type="checkbox" checked={checked} disabled={disabled} onChange={event => onChange(event.target.checked)} />{label}</label>;
}

function Range({ id, label, value, min, max, unit, onChange }: {
  id: string; label: string; value: number; min: number; max: number; unit: string; onChange: (value: number) => void;
}) {
  return (
    <Field label={label} htmlFor={id}>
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
    <div className="studio-stage" ref={stage}>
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
  const [drafts, setDrafts] = useState<Partial<Record<Source, Settings>>>({});
  const [notice, setNotice] = useState<Feedback | null>(() => {
    const error = params.get("error");
    return error ? { message: errors[error] ?? "Die Twitch-Anmeldung ist fehlgeschlagen. Versuche es erneut.", error: true } : null;
  });
  const [busy, setBusy] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [previewId, setPreviewId] = useState(1);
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
    if (!loggedIn) return;
    const controller = new AbortController();
    async function refresh() {
      try {
        const next = await api<Dashboard>("", { signal: controller.signal });
        if (controller.signal.aborted) return;
        setDashboard(current => current && current.login === next.login ? {
          ...current, bot_ready: next.bot_ready, needs_permission: next.needs_permission,
          widgets: {
            alerts: { ...current.widgets.alerts, events: next.widgets.alerts.events },
            chat: { ...current.widgets.chat, events: next.widgets.chat.events },
            activity: { ...current.widgets.activity, events: next.widgets.activity.events },
          },
        } : current);
      } catch {
        // Explicit mutations report expired sessions if the login changes.
      }
    }
    const timer = window.setInterval(() => { if (!document.hidden) void refresh(); }, 6000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [loggedIn]);

  const current = dashboard?.widgets[source];
  const settings = drafts[source] ?? current?.settings;
  const dirty = Boolean(drafts[source]) && JSON.stringify(settings) !== JSON.stringify(current?.settings);
  const anyDirty = sources.some(item => drafts[item] && JSON.stringify(drafts[item]) !== JSON.stringify(dashboard?.widgets[item].settings));
  const status = current && connection(current);
  useEffect(() => {
    if (!anyDirty) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ""; };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [anyDirty]);

  function update(patch: Partial<Settings>) {
    if (settings) setDrafts(previous => ({ ...previous, [source]: { ...settings, ...patch } }));
  }

  function switchSource(next: Source) {
    setSource(next);
    setShowUrl(false);
    setRotateConfirm(false);
    setNotice(null);
  }

  async function mutate<T>(path: string, value: unknown, apply: (data: T) => void, message: string) {
    if (!dashboard || busy) return;
    setBusy(true);
    setNotice(null);
    try {
      const result = await api<T>(path, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": dashboard.csrf },
        body: JSON.stringify(value),
      });
      apply(result);
      setNotice({ message });
    } catch (error) {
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
    }, "Gespeichert. Geöffnete OBS-Quellen übernehmen deine Änderungen automatisch.");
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
                <div className="studio-monitor">
                  <section className="studio-panel studio-preview" aria-label={`Vorschau für ${sourceNames[source]}`}>
                    <div className="studio-preview-bar"><h2>Vorschau</h2><span>{settings.width} × {settings.height} px</span></div>
                    <Preview width={settings.width} height={settings.height}>
                      {"events" in settings && <AlertOverlay settings={settings} value={example(kind, previewId)} />}
                      {"hide_bots" in settings && <ChatOverlay settings={settings} messages={sampleChat} />}
                      {"types" in settings && <ActivityOverlay settings={settings} items={settings.types.map((item, index) => example(item, index + 1))} />}
                    </Preview>
                    <div className="studio-preview-actions">
                      {"events" in settings ? <>
                        <button className="btn btn-ghost" type="button" onClick={() => { setPreviewId(id => id + 1); alertSound(settings.sound, settings.volume); }}>Vorschau abspielen</button>
                        <button className="btn btn-ghost" type="button" disabled={busy || !current.settings.enabled} title="Verwendet das gespeicherte Design" onClick={() => void mutate("/alerts/test", { kind }, () => {}, "Test-Alert an geöffnete OBS-Quellen gesendet.")}>Test an OBS senden</button>
                      </> : <span className="text-sm text-muted">Vorschau mit Beispieldaten</span>}
                    </div>
                  </section>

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

                <form className="studio-panel studio-editor" onSubmit={save} key={source}>
                  <fieldset disabled={busy || !dashboard.configured}>
                    <div className="studio-editor-head">
                      <div><h2>{sourceNames[source]}</h2><Toggle label="Quelle aktivieren" checked={settings.enabled} onChange={enabled => update({ enabled })} /></div>
                      <button className="btn-primary" type="submit" disabled={!dirty && current.issued}>Speichern</button>
                    </div>
                    {!dashboard.configured && <p className="studio-hint">{errors.not_configured}</p>}
                    {source !== "chat" && dashboard.needs_permission && <p className="studio-permission">Für Follows, Abos und Bits <a href="/twitch/login?overlays=1">Twitch-Freigabe erneuern</a>.</p>}
                    {source === "chat" && !dashboard.bot_ready && <p className="studio-permission">Für Live-Chat muss <Link to="/twitch?setup=bot">Yamis Botkonto verbunden</Link> sein.</p>}

                    {"events" in settings && <section className="studio-controls">
                      <h3>Ereignis bearbeiten</h3>
                      <div className="studio-event-picker" aria-label="Ereignis für Vorschau und Einstellungen">
                        {kinds.map(item => <button key={item} type="button" className="studio-choice" aria-pressed={kind === item} onClick={() => setKind(item)}>{events[item].label}</button>)}
                      </div>
                      <Toggle label={`${events[kind].label}-Alert anzeigen`} checked={settings.events[kind].enabled} onChange={enabled => update({ events: { ...settings.events, [kind]: { ...settings.events[kind], enabled } } })} />
                      <Field label="Alert-Text" htmlFor="ov-title" hint="Verfügbare Platzhalter {name} und {amount}">
                        <input id="ov-title" className="field" value={settings.events[kind].title} maxLength={140} required
                          onChange={e => update({ events: { ...settings.events, [kind]: { ...settings.events[kind], title: e.target.value } } })} />
                      </Field>
                      <Field label="Bild oder GIF (optional)" htmlFor="ov-image">
                        <input id="ov-image" className="field" type="url" pattern="https://.+" placeholder="https://…" value={settings.events[kind].image} maxLength={1024}
                          onChange={e => update({ events: { ...settings.events, [kind]: { ...settings.events[kind], image: e.target.value } } })} />
                      </Field>
                      <div className="studio-fields">
                        <Range id="ov-alert-duration" label="Anzeigedauer" value={settings.duration} min={2} max={15} unit=" s" onChange={duration => update({ duration })} />
                        <Select id="ov-sound" label="Ton" value={settings.sound} choices={{ off: "Aus", chime: "Glocke", sparkle: "Funkeln" }} onChange={sound => update({ sound })} />
                      </div>
                      {settings.sound !== "off" && <Range id="ov-volume" label="Lautstärke" value={settings.volume} min={0} max={100} unit=" %" onChange={volume => update({ volume })} />}
                    </section>}

                    {"hide_bots" in settings && <section className="studio-controls">
                      <h3>Chat-Anzeige</h3>
                      <div className="studio-fields">
                        <Range id="ov-chat-duration" label="Nachrichten ausblenden nach" value={settings.duration} min={5} max={180} unit=" s" onChange={duration => update({ duration })} />
                        <Range id="ov-chat-limit" label="Max. Nachrichten" value={settings.limit} min={1} max={15} unit="" onChange={limit => update({ limit })} />
                      </div>
                      <div className="studio-toggles">
                        <Toggle label="Yamis Nachrichten ausblenden" checked={settings.hide_bots} onChange={hide_bots => update({ hide_bots })} />
                        <Toggle label="Commands ausblenden" checked={settings.hide_commands} onChange={hide_commands => update({ hide_commands })} />
                        <Toggle label="Twitch-Namensfarben verwenden" checked={settings.name_colors} onChange={name_colors => update({ name_colors })} />
                      </div>
                    </section>}

                    {"types" in settings && <section className="studio-controls">
                      <h3>Aktivitäten anzeigen</h3>
                      <div className="studio-toggles">
                        {kinds.map(item => <Toggle key={item} label={events[item].label} checked={settings.types.includes(item)}
                          disabled={settings.types.length === 1 && settings.types[0] === item}
                          onChange={enabled => update({ types: enabled ? [...settings.types, item] : settings.types.filter(type => type !== item) })} />)}
                      </div>
                      <Range id="ov-activity-limit" label="Max. Einträge" value={settings.limit} min={1} max={6} unit="" onChange={limit => update({ limit })} />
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
              </div>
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
