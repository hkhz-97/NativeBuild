import assert from "node:assert/strict";
import test from "node:test";
import { runComparison } from "./postgres_comparison.mjs";

const sum = n => n * (n + 1) / 2;
const metadata = {
  version: "180007", encoding: "UTF8", collation: "C", ctype: "C", locale_provider: "c",
  extensions: ["plpgsql:1.0"], fsync: "on", synchronous_commit: "on", full_page_writes: "on",
  data_checksums: "on", wal_level: "replica", listen_addresses: "", address: null,
};

function fixture(fault = "") {
  const databases = new Map([["postgres", {}]]);
  let open = 0, boot = 1, completed = 0;
  async function restart() {
    assert.equal(open, 0);
    if (fault !== "restart") boot++;
    if (fault === "seed") databases.get("nb_template").cents = 0;
  }
  async function connect(name) {
    const db = databases.get(name);
    assert(db);
    open++;
    let closed = false;
    return {
      async end() {
        assert(!closed);
        closed = true;
        open--;
      },
      async query(sql, [a, b, c] = []) {
        assert(!closed);
        if (sql.startsWith("CREATE DATABASE ")) {
          const [, , target, , source] = sql.split(" ");
          const id = fault === "alias" && target === "nb_copy_2" ? 1 : databases.size;
          databases.set(target, { id, cents: source ? databases.get(source).cents : 0, totals: new Map() });
        } else if (sql.startsWith("INSERT INTO sales")) db.cents = sum(a);
        else if (sql.startsWith("SELECT oid")) return { rows: [{ id: db.id, entries: db.totals.size, cents: db.cents }] };
        else if (sql.includes("pg_postmaster_start_time")) {
          const info = { ...metadata, boot: String(boot) };
          if (fault === "settings") info.data_checksums = "off";
          if (fault === "version" && boot > 1) info.version = "180006";
          if (fault === "tcp") info.address = "127.0.0.1";
          return { rows: [info] };
        } else if (sql.includes("VALUES ('worker'")) db.totals.set("worker", fault === "marker" ? 1 : a);
        else if (sql.startsWith("SELECT amount")) return { rows: [{ amount: db.totals.get(a) }] };
        else if (sql.startsWith("INSERT INTO totals(name")) {
          if (fault === "query" && a === "orders") throw new Error("failed query");
          const amount = db.cents * sum(c) + b;
          db.totals.set(a, amount);
          completed++;
          return { rows: [{ amount }] };
        } else if (sql.startsWith("SELECT name, amount")) {
          if (fault === "leak") db.totals.set("other", 1);
          return { rows: [...db.totals.keys()].sort().map(key => ({ name: key, amount: db.totals.get(key) })) };
        } else assert.match(sql, /^(CREATE TABLE|ANALYZE sales)/);
      },
    };
  }
  return {
    run: () => runComparison(connect, restart),
    check: expected => {
      assert.equal(open, 0);
      assert.equal(completed, expected);
    },
  };
}

test("the four workers see the migrated template after restart and run exactly eleven cases", async () => {
  const app = fixture();
  const result = await app.run();
  app.check(11);
  assert.deepEqual(result.metadata, metadata);
  assert.equal(result.workers, 4);
  assert.equal(result.coverage, 11);
  assert(result.restart_verified && result.isolation_verified);
  for (const stage of ["migration", "template", "restart", "copies", "tests", "validation", "teardown"]) {
    assert(result[stage + "_ms"] >= 0);
  }
});

test("reject unsafe or changed settings, restart failure and non-independent copies before testing", async () => {
  for (const fault of ["settings", "version", "tcp", "restart", "seed", "alias"]) {
    const app = fixture(fault);
    await assert.rejects(app.run(), assert.AssertionError);
    app.check(0);
  }
});

test("reject leaked files and mismatched worker markers on new connections", async () => {
  for (const fault of ["marker", "leak"]) {
    const app = fixture(fault);
    await assert.rejects(app.run(), assert.AssertionError);
    app.check(11);
  }
});

test("finish other workers before closing a failed batch", async () => {
  const app = fixture("query");
  await assert.rejects(app.run(), /failed query/);
  app.check(9);
});
