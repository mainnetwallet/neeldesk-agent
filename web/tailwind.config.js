/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        bg: "var(--bg)", panel: "var(--panel)", panel2: "var(--panel2)", line: "var(--line)",
        ink: "var(--text)", dim: "var(--dim)", accent: "var(--accent)", up: "var(--up)", down: "var(--down)",
        warn: "var(--warn)", live: "var(--live)",
      },
      fontFamily: {
        mono: ['"JetBrains Mono"', "ui-monospace", "Consolas", "monospace"],
        sans: ["Inter", "system-ui", "Segoe UI", "sans-serif"],
      },
      fontSize: { xs: ["11px", "14px"], sm: ["12px", "16px"], base: ["13px", "18px"] },
    },
  },
  plugins: [],
};
