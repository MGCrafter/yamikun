import { useAuth } from "../lib/auth";
import { useEffect, useState } from "react";
import { useParams } from "react-router-dom";
import { useApiData } from "../lib/useApiData";
import { api, errText, type CoinUsers, type EconomyData } from "../lib/api";
import { useToast } from "../components/ui/Toast";
import { Avatar } from "../components/ui/Avatar";
import { fmtNum } from "../lib/utils";
import { PageHeader, Panel, InfoBanner } from "../components/common";
import { LoadState } from "../components/LoadState";
import { Field } from "../components/ui/Field";
import { useUnsavedWarning } from "../lib/useUnsavedWarning";
import { useValidation } from "../lib/useValidation";
import { required, intRange } from "../lib/validators";

const COIN_MAX = 1_000_000_000;

export default function Economy() {
  const { gid } = useParams();
  const { me } = useAuth();
  const { push } = useToast();
  const [scope, setScope] = useState<"guild" | "all">("guild");
  const path = `/api/g/${gid}/economy?scope=${scope}`;
  const { data, error, reload } = useApiData<EconomyData>(path);
  // Große Server passen nicht in eine Auswahlliste, dort findet die Suche den Rest.
  const [search, setSearch] = useState("");
  const [term, setTerm] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setTerm(search.trim()), 250); // erst nach einer Tipppause fragen
    return () => clearTimeout(timer);
  }, [search]);
  const found = useApiData<CoinUsers>(term ? `${path}&search=${encodeURIComponent(term)}` : path);
  const people = found.data?.users ?? [];
  const [picked, setPicked] = useState("");
  // Nur wer in der aktuellen Liste steht, ist sichtbar ausgewählt.
  const userId = people.some((u) => u.id === picked) ? picked : "";
  const [amount, setAmount] = useState("");
  const [busy, setBusy] = useState(false);
  const v = useValidation(
    { user_id: userId, amount },
    {
      user_id: [required("Bitte einen Nutzer wählen.")],
      amount: [
        required("Bitte einen Betrag angeben."),
        intRange(-COIN_MAX, COIN_MAX, "Bitte eine ganze Zahl im erlaubten Bereich."),
      ],
    },
  );

  useUnsavedWarning(amount !== "");

  if (!data) return <LoadState error={error} onRetry={reload} />;

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!v.validateAll()) return;
    setBusy(true);
    try {
      await api.post(`/api/g/${gid}/economy/coins`, { user_id: userId, amount });
      push("ok", "Coins angepasst.");
      setAmount((now) => (now === amount ? "" : now)); // ein schon getippter nächster Betrag bleibt
      v.reset();
      reload();
    } catch (err) {
      push("err", errText(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <PageHeader title="Economy" subtitle={data.more ? `Die ersten ${data.leaderboard.length} nach XP` : `${data.leaderboard.length} Nutzer`} />
      <InfoBanner>Coins, XP und Level sind global — serverübergreifend pro Nutzer.</InfoBanner>

      <div className="mb-4 mt-1 flex flex-wrap items-center gap-3">
        <span className="eyebrow">Anzeige</span>
        <div className="seg">
          {(["guild", "all"] as const).map((k) => (
            <button key={k} data-on={scope === k} aria-pressed={scope === k} onClick={() => setScope(k)}>
              {k === "guild" ? "Nur dieser Server" : "Alle Server"}
            </button>
          ))}
        </div>
      </div>

      {me?.can_manage_global_assets && <Panel title="Coins anpassen">
        <p className="mb-4 text-sm text-muted">Positiver Wert gutschreiben, negativer abziehen.</p>
        <Field
          label="Nutzer suchen"
          className="mb-4"
          hint={
            <span role="status">
              {found.error
                ? errText(found.error)
                : !found.data
                  ? "Suche läuft…"
                  : people.length === 0
                    ? "Niemand gefunden."
                    : found.data.users_more
                      ? `Zu viele Treffer für die Liste, hier stehen die ersten ${people.length}. Such nach Name oder Discord-ID.`
                      : `${people.length} Nutzer zur Auswahl.`}
            </span>
          }
        >
          <input
            className="field"
            type="search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            maxLength={100}
            placeholder="Name oder Discord-ID"
          />
        </Field>
        <form onSubmit={submit} className="coin-form">
          <Field label="Nutzer" required error={v.showError("user_id")}>
            <select
              className="field"
              value={userId}
              onChange={(e) => setPicked(e.target.value)}
              onBlur={v.blur("user_id")}
            >
              <option value="">— Nutzer wählen —</option>
              {people.map((u) => (
                <option key={u.id} value={u.id}>
                  {u.name}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Betrag" required error={v.showError("amount")}>
            <input
              className="field"
              type="number"
              step="1"
              value={amount}
              onChange={(e) => setAmount(e.target.value)}
              onBlur={v.blur("amount")}
              placeholder="z. B. 1000 oder -500"
            />
          </Field>
          <button className="btn-primary" disabled={busy || !v.isValid}>
            Übernehmen
          </button>
        </form>
      </Panel>}

      <Panel title="Leaderboard">
        <div className="overflow-x-auto">
          <table className="lb">
            <thead>
              <tr>
                <th>#</th>
                <th>Nutzer</th>
                <th>Level</th>
                <th>XP</th>
                <th>Coins</th>
              </tr>
            </thead>
            <tbody>
              {data.leaderboard.length === 0 && (
                <tr>
                  <td colSpan={5} className="py-7 text-center text-faint">
                    Noch keine Nutzer.
                  </td>
                </tr>
              )}
              {data.leaderboard.map((r) => {
                const medal = r.rank === 1 ? "🥇" : r.rank === 2 ? "🥈" : r.rank === 3 ? "🥉" : null;
                return (
                  <tr key={r.user_id}>
                    <td>{medal ? <span className="text-[17px]">{medal}</span> : r.rank}</td>
                    <td>
                      <span className="lb-user">
                        <Avatar src={r.avatar} name={r.name} size={30} />
                        <span className="nm">{r.name}</span>
                      </span>
                    </td>
                    <td className="num">{r.level}</td>
                    <td className="num">{fmtNum(r.xp)}</td>
                    <td className="coins">{fmtNum(r.coins)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </Panel>
    </>
  );
}
