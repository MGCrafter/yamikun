import { useRef, useState } from "react";
import { useParams } from "react-router-dom";
import { motion } from "motion/react";
import { useApiData } from "../lib/useApiData";
import { api, errText } from "../lib/api";
import { useAuth } from "../lib/auth";
import { useToast } from "../components/ui/Toast";
import { ImageDropzone } from "../components/ui/ImageDropzone";
import { Icon } from "../components/Icon";
import { PageHeader, Panel, InfoBanner } from "../components/common";
import { LoadState } from "../components/LoadState";
import { Field } from "../components/ui/Field";
import { knownId, useServerForm } from "../lib/useServerForm";
import { useUnsavedWarning } from "../lib/useUnsavedWarning";
import { useValidation } from "../lib/useValidation";
import { DiscordMarkdown } from "../components/DiscordMarkdown";
import { required, maxLen, httpUrl, isBlank, DISCORD } from "../lib/validators";

type BoostData = {
  enabled: boolean;
  channel_id: string | null;
  message: string;
  mention: boolean;
  image: string | null;
  default_message: string;
  channels: { id: string; name: string }[];
  placeholders: string[];
};

const PLACEHOLDER_HELP: Record<string, string> = {
  "{user}": "@Erwähnung",
  "{username}": "Discord-Name",
  "{displayName}": "Anzeigename",
  "{server}": "Servername",
  "{boostCount}": "Boost-Anzahl",
};

const read = (d: BoostData | null) => ({
  enabled: d?.enabled ?? false,
  mention: d?.mention ?? true,
  channelId: knownId(d?.channels, d?.channel_id),
  message: d?.message ?? "",
});

export default function Boost() {
  const { gid } = useParams();
  const { me } = useAuth();
  const { push } = useToast();
  const { data, error, reload, fresh, patch } = useApiData<BoostData>(`/api/g/${gid}/boost`);

  const form = useServerForm(data, read);
  const { enabled, mention, channelId, message } = form.values;
  const [urlInput, setUrlInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [imgBusy, setImgBusy] = useState(false);
  const taRef = useRef<HTMLTextAreaElement>(null);

  // Channel ist nur Pflicht, wenn das System aktiviert ist.
  const v = useValidation(
    { channel_id: channelId, message },
    {
      channel_id: enabled ? [required("Bitte einen Channel wählen, wenn aktiviert.")] : [],
      message: [maxLen(DISCORD.MESSAGE)],
    },
  );
  // Das Bild ist freiwillig: Ein leeres URL-Feld ist kein Fehler, nur der Knopf bleibt aus.
  const uv = useValidation({ url: urlInput }, { url: [httpUrl()] });
  useUnsavedWarning(form.dirty || !isBlank(urlInput));

  if (!data) return <LoadState error={error} onRetry={reload} />;
  const image = data.image;

  const serverName = me?.guilds?.find((g) => g.id === gid)?.name ?? "Dein Server";
  const preview = message
    .replace(/\{user\}/g, "@Booster")
    .replace(/\{username\}/g, "Booster")
    .replace(/\{displayName\}/g, "Booster")
    .replace(/\{server\}/g, serverName)
    .replace(/\{boostCount\}/g, "7");

  function insert(token: string) {
    const ta = taRef.current;
    if (!ta) {
      form.set((v) => ({ message: v.message + token }));
      return;
    }
    const start = ta.selectionStart;
    const end = ta.selectionEnd;
    form.set((v) => ({ message: v.message.slice(0, start) + token + v.message.slice(end) }));
    requestAnimationFrame(() => {
      ta.focus();
      ta.selectionStart = ta.selectionEnd = start + token.length;
    });
  }

  async function save() {
    if (!v.validateAll()) return;
    setBusy(true);
    try {
      const values = form.merged(await fresh());
      const { enabled, channelId, message, mention } = values;
      await api.post(`/api/g/${gid}/boost`, { enabled, channel_id: channelId, message, mention });
      form.saved(values);
      patch({ enabled, channel_id: channelId || null, message, mention });
      push("ok", "Boost-Nachricht gespeichert.");
    } catch (err) {
      push("err", errText(err));
    } finally {
      setBusy(false);
    }
  }

  async function uploadImage(file: File) {
    const form = new FormData();
    form.append("image", file);
    setImgBusy(true);
    try {
      const r = await api.upload(`/api/g/${gid}/boost/upload`, form);
      patch({ image: r.url });
      push("ok", "Banner hochgeladen.");
    } catch (err) {
      push("err", errText(err));
    } finally {
      setImgBusy(false);
    }
  }

  async function applyUrl() {
    if (imgBusy || isBlank(urlInput) || !uv.validateAll()) return;
    const u = urlInput.trim();
    setImgBusy(true);
    try {
      await api.post(`/api/g/${gid}/boost/image`, { url: u });
      patch({ image: u });
      setUrlInput((now) => (now.trim() === u ? "" : now)); // eine schon getippte nächste URL bleibt
      uv.reset();
      push("ok", "Bild über URL gesetzt.");
    } catch (err) {
      push("err", errText(err));
    } finally {
      setImgBusy(false);
    }
  }

  async function removeImage() {
    setImgBusy(true);
    try {
      await api.post(`/api/g/${gid}/boost/image`, { url: "" });
      patch({ image: null });
      push("ok", "Banner entfernt.");
    } catch (err) {
      push("err", errText(err));
    } finally {
      setImgBusy(false);
    }
  }

  return (
    <>
      <PageHeader title="Boost-Nachricht" subtitle="Mitglieder fürs Boosten des Servers feiern" />
      {enabled && !channelId && (
        <InfoBanner>Bitte einen Channel wählen — sonst wird nichts gepostet.</InfoBanner>
      )}

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        {/* Einstellungen */}
        <Panel title="Einstellungen">
          <div className="toggle-card mb-5">
            <span>
              <span className="tc-label block">Aktiviert</span>
              <span className="block text-sm text-muted">Boost-Nachricht im gewählten Channel posten.</span>
            </span>
            <label className="switch">
              <input type="checkbox" aria-label="Aktiviert" checked={enabled} onChange={() => form.set({ enabled: !enabled })} />
              <span className="track" />
              <span className="thumb" />
            </label>
          </div>

          <div className="toggle-card mb-5">
            <span>
              <span className="tc-label block">Booster erwähnen</span>
              <span className="block text-sm text-muted">Das Mitglied in der Nachricht direkt pingen.</span>
            </span>
            <label className="switch">
              <input type="checkbox" aria-label="Booster erwähnen" checked={mention} onChange={() => form.set({ mention: !mention })} />
              <span className="track" />
              <span className="thumb" />
            </label>
          </div>

          <Field label="Channel" required={enabled} error={v.showError("channel_id")} className="mb-5">
            <select
              className="field"
              value={channelId}
              onChange={(e) => form.set({ channelId: e.target.value })}
              onBlur={v.blur("channel_id")}
            >
              <option value="">— kein Channel —</option>
              {data.channels.map((c) => (
                <option key={c.id} value={c.id}>
                  #{c.name}
                </option>
              ))}
            </select>
          </Field>

          <div className="mb-2.5 flex flex-wrap items-center gap-2">
            <span className="eyebrow mr-1">Platzhalter</span>
            {data.placeholders.map((p) => (
              <button key={p} type="button" onClick={() => insert(p)} title={PLACEHOLDER_HELP[p]} className="var-chip">
                {p}
              </button>
            ))}
          </div>
          <Field error={v.showError("message")}>
            <textarea
              ref={taRef}
              aria-label="Nachricht"
              className="field min-h-[110px] resize-y font-sans"
              value={message}
              onChange={(e) => form.set({ message: e.target.value })}
              onBlur={v.blur("message")}
              placeholder={data.default_message}
            />
          </Field>

          <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
            <button type="button" className="btn btn-ghost btn-sm" onClick={() => form.set({ message: data.default_message })}>
              Standardtext einsetzen
            </button>
            <button className="btn-primary" onClick={save} disabled={busy || !v.isValid}>
              {busy ? "Speichere…" : "Speichern"}
            </button>
          </div>
        </Panel>

        {/* Live-Vorschau (Discord Boost Card) */}
        <Panel title="Live-Vorschau">
          <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} className="dc-preview">
            <div className="dc-banner" style={image ? { backgroundImage: `url(${JSON.stringify(image)})` } : undefined} />
            <div className="dc-body">
              <div className="grid h-[54px] w-[54px] place-items-center rounded-2xl bg-accent-fill text-xl font-bold text-accent-ink dc-av">
                B
              </div>
              <div className="dc-name">
                Booster
                <Icon name="sparkle" size={14} className="text-[var(--r-epic)]" />
              </div>
              <div className="dc-text whitespace-pre-wrap"><DiscordMarkdown text={preview} /></div>
            </div>
          </motion.div>
          <p className="mt-3 text-[0.8rem] text-faint">
            So sieht die Boost-Nachricht ungefähr aus (echte Werte beim Boost).
          </p>
        </Panel>
      </div>

      {/* Banner / Boost-Bild */}
      <Panel title="Banner / Boost-Bild">
        <p className="mb-4 text-sm text-muted">
          Optionales Bild oder GIF, das groß unter der Nachricht angezeigt wird. Per Drag &amp; Drop, Datei-Auswahl
          oder URL.
        </p>
        <ImageDropzone imageUrl={image} busy={imgBusy} onFile={uploadImage} onRemove={removeImage} label="Banner" />

        <div className="mt-4 flex flex-col gap-2 sm:flex-row sm:items-start">
          <Field error={uv.showError("url")} className="flex-1">
            <input
              className="field"
              aria-label="Bild-URL"
              value={urlInput}
              onChange={(e) => setUrlInput(e.target.value)}
              onBlur={uv.blur("url")}
              placeholder="…oder Bild-URL einfügen (https://…)"
              onKeyDown={(e) => e.key === "Enter" && applyUrl()}
            />
          </Field>
          <button className="btn-ghost" onClick={applyUrl} disabled={imgBusy || isBlank(urlInput) || !uv.isValid}>
            <Icon name="check" size={16} /> URL übernehmen
          </button>
        </div>
      </Panel>
    </>
  );
}
