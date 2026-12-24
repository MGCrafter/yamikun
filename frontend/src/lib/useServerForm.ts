import { useState } from "react";

export const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

type State<V> = { values: V; base: V };

/** Nimmt `fresh`, behält aber die Felder, die `keep` als geändert erkennt. */
function merge<V extends object>(fresh: V, values: V, keep: (key: keyof V) => boolean): V {
  const merged = { ...fresh };
  for (const key of Object.keys(values) as (keyof V)[]) {
    if (keep(key)) merged[key] = values[key];
  }
  return merged;
}

const changedIn = <V extends object>(form: State<V>) => (key: keyof V) => !same(form.values[key], form.base[key]);

/**
 * Formularwerte, die vom Server kommen. Neue Serverdaten ersetzen alle Felder, die
 * hier niemand geändert hat; eigene Eingaben überschreibt eine Aktualisierung nie.
 * Jedes Feld zählt dabei für sich: Was nur zusammen gilt, gehört in ein gemeinsames Feld.
 *
 * `read` übersetzt die Serverdaten in Formularwerte und liefert für null die
 * Startwerte. Speichern geht so, damit ein alter Tab keine fremden Änderungen zurücksetzt:
 *
 *   const values = form.merged(await fresh()); // fresh aus useApiData
 *   await api.post(pfad, values);
 *   form.saved(values);
 */
export function useServerForm<D, V extends object>(data: D | null, read: (data: D | null) => V) {
  const [form, setForm] = useState(() => {
    const values = read(data);
    return { values, base: values, source: data };
  });

  if (data && data !== form.source) {
    const fresh = read(data);
    // Was inzwischen genau so auf dem Server steht, ist gespeichert. Jede andere Eingabe zählt weiter
    // ab dem Stand, auf dem sie beruht: Wer sie zurücknimmt, hat nichts geändert.
    const open = (key: keyof V) => changedIn(form)(key) && !same(form.values[key], fresh[key]);
    setForm({ values: merge(fresh, form.values, open), base: merge(fresh, form.base, open), source: data });
  }

  return {
    values: form.values,
    dirty: !same(form.values, form.base),
    set: (changes: Partial<V> | ((values: V) => Partial<V>)) =>
      setForm((f) => ({
        ...f,
        values: { ...f.values, ...(typeof changes === "function" ? changes(f.values) : changes) },
      })),
    /** Die Werte zum Abschicken: eigene Änderungen, alles andere aus den frischen Serverdaten. */
    merged: (fresh: D) => merge(read(fresh), form.values, changedIn(form)),
    /**
     * Nach dem Speichern mit den abgeschickten Werten aufrufen. Was beim Abschicken oder
     * seitdem geändert wurde, bleibt stehen. `form` ist hier noch der Stand beim Abschicken.
     */
    saved: (sent: V) =>
      setForm((f) => ({
        ...f,
        values: merge(sent, f.values, (key) => changedIn(form)(key) || changedIn(f)(key)),
        base: sent,
      })),
  };
}

/** Die ID, falls es sie in der Liste noch gibt, sonst "". Gelöschte Channels blieben sonst unsichtbar im Formular. */
export const knownId = (list: { id: string }[] | undefined, id: string | null | undefined) =>
  (id && list?.some((item) => item.id === id) && id) || "";

// Bei Auswahllisten zählt die Reihenfolge nicht. Sortiert gilt An- und wieder Abhaken nicht als Änderung.
export const sortedIds = (ids: string[] | undefined) => [...(ids ?? [])].sort();
export const toggled = (ids: string[], id: string) =>
  ids.includes(id) ? ids.filter((x) => x !== id) : sortedIds([...ids, id]);
