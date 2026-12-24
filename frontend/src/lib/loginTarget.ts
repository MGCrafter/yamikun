const KEY = "yami-login-target";

/** Manche Browser sperren den Tab-Speicher komplett. Dann bleibt es bei der Startseite. */
function attempt<T>(use: () => T): T | null {
  try {
    return use();
  } catch {
    return null;
  }
}

/** Seite, zu der es nach dem Discord-Login zurückgeht. Gilt nur für diesen Tab. */
export const loginTarget = {
  get: () => attempt(() => sessionStorage.getItem(KEY)),
  set: (path: string) => void attempt(() => sessionStorage.setItem(KEY, path)),
  clear: () => void attempt(() => sessionStorage.removeItem(KEY)),
};
