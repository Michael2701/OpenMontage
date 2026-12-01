// i18n parity check: node scripts/check-i18n.mjs  (also: npm run check:i18n; wired into `npm run build`)
// Fails when
//   1. src/i18n/en.ts and src/i18n/ru.ts define different key sets (or duplicate keys),
//   2. a .ts/.tsx file outside src/i18n (or index.html) contains Cyrillic text,
//   3. a static t("key") call uses a key missing from en.ts.
import { readFileSync, readdirSync, statSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const src = join(root, "src");
const problems = [];

const keysOf = (file) => {
  const keys = [];
  for (const line of readFileSync(file, "utf8").split("\n")) {
    const m = line.match(/^\s*"([^"]+)"\s*:/);
    if (m) keys.push(m[1]);
  }
  return keys;
};
const dupes = (keys) => keys.filter((k, i) => keys.indexOf(k) !== i);

const en = keysOf(join(src, "i18n", "en.ts"));
const ru = keysOf(join(src, "i18n", "ru.ts"));
const enSet = new Set(en), ruSet = new Set(ru);
for (const k of dupes(en)) problems.push(`duplicate key in en.ts: ${k}`);
for (const k of dupes(ru)) problems.push(`duplicate key in ru.ts: ${k}`);
for (const k of en) if (!ruSet.has(k)) problems.push(`key missing in ru.ts: ${k}`);
for (const k of ru) if (!enSet.has(k)) problems.push(`key missing in en.ts: ${k}`);

const walk = (dir) => readdirSync(dir).flatMap((n) => {
  const p = join(dir, n);
  return statSync(p).isDirectory() ? walk(p) : [p];
});
const cyr = /[Ѐ-ӿ]/;
const files = [...walk(src).filter((f) => /\.tsx?$/.test(f) && !f.startsWith(join(src, "i18n") + "/")), join(root, "index.html")];
for (const f of files) {
  readFileSync(f, "utf8").split("\n").forEach((line, i) => {
    if (cyr.test(line)) problems.push(`Cyrillic outside i18n: ${relative(root, f)}:${i + 1}: ${line.trim().slice(0, 80)}`);
  });
  if (f.endsWith(".ts") || f.endsWith(".tsx")) {
    for (const m of readFileSync(f, "utf8").matchAll(/\bt\(\s*"([^"]+)"/g)) {
      if (!enSet.has(m[1])) problems.push(`unknown i18n key ${m[1]} in ${relative(root, f)}`);
    }
  }
}

if (problems.length) {
  console.error(problems.join("\n"));
  console.error(`\ni18n check FAILED (${problems.length} problem(s))`);
  process.exit(1);
}
console.log(`i18n check OK: ${en.length} keys in en and ru, no Cyrillic outside src/i18n (${files.length} files scanned)`);
