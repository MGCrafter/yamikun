import { useState } from "react";
import { useDropzone } from "react-dropzone";
import { UPLOAD_ERRORS } from "../../lib/api";
import { IMAGE_ACCEPT, isAllowedImage } from "../../lib/utils";
import { Icon } from "../Icon";
import { useToast } from "./Toast";

// Schlichte Artwork-Dropzone im Panel-Design. Liefert die zuletzt gewählte Datei
// über onChange (gleiche API wie zuvor). Per `key`-Remount lässt sie sich leeren.
export const FileUpload = ({ disabled, onChange }: { disabled?: boolean; onChange?: (files: File[]) => void }) => {
  const { push } = useToast();
  const [file, setFile] = useState<File | null>(null);

  const take = (files: File[]) => {
    const f = files[files.length - 1];
    // Hier statt über useDropzone: Sonst öffnet der Browser ein abgelegtes Bild anstelle der Seite.
    if (disabled || !f) return;
    if (!isAllowedImage(f)) return void push("err", UPLOAD_ERRORS.type);
    setFile(f);
    onChange?.([f]);
  };

  // Klick und Tastatur übernimmt das Label mit seinem Datei-Feld.
  const { getRootProps, isDragActive } = useDropzone({
    multiple: false,
    noClick: true,
    noKeyboard: true,
    onDrop: (accepted, rejected) => take([...accepted, ...rejected.map((r) => r.file)]),
  });

  return (
    <label
      {...getRootProps()}
      role={undefined}
      className={`dropzone relative ${disabled ? "cursor-progress" : "cursor-pointer"} ${isDragActive && !disabled ? "drag" : ""} ${file ? "has-file" : ""}`}
    >
      <input
        type="file"
        accept={IMAGE_ACCEPT}
        disabled={disabled}
        className="sr-only"
        onChange={(e) => {
          const files = Array.from(e.target.files || []);
          e.target.value = ""; // dieselbe Datei erneut wählbar machen
          take(files);
        }}
      />
      <div>
        <div className="dz-icon">
          <Icon name="upload" size={22} />
        </div>
        {file ? (
          <>
            <div className="font-bold [overflow-wrap:anywhere]">{file.name}</div>
            <div className="mt-1 text-[13.5px] text-faint">
              {(file.size / (1024 * 1024)).toFixed(2)} MB · zum Ersetzen klicken
            </div>
          </>
        ) : (
          <>
            <div className="font-bold">Artwork hochladen</div>
            <div className="mt-1 text-[13.5px] text-faint">Bild hierher ziehen oder klicken</div>
          </>
        )}
      </div>
    </label>
  );
};
