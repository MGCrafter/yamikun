import { Component, type ReactNode } from "react";
import { EmptyState } from "./common";

/** Eine nachgeladene Seitendatei fehlt, meist weil inzwischen ein neuer Build läuft. */
export class ChunkError extends Error {}

const RELOADED_KEY = "yami-reloaded-build";

/**
 * Lädt höchstens einmal je Build neu. Fehlt die Datei danach immer noch, bleibt
 * der Button. Das Startskript trägt den Hash des laufenden Builds im Namen.
 */
async function reloadOnce() {
  const build = document.querySelector<HTMLScriptElement>('script[type="module"]')?.src ?? "";
  try {
    if (sessionStorage.getItem(RELOADED_KEY) === build) return;
    // Startet der Server gerade neu, würde ein Neuladen auf seiner Fehlerseite landen.
    if (!(await fetch("/", { method: "HEAD", cache: "no-store" })).ok) return;
    sessionStorage.setItem(RELOADED_KEY, build);
    location.reload();
  } catch {
    /* Kein Netz oder kein Speicher: Button statt Automatik. */
  }
}

export class ErrorBoundary extends Component<{ children: ReactNode }, { error: unknown }> {
  state = { error: null as unknown };

  static getDerivedStateFromError(error: unknown) {
    return { error };
  }

  componentDidCatch(error: unknown) {
    if (error instanceof ChunkError) void reloadOnce();
  }

  render() {
    if (!this.state.error) return this.props.children;
    return (
      <EmptyState icon="alert">
        <p role="alert">
          {this.state.error instanceof ChunkError
            ? "Diese Seite konnte nicht geladen werden. Vielleicht gibt es gerade eine neue Version."
            : "Hier ist etwas schiefgelaufen."}
        </p>
        <button type="button" className="btn-primary mt-5" onClick={() => location.reload()}>
          Neu laden
        </button>
      </EmptyState>
    );
  }
}
