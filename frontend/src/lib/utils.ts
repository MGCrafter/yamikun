import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** Dateitypen, die der Server annimmt. Für das Auswahlfenster des Browsers. */
export const IMAGE_ACCEPT = "image/png,image/jpeg,image/gif,image/webp";

/** Gleiche Prüfung wie auf dem Server: Es zählt die Dateiendung. */
export const isAllowedImage = (file: File) => /\.(png|jpe?g|gif|webp)$/i.test(file.name);

/** Tausender mit schmalem Leerzeichen — wie im alten Panel. */
export function fmtNum(n: number): string {
  return n.toLocaleString("de-DE").replace(/\./g, " ");
}
