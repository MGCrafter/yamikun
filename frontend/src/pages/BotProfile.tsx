import { useState } from "react";
import { useParams } from "react-router-dom";
import { useApiData } from "../lib/useApiData";
import { api, errText } from "../lib/api";
import { useToast } from "../components/ui/Toast";
import { ImageDropzone } from "../components/ui/ImageDropzone";
import { PageHeader, Panel, InfoBanner } from "../components/common";
import { LoadState } from "../components/LoadState";
import { Field } from "../components/ui/Field";
import { useServerForm } from "../lib/useServerForm";
import { useUnsavedWarning } from "../lib/useUnsavedWarning";
import { useValidation } from "../lib/useValidation";
import { maxLen, DISCORD } from "../lib/validators";

type BotProfileData = {
  nick: string;
  avatar: string | null;
  bot_name: string;
  global_avatar: string | null;
  can_change_nick: boolean;
};

const read = (d: BotProfileData | null) => ({ nick: d?.nick ?? "" });

export default function BotProfile() {
  const { gid } = useParams();
  const { push } = useToast();
  const { data, error, reload, fresh, patch } = useApiData<BotProfileData>(`/api/g/${gid}/botprofile`);

  const form = useServerForm(data, read);
  const { nick } = form.values;
  const [busy, setBusy] = useState(false);
  const [imgBusy, setImgBusy] = useState(false);
  const v = useValidation({ nick }, { nick: [maxLen(DISCORD.NICK)] });
  useUnsavedWarning(form.dirty);

  if (!data) return <LoadState error={error} onRetry={reload} />;
  const avatar = data.avatar;

  async function saveNick() {
    if (busy || !v.validateAll()) return;
    setBusy(true);
    try {
      const values = form.merged(await fresh());
      const r = await api.post(`/api/g/${gid}/botprofile/nick`, values);
      form.saved(values);
      patch({ nick: r.nick });
      push("ok", values.nick.trim() ? "Server-Nickname gesetzt." : "Nickname zurückgesetzt.");
    } catch (err) {
      push("err", errText(err));
    } finally {
      setBusy(false);
    }
  }

  async function uploadAvatar(file: File) {
    const form = new FormData();
    form.append("image", file);
    setImgBusy(true);
    try {
      const r = await api.upload(`/api/g/${gid}/botprofile/avatar`, form);
      patch({ avatar: r.url });
      push("ok", "Server-Avatar gesetzt.");
    } catch (err) {
      push("err", errText(err));
    } finally {
      setImgBusy(false);
    }
  }

  async function removeAvatar() {
    setImgBusy(true);
    try {
      await api.post(`/api/g/${gid}/botprofile/avatar/remove`, {});
      patch({ avatar: null });
      push("ok", "Server-Avatar entfernt.");
    } catch (err) {
      push("err", errText(err));
    } finally {
      setImgBusy(false);
    }
  }

  return (
    <>
      <PageHeader title="Bot-Serverprofil" subtitle="Name & Avatar des Bots auf diesem Server" />
      {!data.can_change_nick && (
        <InfoBanner>
          Dem Bot fehlt die Berechtigung „Nickname ändern" — der Name lässt sich evtl. nicht setzen.
        </InfoBanner>
      )}

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <Panel title="Server-Nickname">
          <p className="mb-4 text-sm text-muted">
            So heißt <b>{data.bot_name || "der Bot"}</b> auf diesem Server. Leer lassen = globaler Name.
          </p>
          <Field label="Nickname" error={v.showError("nick")} className="mb-4">
            <input
              className="field"
              value={nick}
              onChange={(e) => form.set({ nick: e.target.value })}
              onBlur={v.blur("nick")}
              maxLength={32}
              placeholder={data.bot_name}
              onKeyDown={(e) => e.key === "Enter" && saveNick()}
            />
          </Field>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <button type="button" className="btn btn-ghost btn-sm" onClick={() => form.set({ nick: "" })}>
              Zurücksetzen
            </button>
            <button className="btn-primary" onClick={saveNick} disabled={busy || !v.isValid}>
              {busy ? "Speichere…" : "Nickname speichern"}
            </button>
          </div>
        </Panel>

        <Panel title="Server-Avatar">
          <p className="mb-4 text-sm text-muted">
            Server-spezifisches Bild des Bots. <b>Hinweis:</b> Discord unterstützt das für Bots nicht
            überall — schlägt es fehl, bleibt der globale Avatar.
          </p>
          <div className="max-w-[240px]">
            <ImageDropzone
              imageUrl={avatar}
              busy={imgBusy}
              onFile={uploadAvatar}
              onRemove={removeAvatar}
              label="Avatar"
              aspect="aspect-square"
              limit="max. 10 MB"
            />
          </div>
          {!avatar && data.global_avatar && (
            <div className="mt-4 flex items-center gap-3 text-sm text-muted">
              <img src={data.global_avatar} alt="" className="h-10 w-10 rounded-full object-cover" />
              Aktuell: globaler Avatar
            </div>
          )}
        </Panel>
      </div>
    </>
  );
}
