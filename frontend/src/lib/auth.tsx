import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { api, setCsrf, type Me } from "./api";

// `error`: Die Abfrage selbst ist gescheitert (z. B. 429 oder kein Netz). Das ist
// etwas anderes als "nicht angemeldet".
type AuthState = { me: Me | null; loading: boolean; error: unknown; reload: () => void };
const AuthContext = createContext<AuthState>({ me: null, loading: true, error: null, reload: () => {} });

export function AuthProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<Me | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);

  const reload = () => {
    setLoading(true);
    setError(null);
    api
      .get("/api/me")
      .then((data: Me) => {
        setMe(data);
        if (data.csrf) setCsrf(data.csrf);
      })
      .catch(setError)
      .finally(() => setLoading(false));
  };

  useEffect(reload, []);

  return <AuthContext.Provider value={{ me, loading, error, reload }}>{children}</AuthContext.Provider>;
}

export const useAuth = () => useContext(AuthContext);
