import { copyFileSync, mkdirSync } from "node:fs";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, type Plugin } from "vite";

// Adresy sekcji i strony demo: StaticFiles(html=True) podaje <katalog>/index.html przy wejsciu wprost.
const ADRESY = ["projekty", "skille", "builder", "runy", "statystyki", "ustawienia", "demo"];

const kopieIndexu: Plugin = {
  name: "kopie-indexu",
  writeBundle({ dir }) {
    for (const adres of ADRESY) {
      mkdirSync(`${dir}/${adres}`, { recursive: true });
      copyFileSync(`${dir}/index.html`, `${dir}/${adres}/index.html`);
    }
  },
};

export default defineConfig({
  plugins: [react(), tailwindcss(), kopieIndexu],
  // Frontend buduje sie do katalogu statycznego pakietu Pythona:
  // jeden port, bez CORS (BRO-76).
  build: { outDir: "../src/cockpit/static", emptyOutDir: true },
  server: { proxy: { "/api": "http://127.0.0.1:8765" } },
});
