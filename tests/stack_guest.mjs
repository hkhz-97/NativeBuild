// The disposable stack builder substitutes these values in a private fixture copy.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { isIPv4 } from "node:net";
import { Client } from "pg";
import { invoice } from "./pricing/invoice.mjs";

const role = "__NB_ROLE__";
const password = "__NB_PASSWORD__";
const discoveryMode = "__NB_DISCOVERY__";
const expected = { total: 325, rows: 2, migrations: 1 };

// Never switch discovery modes on a failed lookup or a missing mount.
async function endpoint(name) {
  if (discoveryMode === "system") return name;
  if (discoveryMode === "application") return resolveGuest(name);
  assert.equal(discoveryMode, "addresses");
  const address = readFileSync("/source/" + name, "utf8");
  assert(isIPv4(address));
  return address;
}

async function connect(settings, work) {
  const client = new Client({
    ...settings, port: 5432, ssl: false, connectionTimeoutMillis: 1500,
    statement_timeout: 1500, query_timeout: 2000,
  });
  try {
    await client.connect();
    return await work(client);
  } finally {
    await client.end();
  }
}

async function application(work) {
  return connect({ host: await endpoint("db"), database: "invoices", user: "fixture", password }, work);
}

async function summary(client) {
  const { rows } = await client.query("SELECT cents, quantity FROM sales ORDER BY id");
  const history = await client.query("SELECT name FROM migrations ORDER BY name");
  assert.deepEqual(history.rows, [{ name: "001_sales.sql" }]);
  return { total: invoice(rows), rows: rows.length, migrations: history.rowCount };
}

async function migrate(client) {
  const identity = await client.query(
    "SELECT current_database() AS db, rolname, rolsuper FROM pg_roles WHERE rolname = current_user"
  );
  assert.deepEqual(identity.rows, [{ db: "invoices", rolname: "fixture", rolsuper: false }]);
  // The fixture expects exactly one dispatch. Replaying it must fail visibly.
  await client.query("BEGIN");
  try {
    await client.query("CREATE TABLE migrations (name text PRIMARY KEY)");
    await client.query(readFileSync("migrations/001_sales.sql", "utf8"));
    await client.query("INSERT INTO sales (cents, quantity) VALUES (125, 2), (75, 1)");
    await client.query("SAVEPOINT invalid_sale");
    await assert.rejects(client.query("INSERT INTO sales (cents, quantity) VALUES (1, -1)"), { code: "23514" });
    await client.query("ROLLBACK TO invalid_sale");
    await client.query("INSERT INTO migrations VALUES ('001_sales.sql')");
    assert.deepEqual(await summary(client), expected);
    await client.query("COMMIT");
  } catch (error) {
    await client.query("ROLLBACK");
    throw error;
  }
}

async function serve(health, getInvoice) {
  const server = createServer(async (req, res) => {
    try {
      if (req.method !== "GET") return res.writeHead(405).end();
      if (req.url === "/health") {
        await health();
        return res.writeHead(200).end("ready");
      }
      if (req.url !== "/invoice" || !getInvoice) return res.writeHead(404).end();
      const body = await getInvoice();
      res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(body));
    } catch {
      res.writeHead(503).end();
    }
  });
  server.listen(8080, "0.0.0.0");
  await once(server, "listening");
  console.log("fixture ready");
  await once(process, "SIGTERM");
  server.close();
  server.closeAllConnections();
}

async function database() {
  const dir = mkdtempSync("/data/nb-");
  const data = dir + "/db";
  const root = `${process.cwd()}/node_modules/@embedded-postgres/linux-${process.arch}/native`;
  const pg = (command, ...args) => execFileSync(`${root}/bin/${command}`, args, {
    env: { PATH: "/usr/bin:/bin", LD_LIBRARY_PATH: root + "/lib", LC_ALL: "C" },
    stdio: "pipe", timeout: 8000,
  });
  assert.match(pg("postgres", "--version").toString(), /PostgreSQL\) 18\./);
  pg("initdb", "-D", data, "-U", "nativebuild", "--no-sync", "--locale=C", "--encoding=UTF8",
    "--auth-local=trust", "--auth-host=reject");
  // Only the private Unix socket accepts the bootstrap administrator.
  writeFileSync(data + "/pg_hba.conf", [
    "local postgres nativebuild trust",
    "host invoices fixture samenet scram-sha-256",
    "",
  ].join("\n"));
  pg("pg_ctl", "-D", data, "-l", dir + "/server.log", "-w", "-t", "6",
    "-o", `-h 0.0.0.0 -k ${dir} -p 5432 -c shared_buffers=8MB -c password_encryption=scram-sha-256`, "start");
  try {
    const local = { host: dir, database: "postgres", user: "nativebuild" };
    await connect(local, async client => {
      // The generated hex value is checked before use as a SQL literal.
      await client.query(`CREATE ROLE fixture LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '${password}'`);
      await client.query("CREATE DATABASE invoices OWNER fixture");
    });
    await serve(() => connect(local, client => client.query("SELECT 1")));
  } finally {
    pg("pg_ctl", "-D", data, "-w", "-t", "2", "-m", "fast", "stop");
  }
}

async function main() {
  assert.equal(process.getuid(), 1000);
  assert.equal(process.getgid(), 1000);
  if (role === "resolver") {
    assert.equal(discoveryMode, "application");
    assert.equal(password.length, 0);
    const socket = await serveDNS(guestNetwork());
    try {
      await serve(() => assert.equal(socket.address().port, 1053));
    } finally {
      socket.close();
    }
    return;
  }
  if (role === "web" || role === "edited") {
    assert.equal(password.length, 0);
    return serve(() => {}, async () => {
      const response = await fetch("http://" + await endpoint("api") + ":8080/invoice", {
        redirect: "error", signal: AbortSignal.timeout(3000),
      });
      assert.equal(response.status, 200);
      const body = await response.json();
      assert.deepEqual(body, expected);
      return { ...body, version: role === "web" ? 1 : 2 };
    });
  }
  assert(/^[0-9a-f]{64}$/.test(password));
  if (role === "db") return database();
  if (role === "migrate") return application(migrate);
  assert.equal(role, "api");
  return serve(async () => assert.deepEqual(await application(summary), expected), () => application(summary));
}

main().catch(() => {
  // Child-process errors and SQL diagnostics may contain private setup values.
  console.error("fixture failed");
  process.exitCode = 1;
});
