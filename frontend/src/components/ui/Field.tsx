import { cloneElement, isValidElement, useId, type ReactElement, type ReactNode } from "react";

// Einheitlicher Formular-Feld-Wrapper: Label, optionaler Pflicht-Stern (*),
// Inline-Fehlermeldung (rot, role="alert") und optionaler Hinweistext.
// Das eigentliche Eingabe-Element (input/select/textarea) kommt als children und wird
// mit Label, Fehler und Hinweis verknüpft: Ein Klick aufs Label setzt den Cursor ins Feld.
const NATIVE = ["input", "select", "textarea"];

export function Field({
  label,
  required,
  error,
  hint,
  htmlFor,
  className,
  children,
}: {
  label?: string;
  required?: boolean;
  error?: string;
  hint?: ReactNode;
  htmlFor?: string;
  className?: string;
  children: ReactNode;
}) {
  const auto = useId();
  const native = isValidElement(children) && NATIVE.includes(children.type as string);
  const input = native ? (children as ReactElement).props : {};
  const id = htmlFor ?? input.id ?? (native ? auto : undefined);
  const noteId = error || hint ? `${auto}-note` : undefined;
  return (
    <div className={`fieldwrap ${error ? "has-error" : ""} ${className ?? ""}`}>
      {label && (
        <label className="label" htmlFor={id}>
          {label}
          {required && (
            <span className="req" aria-hidden="true">
              *
            </span>
          )}
        </label>
      )}
      {native
        ? cloneElement(children as ReactElement, {
            id: input.id ?? id,
            "aria-describedby": input["aria-describedby"] ?? noteId,
            "aria-invalid": input["aria-invalid"] ?? (error ? true : undefined),
          })
        : children}
      {error ? (
        <p id={noteId} className="field-error" role="alert">
          {error}
        </p>
      ) : hint ? (
        <p id={noteId} className="field-hint">{hint}</p>
      ) : null}
    </div>
  );
}
