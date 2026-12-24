// Zerlegt Text in Discord-Markdown-Abschnitte und normalen Text (für die Vorschau).
// Die Reihenfolge zählt: Code und Links zuerst, damit ihr Inhalt unangetastet bleibt.
const TOKEN_RE = new RegExp(
  [
    /```(?:[^`]|`(?!``))+```/,
    /`[^`\n]+`/,
    /\[[^\]\n]+\]\(https?:\/\/[^\s)]+\)/,
    /<a?:\w+:\d+>/,
    /https?:\/\/[^\s<>]*[^\s<>.,:;!?"')\]*_~|]/,
    /\|\|[^]+?\|\|/,
    // Kursiv zuerst, es darf Fettes enthalten: ***beides***, *kursiv **und fett***.
    /\*(?!\s)(?:\*\*[^*]+\*\*|[^*])*?(?:\*\*[^*]+\*\*|[^*\s])\*(?!\*)/,
    /\*\*[^]+?\*\*(?!\*)/,
    /__[^]+?__(?!_)/,
    /~~[^]+?~~/,
    /_[^_]+_/,
  ].map((r) => r.source).join("|"),
  "g",
);

export type MarkdownPart = { text: string; token: boolean };

export function splitMarkdown(text: string): MarkdownPart[] {
  const parts: MarkdownPart[] = [];
  let done = 0;
  const plain = (end: number) => {
    if (end > done) parts.push({ text: text.slice(done, end), token: false });
  };
  TOKEN_RE.lastIndex = 0;
  for (let m = TOKEN_RE.exec(text); m; m = TOKEN_RE.exec(text)) {
    const end = m.index + m[0].length;
    // Wie bei Discord: Einzelne Unterstriche mitten im Wort (datei_name_neu) sind kein Kursiv.
    const italic = m[0][0] === "_" && m[0][1] !== "_";
    if (italic && (/\w/.test(text[m.index - 1] ?? "") || /\w/.test(text[end] ?? ""))) {
      TOKEN_RE.lastIndex = m.index + 1;
      continue;
    }
    plain(m.index);
    parts.push({ text: m[0], token: true });
    done = end;
  }
  plain(text.length);
  return parts;
}
