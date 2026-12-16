import { readFileSync } from "node:fs";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { parentPort, workerData } from "node:worker_threads";

const db = new DatabaseSync(join(workerData, "index.sqlite"), { readOnly: true });
try {
  const { name } = db.prepare("SELECT name FROM items WHERE id = 1").get();
  const content = readFileSync(join(workerData, "item.txt"), "utf8");
  parentPort.postMessage(`${name}:${content}\n`);
} finally {
  db.close();
}
