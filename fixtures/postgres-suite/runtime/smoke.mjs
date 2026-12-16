import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { createCanvas, GlobalFonts } from "@napi-rs/canvas";

const { APP_VERSION: version, EXPECTED_ARCH: arch } = process.env;
assert.notEqual(process.getuid(), 0, "The image must run as a non-root user");
assert.equal(process.arch, arch === "amd64" ? "x64" : arch, "Unexpected architecture");

const face = "node_modules/dejavu-fonts-ttf/ttf/DejaVuSans.ttf";
assert(GlobalFonts.registerFromPath(face, "Invoice"), "Missing invoice font");
const canvas = createCanvas(240, 40);
const context = canvas.getContext("2d");
context.font = "22px Invoice";
context.fillText("Invoice 3.25", 4, 28);
const pixels = context.getImageData(0, 0, canvas.width, canvas.height).data;
assert(pixels.some(value => value > 0), "No text rendered");
const image = canvas.toBuffer("image/png");
const cache = mkdtempSync("/data/cache-") + "/invoice.png";
writeFileSync(cache, image);
assert(readFileSync(cache).equals(image), "Cache mismatch");

const dir = mkdtempSync("/tmp/nb-");
const data = dir + "/db";
const root = `${process.cwd()}/node_modules/@embedded-postgres/linux-${process.arch}/native`;
const pg = (command, ...args) => execFileSync(`${root}/bin/${command}`, args, {
  env: { PATH: "/usr/bin:/bin", LD_LIBRARY_PATH: root + "/lib", LC_ALL: "C" },
});
assert.match(pg("postgres", "--version").toString(), /PostgreSQL\) 18\./);
pg("initdb", "-D", data, "-U", "nativebuild", "--no-sync", "--locale=C", "--encoding=UTF8",
  "--auth-local=trust", "--auth-host=reject");
pg("pg_ctl", "-D", data, "-l", dir + "/server.log", "-w", "-t", "30",
  "-o", `-h '' -k ${dir} -p 5432 -c shared_buffers=8MB`, "start");
try {
  execFileSync(process.execPath, ["integration.mjs"], {
    env: { PGHOST: dir, PGPORT: "5432", PGUSER: "nativebuild", PGDATABASE: "postgres", NATIVEBUILD_PGDATA: data },
    stdio: "inherit",
  });
  const result = JSON.parse(readFileSync(".nativebuild/integration.json", "utf8"));
  assert(result.passed && result.migrations === 1 && result.tests === 2);
} finally {
  pg("pg_ctl", "-D", data, "-w", "-m", "fast", "stop");
}

const server = createServer((req, res) => {
  if (req.url !== "/health") return res.writeHead(404).end();
  res.writeHead(200, { "content-type": "application/json" });
  res.end(JSON.stringify({ status: "ready", version }));
});
try {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const check = await fetch(`http://127.0.0.1:${server.address().port}/health`, { redirect: "error" });
  assert.equal(check.status, 200);
  assert.deepEqual(await check.json(), { status: "ready", version: "1.0.0" });
} finally {
  server.close();
}
console.log(JSON.stringify({ fixture: "postgres-suite", version, arch: process.arch, ok: true, migrations: 1, tests: 2 }));
