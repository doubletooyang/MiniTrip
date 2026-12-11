import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const outDir = path.resolve(__dirname, "..", "backend", "app", "mcp_app_dist");
const outPath = path.join(outDir, "app.html");

const result = await esbuild.build({
  entryPoints: [path.join(__dirname, "src", "app.ts")],
  bundle: true,
  minify: true,
  format: "iife",
  platform: "browser",
  target: ["es2020"],
  write: false,
});

const jsBundle = result.outputFiles[0].text;
const cssRaw = fs.readFileSync(path.join(__dirname, "src", "styles.css"), "utf-8");
const cssMin = (await esbuild.transform(cssRaw, { loader: "css", minify: true })).code;
const template = fs.readFileSync(path.join(__dirname, "src", "template.html"), "utf-8");

// Prevent accidental </script> termination inside bundled strings
const safeJs = jsBundle.replace(/<\/script>/gi, "<\\/script>");
const html = template
  .replace("/*__MINITRIP_CSS__*/", () => cssMin.trim())
  .replace("/*__MINITRIP_JS__*/", () => safeJs);

fs.mkdirSync(outDir, { recursive: true });
fs.writeFileSync(outPath, html, "utf-8");

const bytes = Buffer.byteLength(html, "utf-8");
console.log(`Built self-contained MCP App: ${outPath} (${(bytes / 1024).toFixed(1)} KB)`);
