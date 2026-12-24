import { Navigate, Outlet } from "react-router-dom";
import { useAuth } from "../lib/auth";
import { LoadState } from "./LoadState";

/** Rahmen für alle Seiten, die einen Discord-Login brauchen. */
export function RequireLogin() {
  const { me, loading, error, reload } = useAuth();
  if (loading || error) return <LoadState error={error} onRetry={reload} />;
  if (!me?.authenticated) return <Navigate to="/" replace />;
  return <Outlet />;
}
