import { ApiError, errText } from "../lib/api";
import { EmptyState, Spinner } from "./common";

/** Ersetzt den Seiteninhalt, solange keine Daten da sind: Ladeanzeige oder Fehler. */
export function LoadState({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  if (!error) return <Spinner />;
  return (
    <EmptyState icon="alert">
      <p role="alert">{errText(error)}</p>
      <div className="mt-5 flex flex-wrap justify-center gap-3">
        {error instanceof ApiError && error.status === 401 && (
          <a href="/login" className="btn-primary">
            Anmelden
          </a>
        )}
        <button type="button" className="btn-ghost" onClick={onRetry}>
          Erneut versuchen
        </button>
      </div>
    </EmptyState>
  );
}
