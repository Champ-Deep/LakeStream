module.exports = {
  content: ["../src/templates/web/**/*.html", "../src/static/js/{app,collect}.js", "../src/api/routes/web/*.py"],
  darkMode: "class",
  theme: {
    extend: {
      colors: {
        navy: { DEFAULT: "#011A6B", light: "#1a3a8f", dark: "#000d3d" },
        brand: { yellow: "#FFB703", red: "#E8033A", purple: "#6D08BE" },
        charcoal: "#011A6B",
        accent: { DEFAULT: "#E8033A", dark: "#c20230", light: "#fef2f2" },
        slate: {
          DEFAULT: "#566378", 50: "#F8FAFC", 100: "#F1F5F9", 200: "#E2E8F0",
          // 400 is used for small text, so it is dark enough to read on white.
          300: "#CBD5E1", 400: "#64748B", 500: "#566378", 600: "#475569",
        },
        success: "#22C55E",
        warning: "#F59E0B",
        error: "#EF4444",
        running: "#3B82F6",
      },
      fontFamily: {
        sans: ["Montserrat", "system-ui", "-apple-system", "sans-serif"],
        mono: ["JetBrains Mono", "monospace"],
      },
      spacing: { 18: "4.5rem", 22: "5.5rem" },
    },
  },
};
