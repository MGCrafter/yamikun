import { useState } from "react";
import { useParams } from "react-router-dom";
import { useApiData } from "../lib/useApiData";
import { api, errText } from "../lib/api";
import { useServerForm } from "../lib/useServerForm";
import { useToast } from "../components/ui/Toast";
import { PageHeader, Panel, InfoBanner } from "../components/common";
import { LoadState } from "../components/LoadState";

type ChannelEntry = { id: string; name: string };
type RoleEntry = { id: string; name: string; color: string | null };

type AutomodData = {
  enabled: boolean;
  delete_mass_mentions: boolean;
  exempt_role_ids: string[];
  honeypot_channel_ids: string[];
  honeypot_ban: boolean;
  honeypot_delete_seconds: number;
  channels: ChannelEntry[];
  roles: RoleEntry[];
  can_ban_members: boolean;
  can_manage_messages: boolean;
};

// Unbekannte Channel- und Rollen-IDs bleiben stehen; gelöschte sortiert der Server beim Speichern aus.
const read = (d: AutomodData | null) => ({
  enabled: d?.enabled ?? false,
  deleteMassMentions: d?.delete_mass_mentions ?? true,
  honeypotChannelIds: d?.honeypot_channel_ids ?? [],
  exemptRoleIds: d?.exempt_role_ids ?? [],
  honeypotBan: d?.honeypot_ban ?? true,
  deleteDays: Math.round((d?.honeypot_delete_seconds ?? 604800) / 86400),
});

export default function Automod() {
  const { gid } = useParams();
  const { push } = useToast();
  const { data, error, reload, patch } = useApiData<AutomodData>(`/api/g/${gid}/automod`);

  const form = useServerForm(data, read);
  const { enabled, deleteMassMentions, honeypotChannelIds, exemptRoleIds, honeypotBan, deleteDays } = form.values;
  const [busy, setBusy] = useState(false);

  if (!data) return <LoadState error={error} onRetry={reload} />;

  const toggled = (list: string[], id: string) =>
    list.includes(id) ? list.filter((x) => x !== id) : [...list, id];

  async function save() {
    setBusy(true);
    try {
      const next = {
        enabled,
        delete_mass_mentions: deleteMassMentions,
        exempt_role_ids: exemptRoleIds,
        honeypot_channel_ids: honeypotChannelIds,
        honeypot_ban: honeypotBan,
        honeypot_delete_seconds: deleteDays * 86400,
      };
      await api.post(`/api/g/${gid}/automod`, next);
      form.saved(form.values);
      patch(next);
      push("ok", "AutoMod gespeichert.");
      void reload();
    } catch (err) {
      push("err", errText(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <PageHeader title="AutoMod & Honeypot" subtitle="Spam-Bots automatisch abfangen und bannen" />

      {(!data.can_ban_members || !data.can_manage_messages) && (
        <InfoBanner>
          Dem Bot fehlen noch Berechtigungen: {!data.can_manage_messages && <strong>Nachrichten verwalten</strong>}
          {!data.can_manage_messages && !data.can_ban_members && " und "}
          {!data.can_ban_members && <strong>Mitglieder bannen</strong>}. Der Honeypot funktioniert erst sauber,
          wenn diese Rechte gesetzt sind.
        </InfoBanner>
      )}

      <Panel title="Grundschutz">
        <div className="toggle-card mb-3">
          <span>
            <span className="tc-label block">AutoMod aktiviert</span>
            <span className="block text-sm text-muted">Honeypot und Spam-Regeln greifen nur, wenn AutoMod aktiv ist.</span>
          </span>
          <label className="switch">
            <input type="checkbox" checked={enabled} onChange={() => form.set({ enabled: !enabled })} />
            <span className="track" />
            <span className="thumb" />
          </label>
        </div>
        <div className="toggle-card">
          <span>
            <span className="tc-label block">@everyone/@here löschen</span>
            <span className="block text-sm text-muted">Normale User können keine Massenpings spammen.</span>
          </span>
          <label className="switch">
            <input type="checkbox" checked={deleteMassMentions} onChange={() => form.set({ deleteMassMentions: !deleteMassMentions })} />
            <span className="track" />
            <span className="thumb" />
          </label>
        </div>
      </Panel>

      <Panel title="Honeypot-Channels">
        <p className="mb-4 text-sm text-muted">
          Jeder normale User, der in einen dieser Channels schreibt, wird sofort behandelt. Admins, Mods und Ausnahme-Rollen sind geschützt.
        </p>
        {data.channels.length === 0 ? (
          <p className="text-sm text-muted">Keine Text-Channels gefunden.</p>
        ) : (
          <div className="flex flex-col gap-1.5">
            {data.channels.map((channel) => {
              const checked = honeypotChannelIds.includes(channel.id);
              return (
                <label
                  key={channel.id}
                  className={`flex cursor-pointer items-center gap-3 rounded-md border px-3 py-2.5 transition-colors ${
                    checked ? "border-danger/40 bg-danger/10" : "border-border hover:border-border-strong hover:bg-surface-2"
                  }`}
                >
                  <input
                    type="checkbox"
                    className="accent-danger"
                    checked={checked}
                    onChange={() => form.set({ honeypotChannelIds: toggled(honeypotChannelIds, channel.id) })}
                  />
                  <span className="flex-1 text-[14px] font-medium">#{channel.name}</span>
                  {checked && <span className="rounded-full bg-danger/15 px-2 py-0.5 text-[11px] font-semibold text-danger">Honeypot</span>}
                </label>
              );
            })}
          </div>
        )}

        <div className="mt-5 grid gap-4 sm:grid-cols-2">
          <div className="toggle-card">
            <span>
              <span className="tc-label block">User bannen</span>
              <span className="block text-sm text-muted">Empfohlen für echte Honeypot-Channels.</span>
            </span>
            <label className="switch">
              <input type="checkbox" checked={honeypotBan} onChange={() => form.set({ honeypotBan: !honeypotBan })} />
              <span className="track" />
              <span className="thumb" />
            </label>
          </div>
          <label className="label flex flex-col gap-2">
            Nachrichten beim Ban löschen
            <select className="field" value={deleteDays} onChange={(e) => form.set({ deleteDays: Number(e.target.value) })}>
              <option value={0}>Keine alten Nachrichten</option>
              <option value={1}>Letzte 24 Stunden</option>
              {[2, 3, 4, 5, 6, 7].map((days) => (
                <option key={days} value={days}>Letzte {days} Tage</option>
              ))}
            </select>
          </label>
        </div>
      </Panel>

      <Panel title="Ausnahme-Rollen">
        <p className="mb-4 text-sm text-muted">Diese Rollen werden vom AutoMod ignoriert — zusätzlich zu Admins und Mods.</p>
        {data.roles.length === 0 ? (
          <p className="text-sm text-muted">Keine Rollen gefunden.</p>
        ) : (
          <div className="flex flex-col gap-1.5">
            {data.roles.map((role) => {
              const checked = exemptRoleIds.includes(role.id);
              return (
                <label key={role.id} className="flex cursor-pointer items-center gap-3 rounded-md border border-border px-3 py-2.5 transition-colors hover:border-border-strong hover:bg-surface-2">
                  <input type="checkbox" className="accent-accent" checked={checked} onChange={() => form.set({ exemptRoleIds: toggled(exemptRoleIds, role.id) })} />
                  {role.color ? <span className="inline-block h-3 w-3 rounded-full" style={{ backgroundColor: role.color }} /> : <span className="inline-block h-3 w-3 rounded-full bg-muted/40" />}
                  <span className="flex-1 text-[14px] font-medium">{role.name}</span>
                </label>
              );
            })}
          </div>
        )}
      </Panel>

      <div className="flex justify-end">
        <button className="btn-primary" onClick={save} disabled={busy}>
          {busy ? "Speichere…" : "Speichern"}
        </button>
      </div>
    </>
  );
}
