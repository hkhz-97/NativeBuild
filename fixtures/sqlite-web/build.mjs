import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { copyFileSync, mkdirSync, readFileSync, readdirSync, unlinkSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { build } from "esbuild";

process.chdir(import.meta.dirname);
const { outputFiles } = await build({
  entryPoints: ["shelf.js"],
  bundle: true,
  minify: true,
  write: false,
});
const script = outputFiles[0].contents;
const hash = bytes => createHash("sha256").update(bytes).digest("hex").slice(0, 12);
const bundle = `/assets/shelf.${hash(script)}.js`;
const page = readFileSync("index.html", "utf8").replace("{{bundle}}", bundle);
mkdirSync("dist/assets", { recursive: true });
writeFileSync("dist" + bundle, script);
copyFileSync("cover.svg", "dist/cover.svg");
writeFileSync("dist/index.html", page);
for (const name of readdirSync("dist/assets")) {
  if (/^shelf\.[a-f0-9]{12}\.js$/.test(name) && "/assets/" + name !== bundle) {
    unlinkSync("dist/assets/" + name);
  }
}

// Only serve the three production files. Never resolve a request as a filesystem path.
const files = new Map([
  ["/", ["dist/index.html", "text/html"]],
  [bundle, ["dist" + bundle, "text/javascript"]],
  ["/cover.svg", ["dist/cover.svg", "image/svg+xml"]],
]);
const server = createServer((req, res) => {
  const file = files.get(req.url);
  if (!file) return res.writeHead(404).end();
  res.writeHead(200, { "content-type": file[1] });
  res.end(readFileSync(file[0]));
});
try {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const get = async path => {
    const response = await fetch(`http://127.0.0.1:${server.address().port}${path}`, { redirect: "error" });
    assert.equal(response.status, 200, path);
    return response.text();
  };
  const html = await get("/");
  const src = html.match(/<script src="([^"]+)"/)?.[1];
  assert.equal(src, bundle);
  assert.match(html, /<img src="\/cover\.svg"/);
  const js = await get(src);
  assert.equal(src, `/assets/shelf.${hash(js)}.js`);
  assert.match(js, /addEventListener/);
  assert.match(await get("/cover.svg"), /<svg\b/);
  console.log(JSON.stringify({ bundle, asset: "/cover.svg", verified: files.size }));
} finally {
  server.close();
}
