import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { AnimatePresence, motion } from "motion/react";
import { Icon } from "../Icon";

type ToastKind = "ok" | "err" | "loading";
type Toast = { id: number; kind: ToastKind; text: string };
type Ctx = {
  /** Zeigt einen Toast und gibt seine id zurück. "loading" bleibt bis zum update() stehen. */
  push: (kind: ToastKind, text: string) => number;
  /** Wandelt einen bestehenden Toast um (z.B. loading → ok/err). */
  update: (id: number, kind: ToastKind, text: string) => void;
};
const ToastContext = createContext<Ctx>({ push: () => 0, update: () => {} });

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);

  // loading-Toasts laufen nicht automatisch ab — sie warten auf update().
  const autoDismiss = useCallback((id: number, kind: ToastKind) => {
    if (kind === "loading") return;
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), 3800);
  }, []);

  const push = useCallback((kind: ToastKind, text: string) => {
    const id = Date.now() + Math.random();
    setToasts((t) => [...t, { id, kind, text }]);
    autoDismiss(id, kind);
    return id;
  }, [autoDismiss]);

  const update = useCallback((id: number, kind: ToastKind, text: string) => {
    setToasts((t) => t.map((x) => (x.id === id ? { ...x, kind, text } : x)));
    autoDismiss(id, kind);
  }, [autoDismiss]);

  // Gleichbleibender Wert: Sonst zeichnet jede Meldung alle Seiten neu.
  const value = useMemo(() => ({ push, update }), [push, update]);

  return (
    <ToastContext.Provider value={value}>
      {children}
      {/* Über den Album-Dialogen (z-index 100), sonst bleiben Fehler dort unsichtbar. */}
      <div
        aria-live="polite"
        className="pointer-events-none fixed inset-x-5 bottom-5 z-[110] flex flex-col items-end gap-2.5"
      >
        <AnimatePresence>
          {toasts.map((t) => (
            <motion.div
              key={t.id}
              role={t.kind === "err" ? "alert" : undefined}
              initial={{ opacity: 0, x: 40, scale: 0.95 }}
              animate={{ opacity: 1, x: 0, scale: 1 }}
              exit={{ opacity: 0, x: 40, scale: 0.95 }}
              transition={{ type: "spring", stiffness: 360, damping: 26 }}
              className={`pointer-events-auto flex max-w-full items-center gap-2.5 rounded-xl border bg-surface px-4 py-3 text-sm font-medium text-txt shadow-glow sm:max-w-lg ${
                t.kind === "ok" ? "border-accent" : t.kind === "err" ? "border-danger" : "border-border-strong"
              }`}
            >
              <Icon
                name={t.kind === "ok" ? "check" : t.kind === "err" ? "alert" : "loader"}
                size={17}
                className={`flex-none ${
                  t.kind === "ok" ? "text-accent" : t.kind === "err" ? "text-danger" : "animate-spin text-muted"
                }`}
              />
              <span className="min-w-0 [overflow-wrap:anywhere]">{t.text}</span>
            </motion.div>
          ))}
        </AnimatePresence>
      </div>
    </ToastContext.Provider>
  );
}

export const useToast = () => useContext(ToastContext);
