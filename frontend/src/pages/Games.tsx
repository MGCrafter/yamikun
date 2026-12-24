import { useCallback, useEffect, useState } from "react";
import { useParams } from "react-router-dom";
import { useApiData } from "../lib/useApiData";
import { api, ApiError, errText, type GameCfg, type GamesData } from "../lib/api";
import { useToast } from "../components/ui/Toast";
import { Icon } from "../components/Icon";
import { NumberStepper } from "../components/ui/NumberStepper";
import { PageHeader, Panel, EmptyState } from "../components/common";
import { LoadState } from "../components/LoadState";
import { Field } from "../components/ui/Field";
import { same, useServerForm } from "../lib/useServerForm";
import { useUnsavedWarning } from "../lib/useUnsavedWarning";
import { useValidation } from "../lib/useValidation";
import { required, maxLen } from "../lib/validators";

const EMPTY_GAME = { game: "", interval: "30", cap: "12", emoji: "" };

export default function Games() {
  const { gid } = useParams();
  const { push } = useToast();
  const { data, error, reload, fresh, patch } = useApiData<GamesData>(`/api/g/${gid}/games`);

  const [newGame, setNewGame] = useState(EMPTY_GAME);
  const [adding, setAdding] = useState(false);
  const known = data?.games.some((g) => g.name.toLowerCase() === newGame.game.trim().toLowerCase());
  const v = useValidation(
    { game: newGame.game },
    {
      game: [
        required("Bitte einen Spielnamen eingeben."), maxLen(100),
        () => (known ? "Dieses Spiel gibt es schon. Du kannst es unten in der Liste ändern." : null),
      ],
    },
  );

  // Jede Zeile ist ein eigenes Formular, gewarnt wird aber nur einmal für die ganze Seite.
  const [dirtyRows, setDirtyRows] = useState<Record<string, boolean>>({});
  const markRow = useCallback(
    (name: string, dirty: boolean) => setDirtyRows((rows) => ({ ...rows, [name]: dirty })),
    [],
  );
  useUnsavedWarning(newGame.game.trim() !== "" || Object.values(dirtyRows).includes(true));

  if (!data) return <LoadState error={error} onRetry={reload} />;

  async function addGame(e: React.FormEvent) {
    e.preventDefault();
    if (!v.validateAll()) return;
    setAdding(true);
    try {
      const name = newGame.game.trim().toLowerCase();
      // Inzwischen anderswo angelegt? Dann nicht überschreiben, der Hinweis steht jetzt am Feld.
      if ((await fresh()).games.some((g) => g.name.toLowerCase() === name)) return;
      await api.post(`/api/g/${gid}/games/add`, newGame);
      push("ok", "Spiel hinzugefügt.");
      setNewGame((now) => (same(now, newGame) ? EMPTY_GAME : now)); // ein schon getipptes nächstes Spiel bleibt
      v.reset();
      void reload();
    } catch (err) {
      push("err", errText(err));
    } finally {
      setAdding(false);
    }
  }

  /** Speichert eine Zeile und liefert die abgeschickten Werte, bei einem Fehler null. */
  async function saveRow(name: string, merged: (g: GameCfg) => RowValues) {
    try {
      const current = (await fresh()).games.find((g) => g.name === name);
      if (!current) throw new ApiError(404, "unknown_game");
      const values = merged(current);
      await api.post(`/api/g/${gid}/games/add`, { game: name, ...values });
      push("ok", "Gespeichert.");
      void reload();
      return values;
    } catch (err) {
      push("err", errText(err));
      return null;
    }
  }

  async function removeGame(name: string) {
    if (!confirm(`Spiel „${name}“ entfernen?`)) return;
    try {
      await api.post(`/api/g/${gid}/games/remove`, { game: name });
      push("ok", "Spiel entfernt.");
      reload();
    } catch (err) {
      push("err", errText(err));
    }
  }

  async function addAlias(game: string, alias: string) {
    try {
      await api.post(`/api/g/${gid}/games/alias`, { game, alias });
      push("ok", "Alias gespeichert.");
      void reload();
      return true;
    } catch (err) {
      push("err", errText(err));
      return false;
    }
  }

  async function removeAlias(alias: string) {
    try {
      await api.post(`/api/g/${gid}/games/alias/remove`, { alias });
      push("ok", "Alias entfernt.");
      reload();
    } catch (err) {
      push("err", errText(err));
    }
  }

  async function setChannel(channelId: string) {
    try {
      await api.post(`/api/g/${gid}/channel`, { channel_id: channelId });
      push("ok", "Drop-Channel gespeichert.");
      patch({ channel_id: channelId || null });
      void reload();
    } catch (err) {
      push("err", errText(err));
    }
  }

  return (
    <>
      <PageHeader title="Spiele & Channel" subtitle={data.guild.name} />

      <Panel title="Belohnungs-Spiele">
        <p className="mb-4 text-sm text-muted">
          1 Booster-Pack je X Minuten Spielzeit, begrenzt auf Y Packs pro Tag — je Spiel einstellbar.
          Auf Servern, die keinem globalen Owner gehören, gelten mindestens 30 Minuten und höchstens 12 Packs.
          Das Booster-Emote ist der <b>Name</b> eines Server-Emojis (z. B. <code className="rounded bg-bg2 px-1.5 py-0.5 text-accent">MeinBoosterEmote</code>); <b>leer lassen</b> = Standard 🎴.
        </p>

        <form onSubmit={addGame} className="mb-4 flex flex-wrap items-end gap-2.5">
          <Field label="Spiel" required error={v.showError("game")} className="min-w-[180px] flex-1">
            <input
              className="field"
              placeholder="Spielname (wie in Discord)"
              maxLength={100}
              value={newGame.game}
              onChange={(e) => setNewGame({ ...newGame, game: e.target.value })}
              onBlur={v.blur("game")}
            />
          </Field>
          <span className="inline-flex items-center gap-1.5 text-[0.82rem] text-muted">
            alle
            <NumberStepper
              label="Minuten pro Booster-Pack"
              value={newGame.interval}
              min={1}
              max={1440}
              onChange={(v) => setNewGame({ ...newGame, interval: v })}
            />
            Min
          </span>
          <span className="inline-flex items-center gap-1.5 text-[0.82rem] text-muted">
            max
            <NumberStepper
              label="Packs pro Tag"
              value={newGame.cap}
              min={1}
              max={100}
              onChange={(v) => setNewGame({ ...newGame, cap: v })}
            />
            /Tag
          </span>
          <button className="btn-primary" disabled={adding || !v.isValid || !newGame.interval || !newGame.cap}>
            Hinzufügen
          </button>
        </form>

        {data.games.length === 0 ? (
          <EmptyState>Keine Spiele eingetragen.</EmptyState>
        ) : (
          <div className="flex flex-col gap-2">
            {data.games.map((g) => (
              <GameRow
                key={g.name}
                g={g}
                onSave={saveRow}
                onDirty={markRow}
                onRemove={removeGame}
                onAddAlias={addAlias}
                onRemoveAlias={removeAlias}
              />
            ))}
          </div>
        )}
      </Panel>

      <Panel title="Karten-Drop-Channel">
        <p className="mb-4 text-sm text-muted">
          Wohin der Bot neue Karten-Drops meldet. Ohne Channel gehen sie per DM raus.
        </p>
        <select
          className="field"
          aria-label="Karten-Drop-Channel"
          value={data.channel_id ?? ""}
          onChange={(e) => setChannel(e.target.value)}
        >
          <option value="">— DMs (kein Channel) —</option>
          {data.channels.map((c) => (
            <option key={c.id} value={c.id}>
              #{c.name}
            </option>
          ))}
        </select>
      </Panel>
    </>
  );
}

type RowValues = { interval: string; cap: string; emoji: string };
const readGame = (g: GameCfg | null): RowValues => ({
  interval: String(g?.interval ?? ""),
  cap: String(g?.cap ?? ""),
  emoji: g?.emoji ?? "",
});

function GameRow({
  g,
  onSave,
  onDirty,
  onRemove,
  onAddAlias,
  onRemoveAlias,
}: {
  g: GameCfg;
  onSave: (name: string, merged: (g: GameCfg) => RowValues) => Promise<RowValues | null>;
  onDirty: (name: string, dirty: boolean) => void;
  onRemove: (name: string) => void;
  onAddAlias: (game: string, alias: string) => Promise<boolean>;
  onRemoveAlias: (alias: string) => void;
}) {
  const form = useServerForm(g, readGame);
  const { interval, cap, emoji } = form.values;
  const [alias, setAlias] = useState("");

  const dirty = form.dirty || alias.trim() !== "";
  useEffect(() => {
    onDirty(g.name, dirty);
    return () => onDirty(g.name, false);
  }, [g.name, dirty, onDirty]);

  async function submit() {
    const sent = await onSave(g.name, form.merged);
    if (sent) form.saved(sent);
  }

  async function submitAlias(e: React.FormEvent) {
    e.preventDefault();
    const clean = alias.trim();
    // Ein abgelehnter Alias bleibt zum Korrigieren stehen.
    if (clean && (await onAddAlias(g.name, clean))) setAlias((now) => (now.trim() === clean ? "" : now));
  }

  return (
    <div className="flex items-start gap-2">
      <div className="flex min-w-0 flex-1 flex-col gap-2 rounded-md border border-border bg-surface-2 px-3.5 py-2.5">
        <div className="flex flex-wrap items-center gap-3.5">
          <span className="inline-flex min-w-[150px] flex-1 items-center gap-2 truncate font-semibold">
            <span className="text-faint">
              <Icon name="gamepad" size={16} />
            </span>
            <span className="truncate">{g.name}</span>
          </span>
          <span className="inline-flex items-center gap-1.5 text-[0.82rem] text-muted">
            alle
            <NumberStepper label={`Minuten pro Booster-Pack, ${g.name}`} value={interval} min={1} max={1440}
              onChange={(value) => form.set({ interval: value })} />
            Min
          </span>
          <span className="inline-flex items-center gap-1.5 text-[0.82rem] text-muted">
            max
            <NumberStepper label={`Packs pro Tag, ${g.name}`} value={cap} min={1} max={100}
              onChange={(value) => form.set({ cap: value })} />
            /Tag
          </span>
          <label className="inline-flex max-w-full items-center gap-1.5 text-[0.82rem] text-muted">
            Emote
            <input
              className="field w-52 min-w-0 px-2 py-1.5"
              value={emoji}
              placeholder="Server-Emoji-Name (leer = 🎴)"
              onChange={(e) => form.set({ emoji: e.target.value })}
            />
          </label>
          <button
            className="btn-primary px-3.5 py-2 text-[0.82rem]"
            onClick={submit}
            disabled={!interval || !cap}
          >
            Speichern
          </button>
        </div>
        {(!interval || !cap) && (
          <p className="field-error" role="alert">Bitte Minuten und Packs pro Tag angeben.</p>
        )}
        <form onSubmit={submitAlias} className="flex flex-wrap items-center gap-2 text-[0.82rem] text-muted">
          <span>Zusätzliche Discord-Namen:</span>
          {g.aliases.length === 0 ? (
            <span className="text-faint">keine</span>
          ) : (
            g.aliases.map((a) => (
              <button
                key={a}
                type="button"
                className="rounded-full border border-border max-w-full truncate bg-bg2 px-2 py-1 text-txt hover:border-danger"
                title="Alias entfernen"
                aria-label={`Alias „${a}“ entfernen`}
                onClick={() => onRemoveAlias(a)}
              >
                {a} ×
              </button>
            ))
          )}
          <input
            className="field w-52 min-w-0 px-2 py-1.5"
            aria-label={`Zusätzlicher Discord-Name für ${g.name}`}
            value={alias}
            placeholder="z.B. Valorant Tracker"
            maxLength={100}
            onChange={(e) => setAlias(e.target.value)}
          />
          <button className="btn px-3 py-1.5 text-[0.82rem]" disabled={!alias.trim()}>
            Alias hinzufügen
          </button>
        </form>
      </div>
      <button title="Entfernen" aria-label={`Spiel „${g.name}“ entfernen`} onClick={() => onRemove(g.name)} className="icon-btn flex-none">
        <Icon name="x" size={16} />
      </button>
    </div>
  );
}
