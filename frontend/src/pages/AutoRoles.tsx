import { useState } from "react";
import { useParams } from "react-router-dom";
import { useApiData } from "../lib/useApiData";
import { api, errText } from "../lib/api";
import { sortedIds, toggled, useServerForm } from "../lib/useServerForm";
import { useUnsavedWarning } from "../lib/useUnsavedWarning";
import { useToast } from "../components/ui/Toast";
import { PageHeader, Panel, InfoBanner } from "../components/common";
import { LoadState } from "../components/LoadState";

type RoleEntry = {
  id: string;
  name: string;
  color: string | null;
  assignable: boolean;
};

type AutoRolesData = {
  enabled: boolean;
  role_ids: string[];
  roles: RoleEntry[];
  can_manage_roles: boolean;
};

// Unbekannte Rollen-IDs bleiben stehen; gelöschte sortiert der Server beim Speichern aus.
const read = (d: AutoRolesData | null) => ({ enabled: d?.enabled ?? false, selected: sortedIds(d?.role_ids) });

export default function AutoRoles() {
  const { gid } = useParams();
  const { push } = useToast();
  const { data, error, reload, fresh, patch } = useApiData<AutoRolesData>(`/api/g/${gid}/autoroles`);

  const form = useServerForm(data, read);
  const { enabled, selected } = form.values;
  const [busy, setBusy] = useState(false);

  useUnsavedWarning(form.dirty);

  if (!data) return <LoadState error={error} onRetry={reload} />;

  function toggle(roleId: string) {
    form.set(({ selected: prev }) => ({ selected: toggled(prev, roleId) }));
  }

  async function save() {
    setBusy(true);
    try {
      const values = form.merged(await fresh());
      const { enabled, selected } = values;
      await api.post(`/api/g/${gid}/autoroles`, { enabled, role_ids: selected });
      form.saved(values);
      patch({ enabled, role_ids: selected });
      push("ok", "Auto-Rollen gespeichert.");
    } catch (err) {
      push("err", errText(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <PageHeader title="Auto-Rollen" subtitle="Rollen automatisch beim Beitritt vergeben" />

      {!data.can_manage_roles && (
        <InfoBanner>
          Dem Bot fehlt die Berechtigung <strong>Rollen verwalten</strong> — Auto-Rollen können
          nicht vergeben werden, bis diese Berechtigung erteilt wird.
        </InfoBanner>
      )}

      <Panel title="Einstellungen">
        {/* An/Aus-Schalter */}
        <div className="toggle-card mb-5">
          <span>
            <span className="tc-label block">Aktiviert</span>
            <span className="block text-sm text-muted">
              Neue Mitglieder erhalten beim Beitritt die gewählten Rollen.
            </span>
          </span>
          <label className="switch">
            <input type="checkbox" aria-label="Aktiviert" checked={enabled} onChange={() => form.set({ enabled: !enabled })} />
            <span className="track" />
            <span className="thumb" />
          </label>
        </div>

        {/* Rollen-Auswahl */}
        <h3 className="mb-3 text-[15px] font-semibold">Rollen auswählen</h3>

        {data.roles.length === 0 ? (
          <p className="text-sm text-muted">Keine vergebbare Rolle gefunden.</p>
        ) : (
          <div className="flex flex-col gap-1.5">
            {data.roles.map((role) => {
              const checked = selected.includes(role.id);
              // Abwählen geht immer, neu auswählen nur, was der Bot auch vergeben kann.
              const disabled = !role.assignable && !checked;
              return (
                <label
                  key={role.id}
                  className={`flex cursor-pointer items-center gap-3 rounded-md border px-3 py-2.5 transition-colors ${
                    disabled
                      ? "cursor-not-allowed border-border text-muted"
                      : checked
                        ? "border-accent/40 bg-accent-soft"
                        : "border-border hover:border-border-strong hover:bg-surface-2"
                  }`}
                >
                  <input
                    type="checkbox"
                    className="flex-none accent-accent"
                    checked={checked}
                    disabled={disabled}
                    onChange={() => !disabled && toggle(role.id)}
                  />
                  {/* Farb-Punkt der Rolle */}
                  {role.color ? (
                    <span
                      className="inline-block h-3 w-3 flex-none rounded-full"
                      style={{ backgroundColor: role.color }}
                    />
                  ) : (
                    <span className="inline-block h-3 w-3 flex-none rounded-full bg-muted/40" />
                  )}
                  <span className="min-w-0 flex-1 text-[14px] font-medium [overflow-wrap:anywhere]">{role.name}</span>
                  {!role.assignable && (
                    <span className="flex-none rounded-full bg-warning/15 px-2 py-0.5 text-[11px] font-semibold text-warning">
                      über Bot-Rolle
                    </span>
                  )}
                </label>
              );
            })}
          </div>
        )}

        <div className="mt-5 flex justify-end">
          <button className="btn-primary" onClick={save} disabled={busy}>
            {busy ? "Speichere…" : "Speichern"}
          </button>
        </div>
      </Panel>
    </>
  );
}
