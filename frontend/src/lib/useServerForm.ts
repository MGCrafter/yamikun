import { useState } from "react";

const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

/**
 * Formularwerte, die vom Server kommen. Neue Serverdaten werden nur übernommen,
 * solange nichts geändert wurde; Eingaben überschreibt eine Aktualisierung nie.
 *
 * `read` übersetzt die Serverdaten in Formularwerte und liefert für null die
 * Startwerte. Nach dem Speichern `saved()` mit den abgeschickten Werten aufrufen.
 */
export function useServerForm<D, V extends object>(data: D | null, read: (data: D | null) => V) {
  const [form, setForm] = useState(() => {
    const values = read(data);
    return { values, base: values, source: data };
  });
  const dirty = !same(form.values, form.base);

  if (data && data !== form.source && !dirty) {
    const values = read(data);
    setForm({ values, base: values, source: data });
  }

  return {
    values: form.values,
    dirty,
    set: (changes: Partial<V> | ((values: V) => Partial<V>)) =>
      setForm((f) => ({
        ...f,
        values: { ...f.values, ...(typeof changes === "function" ? changes(f.values) : changes) },
      })),
    saved: (values: V) => setForm((f) => ({ ...f, base: values, source: data })),
  };
}

/** Die ID, falls es sie in der Liste noch gibt, sonst "". Gelöschte Channels blieben sonst unsichtbar im Formular. */
export const knownId = (list: { id: string }[] | undefined, id: string | null | undefined) =>
  (id && list?.some((item) => item.id === id) && id) || "";
