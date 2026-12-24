// Für Klassen mit Deckkraft wie bg-danger/10: Aus einem nackten var(...) kann
// Tailwind keine halbtransparente Farbe bauen und lässt solche Klassen stumm weg.
const alpha = (color) => `color-mix(in srgb, ${color} calc(<alpha-value> * 100%), transparent)`;

/** @type {import('tailwindcss').Config} */
export default {
  darkMode: ["selector", '[data-theme="dark"]'],
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        // Alle Farben hängen an CSS-Custom-Properties (siehe index.css) — so
        // greift der Dark/Light-Wechsel automatisch in jeder Utility-Klasse.
        bg: alpha("var(--bg)"),
        bg2: alpha("var(--inset)"),
        "bg-glow": alpha("var(--bg-glow)"),
        surface: alpha("var(--surface)"),
        "surface-2": alpha("var(--surface-2)"),
        "surface-3": alpha("var(--surface-3)"),
        inset: alpha("var(--inset)"),
        // Aliase auf das alte Namensschema, damit bestehende Klassen weiterleben.
        panel: alpha("var(--surface)"),
        panel2: alpha("var(--surface-2)"),
        line: alpha("var(--border)"),
        line2: alpha("var(--border-strong)"),
        txt: alpha("var(--text)"),
        muted: alpha("var(--muted)"),
        faint: alpha("var(--faint)"),
        border: alpha("var(--border)"),
        "border-strong": alpha("var(--border-strong)"),
        accent: alpha("var(--accent)"),
        "accent-soft": alpha("var(--accent-soft)"),
        // Akzentfläche, auf der Text in accent-ink steht.
        "accent-fill": alpha("var(--accent-fill)"),
        "accent-ink": alpha("var(--accent-ink)"),
        success: alpha("var(--success)"),
        warning: alpha("var(--warning)"),
        // Rarity-Palette.
        common: alpha("var(--r-common)"),
        uncommon: alpha("var(--r-uncommon)"),
        rare: alpha("var(--r-rare)"),
        epic: alpha("var(--r-epic)"),
        legendary: alpha("var(--r-legendary)"),
        mythic: alpha("var(--r-mythic)"),
        danger: alpha("var(--danger)"),
        // violet = epic-Akzent (lila). Numerische Stufen für Alt-Referenzen.
        violet: {
          DEFAULT: alpha("var(--r-epic)"),
          100: alpha("color-mix(in oklab, var(--r-epic) 22%, var(--text))"),
          200: alpha("color-mix(in oklab, var(--r-epic) 40%, var(--text))"),
          400: alpha("color-mix(in oklab, var(--r-epic) 70%, var(--text))"),
          500: alpha("color-mix(in oklab, var(--r-epic) 85%, transparent)"),
          600: alpha("var(--r-epic)"),
        },
      },
      // Als Text braucht der Akzent in beiden Themes einen anderen Ton, um lesbar zu sein.
      textColor: { accent: alpha("var(--accent-text)") },
      // Rahmen ohne eigene Farbe wären sonst in beiden Themes hellgrau.
      borderColor: { DEFAULT: "var(--border)" },
      fontFamily: {
        sans: ['"Hanken Grotesk"', "system-ui", "sans-serif"],
        display: ['"Space Grotesk"', '"Hanken Grotesk"', "sans-serif"],
        mono: ['"JetBrains Mono"', "monospace"],
      },
      borderRadius: {
        sm: "var(--r-sm)",
        md: "var(--r-md)",
        lg: "var(--r-lg)",
        xl: "var(--r-md)",
        "2xl": "var(--r-md)",
        "3xl": "var(--r-lg)",
      },
      boxShadow: {
        glow: "var(--shadow)",
        "glow-lime": "0 0 24px color-mix(in oklab, var(--accent) 32%, transparent)",
        "glow-violet": "0 0 28px color-mix(in oklab, var(--r-epic) 32%, transparent)",
        "inset-soft": "inset 0 1px 0 rgba(255,255,255,0.04)",
      },
      transitionTimingFunction: {
        smooth: "cubic-bezier(.22,.61,.36,1)",
      },
      keyframes: {
        aurora: {
          "0%": { backgroundPosition: "50% 50%, 50% 50%" },
          "100%": { backgroundPosition: "350% 50%, 350% 50%" },
        },
        rise: {
          from: { opacity: "0", transform: "translateY(16px)" },
          to: { opacity: "1", transform: "none" },
        },
        "spin-slow": {
          to: { transform: "rotate(360deg)" },
        },
        "xp-shine": {
          "0%": { transform: "translateX(-100%)" },
          "60%,100%": { transform: "translateX(220%)" },
        },
        "toast-in": {
          from: { opacity: "0", transform: "translateY(14px) scale(.96)" },
          to: { opacity: "1", transform: "none" },
        },
      },
      animation: {
        aurora: "aurora 60s linear infinite",
        rise: "rise 0.5s cubic-bezier(.22,.61,.36,1) both",
        "spin-slow": "spin-slow 1s linear infinite",
        "xp-shine": "xp-shine 2.4s ease-in-out infinite",
        "toast-in": "toast-in 0.35s cubic-bezier(.22,.61,.36,1)",
      },
    },
  },
  plugins: [],
};
