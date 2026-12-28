// Offline live-test scheduling fixture. Each worker owns a disposable SQLite
// store and a file tree. Only test timings cross runs.
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { isMainThread, parentPort, Worker, workerData } from "node:worker_threads";
import { assign, rebalance } from "./live_plan.mjs";

const now = () => Number(process.hrtime.bigint()) / 1e6;
export const groups = [
  ["orders", "invoices"], ["returns"], ["credits"],
  ["shipments", "receipts"], ["coupons"], ["refunds"],
  ["prices"], ["taxes"], ["discounts"],
];
export const quantities = {
  orders: 445, invoices: 255, returns: 80, credits: 75,
  shipments: 375, receipts: 225, coupons: 115, refunds: 95,
  prices: 510, taxes: 150, discounts: 100,
};
export const priceCount = 8192;
const sum = n => n * (n + 1) / 2;

export function split(workers, history) {
  if (!history) {
    const lanes = Array.from({ length: workers }, () => []);
    groups.forEach((group, i) => lanes[1 + i % (workers - 1)].push(group));
    return lanes;
  }
  const { files, scenario_ms, reset_ms } = history;
  assert.deepEqual(Object.keys(files).sort(), groups.flat().sort());
  for (const ms of [scenario_ms, reset_ms, ...Object.values(files)]) assert(Number.isFinite(ms) && ms > 0);
  const load = Array(workers).fill(0);
  load[0] = scenario_ms + reset_ms;
  return assign(groups, new Map(Object.entries(files)), load);
}

function cliSplit(binary, workers, history) {
  const fixed = split(workers, null);
  const plan = {
    scenario: "scenario", lanes: fixed.slice(1).map(lane => lane.flat()),
    serial: ["cleanup", "coverage"], together: groups.filter(group => group.length > 1),
  };
  let observation;
  if (history) {
    assert.deepEqual(Object.keys(history.files).sort(), groups.flat().sort());
    for (const ms of [history.scenario_ms, ...Object.values(history.files)]) assert(Number.isFinite(ms) && ms > 0);
    observation = {
      success: true, scenario: plan.scenario, scenario_ms: Math.max(1, Math.round(history.scenario_ms)),
      serial: plan.serial, lanes: plan.lanes.map(files => ({
        overhead_ms: 0, files: files.map(file => [file, Math.round(history.files[file])]),
      })),
    };
  }
  const { lanes, decision } = rebalance(binary, plan, observation);

  // Recover the declared groups in the CLI's actual order. Splits and reversals fail before any SQL runs.
  const heads = new Map(groups.map(group => [group[0], group]));
  const assignment = [[], ...lanes.map(files => {
    const lane = files.map(file => heads.get(file)).filter(Boolean);
    assert.deepEqual(lane.flat(), files);
    return lane;
  })];
  return { assignment, decision };
}

function start(dir) {
  mkdirSync(dir);
  const db = new DatabaseSync(join(dir, "store.sqlite"));
  db.exec(`
    CREATE TABLE totals(name TEXT PRIMARY KEY, amount INTEGER NOT NULL);
    CREATE TABLE prices(cents INTEGER PRIMARY KEY);
    WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n < ${priceCount})
    INSERT INTO prices SELECT n FROM seq;
  `);
  assert.equal(db.prepare("SELECT count(*) AS n FROM totals").get().n, 0);
  assert(!existsSync(join(dir, "dirty")));
  return db;
}

function runLane({ worker, root, assigned, reset }) {
  const dir = join(root, String(worker));
  const marker = join(dir, "dirty");
  const times = {};
  let db = start(dir);
  let reset_ms = null;
  const begin = now();
  let end = begin;
  try {
    if (worker === 0) {
      db.exec("INSERT INTO totals VALUES ('scenario', -1)");
      writeFileSync(marker, "changed", { flag: "wx" });
      db.close();
      db = new DatabaseSync(join(dir, "store.sqlite"));
      assert.equal(db.prepare("SELECT amount FROM totals WHERE name='scenario'").get().amount, -1);
      assert.equal(readFileSync(marker, "utf8"), "changed");
      end = now();
      times.scenario = end - begin;
      if (reset) {
        db.close();
        rmSync(dir, { recursive: true });
        db = start(dir);
        end = now();
        reset_ms = end - begin - times.scenario;
      }
    }
    for (const group of assigned) {
      let previous;
      for (const name of group) {
        const before = now();
        assert(!existsSync(marker));
        const get = db.prepare("SELECT amount FROM totals WHERE name=?");
        assert.equal(get.get("scenario"), undefined);
        // The second case in a pair must see the first case's committed result.
        const carry = previous ? get.get(previous).amount : 0;
        const sql = readFileSync(join(root, "suite", `${name}.sql`), "utf8");
        const { amount } = db.prepare(sql).get(carry);
        assert.equal(amount, sum(priceCount) * sum(quantities[name]) + carry);
        db.prepare("INSERT INTO totals VALUES (?, ?)").run(name, amount);
        assert.equal(get.get(name).amount, amount);
        previous = name;
        end = now();
        times[name] = end - before;
      }
    }
  } finally {
    db.close();
    rmSync(dir, { recursive: true });
  }
  return { worker, files: Object.keys(times), times, reset_ms, busy_ms: end - begin, finished: now() };
}

function result(worker) {
  return new Promise((resolve, reject) => {
    let report;
    worker.once("message", data => { report = data; });
    worker.once("error", reject);
    worker.once("exit", code => {
      if (code || !report) reject(new Error(`Missing worker result (exit ${code})`));
      else resolve(report);
    });
  });
}

async function main() {
  const [, , count, requested, binary] = process.argv;
  const workers = Number(count);
  assert([2, 4].includes(workers) && ["sample", "fixed", "history"].includes(requested));
  assert(!binary || requested === "history");
  const prior = requested === "history" ? JSON.parse(readFileSync(0, "utf8").trim() || "{}") : {};
  const history = Object.keys(prior).length ? prior : null;
  const started = now();
  const { assignment, decision } = binary
    ? cliSplit(binary, workers, history)
    : { assignment: split(workers, history) };
  const reset = requested === "sample" || assignment[0].length > 0;
  const root = mkdtempSync(join(tmpdir(), "nb-live-"));
  const pool = [];
  let output;
  try {
    // Generate the same SQL test files in every run, independently of the split.
    const suite = join(root, "suite");
    mkdirSync(suite);
    for (const [name, quantity] of Object.entries(quantities)) {
      writeFileSync(join(suite, `${name}.sql`), `
        SELECT sum(p.cents * q.cents) + ? AS amount
        FROM prices p CROSS JOIN prices q WHERE q.cents <= ${quantity}
      `, { flag: "wx" });
    }
    const rows = await Promise.all(assignment.map((assigned, worker) => {
      const thread = new Worker(new URL(import.meta.url), { workerData: { worker, root, assigned, reset } });
      pool.push(thread);
      return result(thread);
    }));
    const serialStart = now();
    // Only after every worker has exited may the serial checks use the root.
    assert.deepEqual(readdirSync(root), ["suite"]);
    const serial = ["cleanup"];
    const expected = ["scenario", ...readdirSync(suite).map(file => file.slice(0, -4))];
    assert.deepEqual(rows.flatMap(row => row.files).sort(), expected.sort());
    const files = {};
    for (const [i, row] of rows.entries()) {
      assert.equal(row.worker, i);
      assert.deepEqual(row.files, [...(i === 0 ? ["scenario"] : []), ...assignment[i].flat()]);
      Object.assign(files, row.times);
    }
    serial.push("coverage");
    const scenario_ms = files.scenario;
    delete files.scenario;
    const slowest = Math.max(...rows.map(row => row.finished));
    const lanes = rows.map(({ worker, files, busy_ms, finished }) => ({
      worker, files, busy_ms, finish_ms: finished - started, idle_ms: slowest - finished,
    }));
    output = {
      workers, requested, plan: history ? "history" : "fixed", reset, groups, serial, lanes, rebalance: decision,
      history: { files, scenario_ms, reset_ms: rows[0].reset_ms },
      slowest_ms: slowest - started, parallel_ms: serialStart - started, serial_ms: now() - serialStart,
    };
  } finally {
    await Promise.all(pool.map(thread => thread.terminate()));
    rmSync(root, { force: true, recursive: true });
  }
  assert(!existsSync(root));
  console.log(JSON.stringify({ ...output, total_ms: now() - started }));
}

if (!isMainThread) parentPort.postMessage(runLane(workerData));
else if (import.meta.main) await main();
