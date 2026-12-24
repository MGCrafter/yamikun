import { useEffect } from "react";
import { useBlocker } from "react-router-dom";

/**
 * Fragt nach, bevor ungespeicherte Eingaben verloren gehen: beim Wechsel auf eine
 * andere Seite des Panels, beim Neuladen und beim Schließen. Je Seite nur einmal
 * aufrufen; der Router kann immer nur eine Sperre auswerten.
 */
export function useUnsavedWarning(dirty: boolean) {
  const blocker = useBlocker(
    ({ currentLocation, nextLocation }) => dirty && currentLocation.pathname !== nextLocation.pathname,
  );

  useEffect(() => {
    if (blocker.state !== "blocked") return;
    if (confirm("Du hast ungespeicherte Änderungen. Seite trotzdem verlassen?")) blocker.proceed();
    else blocker.reset();
  }, [blocker]);

  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);
}
