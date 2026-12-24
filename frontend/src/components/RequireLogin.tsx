import { useEffect } from "react";
import { Navigate, Outlet, useLocation } from "react-router-dom";
import { useAuth } from "../lib/auth";
import { loginTarget } from "../lib/loginTarget";
import { LoadState } from "./LoadState";

const START = "/app"; // Hier landet jeder nach dem Discord-Login.

/**
 * Rahmen für alle Seiten, die einen Discord-Login brauchen. Wer über einen direkten
 * Link kommt und sich erst anmelden muss, landet danach auf der verlinkten Seite.
 */
export function RequireLogin() {
  const { me, loading, error, reload } = useAuth();
  const { pathname, search } = useLocation();
  const waiting = loading || !!error;
  const loggedIn = !!me?.authenticated;

  useEffect(() => {
    if (waiting) return;
    if (pathname === START) return;
    if (loggedIn) loginTarget.clear(); // angekommen
    else loginTarget.set(pathname + search);
  }, [waiting, loggedIn, pathname, search]);

  if (waiting) return <LoadState error={error} onRetry={reload} />;
  if (!loggedIn) return <Navigate to="/" replace />;
  const wanted = pathname === START ? loginTarget.get() : null;
  if (wanted) return <Navigate to={wanted} replace />;
  return <Outlet />;
}
