import { useCallback, useEffect, useSyncExternalStore } from "react";
import { useToast } from "../components/ui/Toast";
import { api, errText } from "./api";

// Modulweiter Zwischenspeicher je Pfad (stale-while-revalidate): Beim Öffnen
// einer Seite erscheinen sofort die letzten Daten, im Hintergrund wird geprüft.
// `error` ist nur gesetzt, solange es keine Daten gibt.
type Entry = { data: unknown; error: unknown };
const EMPTY: Entry = { data: null, error: null };

const entries = new Map<string, Entry>();
const listeners = new Map<string, Set<() => void>>();
// Nur die jüngste Anfrage je Pfad zählt; ältere Antworten werden verworfen.
const latest = new Map<string, symbol>();

const read = (path: string) => entries.get(path) ?? EMPTY;

function write(path: string, entry: Entry) {
  entries.set(path, entry);
  listeners.get(path)?.forEach((notify) => notify());
}

/** `current` ist false, wenn inzwischen eine neuere Anfrage oder ein Speichern zählt. */
async function load(path: string): Promise<Entry & { current: boolean }> {
  const request = Symbol(path);
  latest.set(path, request);
  if (read(path).error) write(path, EMPTY); // Fehleransicht → Ladeanzeige
  const result: Entry = await api.get(path).then(
    (data) => ({ data, error: null }),
    (error) => ({ data: null, error }),
  );
  const current = latest.get(path) === request;
  if (current) {
    latest.delete(path);
    if (!result.error || !read(path).data) write(path, result);
  }
  return { ...result, current };
}

/**
 * Lädt einen GET-Endpunkt. Solange `data` null ist, zeigt die Seite <LoadState>.
 * Schlägt nur eine Aktualisierung fehl, bleiben die bisherigen Daten stehen und
 * ein Hinweis erscheint. Kommt jemand zum Tab zurück, wird neu geladen.
 */
export function useApiData<T extends object>(path: string) {
  const { push } = useToast();
  const subscribe = useCallback((notify: () => void) => {
    const set = listeners.get(path) ?? new Set();
    listeners.set(path, set.add(notify));
    return () => void set.delete(notify);
  }, [path]);
  const { data, error } = useSyncExternalStore(subscribe, () => read(path));

  /** Holt den aktuellen Stand; die Seite bleibt dabei stehen. */
  const reload = useCallback(async () => {
    const { error, current } = await load(path);
    if (error && current && read(path).data) push("err", `Aktualisieren fehlgeschlagen: ${errText(error)}`);
  }, [path, push]);

  /** Wie reload, liefert die Daten aber zurück und wirft bei einem Fehler. Für den Stand direkt vor dem Speichern. */
  const fresh = useCallback(async () => {
    const { data, error } = await load(path);
    if (error) throw error;
    return data as T;
  }, [path]);

  /** Trägt gespeicherte Änderungen ein. Noch laufende, ältere Antworten zählen dann nicht mehr. */
  const patch = useCallback((changes: Partial<T>) => {
    latest.delete(path);
    write(path, { data: { ...(read(path).data as T), ...changes }, error: null });
  }, [path]);

  useEffect(() => {
    // Läuft schon eine Anfrage, reicht deren Antwort.
    const refresh = () => {
      if (!document.hidden && !latest.has(path)) void reload();
    };
    if (!latest.has(path)) void reload();
    // focus zusätzlich: Bei zwei Fenstern nebeneinander ist keines je verborgen.
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [path, reload]);

  return { data: data as T | null, error, reload, fresh, patch };
}
