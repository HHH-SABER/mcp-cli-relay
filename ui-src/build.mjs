import { build } from "esbuild";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const cssPath = resolve(here, "src", "styles.css");
const entryPath = resolve(here, "src", "main.ts");
const outPath = resolve(here, "..", "src", "local_cli_bridge", "ui", "dashboard.html");

const result = await build({
  entryPoints: [entryPath],
  bundle: true,
  format: "esm",
  minify: true,
  write: false,
  target: ["es2020"],
});

const jsCode = result.outputFiles[0].text.replace(/<\/script/gi, "<\\/script");
const cssCode = readFileSync(cssPath, "utf-8").replace(/<\/style/gi, "<\\/style");

const html = `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>多模型控制台 · mcp-cli-relay</title>
  <style>${cssCode}</style>
</head>
<body>
  <div id="app" class="shell">
    <div class="loading-box">正在连接 MCP 宿主上下文…</div>
  </div>
  <script type="module">${jsCode}</script>
</body>
</html>
`;

mkdirSync(dirname(outPath), { recursive: true });
writeFileSync(outPath, html, "utf-8");

const bytes = Buffer.byteLength(html, "utf-8");
const kb = (bytes / 1024).toFixed(1);
console.log(`Built ${outPath} (${kb} KiB / ${bytes} bytes)`);
if (bytes > 9.5 * 1024 * 1024) {
  throw new Error(`Bundled HTML too large: ${bytes} bytes`);
}
