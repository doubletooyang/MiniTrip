import { createHash } from "node:crypto";
import { readdirSync, readFileSync, statSync, writeFileSync, existsSync } from "node:fs";
import { join, relative } from "node:path";

const OUT_DIR = join(process.cwd(), "out");

function walkFiles(dir, baseDir = dir) {
  const results = [];
  if (!existsSync(dir)) return results;
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    const st = statSync(full);
    if (st.isDirectory()) {
      results.push(...walkFiles(full, baseDir));
    } else if (st.isFile()) {
      results.push(relative(baseDir, full).replace(/\\/g, "/"));
    }
  }
  return results;
}

if (!existsSync(OUT_DIR)) {
  console.error("[precache] Missing frontend/out directory. Run `next build` first.");
  process.exit(1);
}

const staticDir = join(OUT_DIR, "_next", "static");
const staticFiles = walkFiles(staticDir, OUT_DIR).filter(
  (rel) => !rel.endsWith(".map") && !rel.endsWith(".txt")
);

const shellCandidates = [
  "index.html",
  "manifest.json",
  "icon.svg",
  "apple-touch-icon.png",
  "icon-192.png",
  "icon-512.png",
].filter((rel) => existsSync(join(OUT_DIR, rel)));

const assets = Array.from(
  new Set([
    "./",
    ...shellCandidates.map((p) => `./${p}`),
    ...staticFiles.map((p) => `./${p}`),
  ])
).sort();

const hash = createHash("sha256");
for (const rel of assets) {
  hash.update(rel);
  const diskPath = rel === "./" ? join(OUT_DIR, "index.html") : join(OUT_DIR, rel.slice(2));
  if (existsSync(diskPath) && statSync(diskPath).isFile()) {
    hash.update(String(statSync(diskPath).size));
  }
}
const buildDigest = hash.digest("hex").slice(0, 10);
const cacheName = `minitrip-pwa-v14-${buildDigest}`;

const manifestPath = join(OUT_DIR, "precache-manifest.json");
writeFileSync(
  manifestPath,
  JSON.stringify({ cacheName, assets }, null, 2) + "\n",
  "utf-8"
);

const swPath = join(OUT_DIR, "sw.js");
if (existsSync(swPath)) {
  const rawSw = readFileSync(swPath, "utf-8");
  const patched = rawSw
    .replace(
      /const CACHE_NAME = "minitrip-pwa-[^"]*";/,
      `const CACHE_NAME = ${JSON.stringify(cacheName)};`
    )
    .replace(
      /const PRECACHE_ASSETS = \[[\s\S]*?\];/,
      `const PRECACHE_ASSETS = ${JSON.stringify(assets, null, 2)};`
    );
  writeFileSync(swPath, patched, "utf-8");
}

console.log(
  `[precache] Generated ${cacheName} with ${assets.length} offline assets (including ${staticFiles.length} _next/static chunks).`
);
