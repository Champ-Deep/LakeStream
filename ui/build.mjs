// Builds every file the web screens load into src/static/vendor, so that no
// page asks another company's server for anything. Run `npm ci && npm run build`
// here after changing a template, app.js or a version in package.json, and commit
// the result: the Docker image has no Node.
import { execFileSync } from "node:child_process";
import { copyFileSync, mkdirSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import * as lucide from "lucide";

const here = dirname(fileURLToPath(import.meta.url));
const src = join(here, "..", "src");
const out = join(src, "static", "vendor");
const module = (path) => join(here, "node_modules", path);
mkdirSync(out, { recursive: true });

for (const [from, to] of [
  ["htmx.org/dist/htmx.min.js", "htmx.min.js"],
  ["alpinejs/dist/cdn.min.js", "alpine.min.js"],
  ["@alpinejs/collapse/dist/cdn.min.js", "alpine-collapse.min.js"],
  ["cytoscape/dist/cytoscape.min.js", "cytoscape.min.js"],
  ["@fontsource-variable/montserrat/files/montserrat-latin-wght-normal.woff2", "montserrat.woff2"],
  ["@fontsource-variable/montserrat/files/montserrat-latin-ext-wght-normal.woff2", "montserrat-ext.woff2"],
  ["@fontsource-variable/jetbrains-mono/files/jetbrains-mono-latin-wght-normal.woff2", "jetbrains-mono.woff2"],
]) copyFileSync(module(from), join(out, to));

execFileSync(module(".bin/tailwindcss"), [
  "-c", join(here, "tailwind.config.cjs"), "-i", join(here, "tailwind.css"),
  "-o", join(out, "tailwind.css"), "--minify",
], { cwd: here, stdio: "inherit" });

// Only the icons the screens name. A name with no picture stops the build.
const files = (dir) => readdirSync(dir, { withFileTypes: true }).flatMap((entry) =>
  entry.isDirectory() ? files(join(dir, entry.name)) : [join(dir, entry.name)]);
const names = new Set();
for (const file of [...files(join(src, "templates", "web")), join(src, "static", "js", "app.js")]) {
  const text = readFileSync(file, "utf8");
  for (const [, value] of text.matchAll(/data-lucide(?:="|', ')([^"\n]*?)["')]/g)) {
    // A template can choose between two names: {{ 'user-x' if ... else 'user-check' }}
    const quoted = [...value.matchAll(/'([a-z0-9-]+)'/g)].map((match) => match[1]);
    for (const name of value.includes("{{") ? quoted : [value]) names.add(name);
  }
}
const pascal = (name) => name.split("-").map((part) => part[0].toUpperCase() + part.slice(1)).join("");
const attributes = (attrs) => Object.entries(attrs).map(([key, value]) => ` ${key}="${value}"`).join("");
const icons = {};
for (const name of [...names].sort()) {
  const icon = lucide[pascal(name)];
  if (!icon) throw new Error(`No icon called ${name}`);
  icons[name] = icon[2].map(([tag, attrs]) => `<${tag}${attributes(attrs)}/>`).join("");
}
writeFileSync(join(out, "icons.js"), `/* Icons from Lucide (ISC). Built by ui/build.mjs. */
window.lucide = {
  icons: ${JSON.stringify(icons)},
  createIcons() {
    for (const place of document.querySelectorAll("[data-lucide]")) {
      const name = place.dataset.lucide;
      const picture = this.icons[name];
      if (!picture || place.dataset.drawn === name) continue;
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      for (const { name, value } of place.attributes) svg.setAttribute(name, value);
      for (const [name, value] of Object.entries({
        viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": "2",
        "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true",
      })) svg.setAttribute(name, value);
      svg.dataset.drawn = name;
      svg.innerHTML = picture;
      place.replaceWith(svg);
    }
  },
};
// Alpine and htmx add parts of a page later, with icons in them.
new MutationObserver((changes) => {
  if (changes.some((change) => change.addedNodes.length)) window.lucide.createIcons();
}).observe(document.documentElement, { childList: true, subtree: true });
`);
console.log(`${Object.keys(icons).length} icons`);
