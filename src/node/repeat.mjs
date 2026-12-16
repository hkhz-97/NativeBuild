import { once } from "node:events";
import { Socket } from "node:net";
import { createInterface } from "node:readline";
import { Worker } from "node:worker_threads";

const control = new Socket({ fd: 0, readable: true, writable: true });
const base = process.cwd();
for await (const line of createInterface({ input: control })) {
  const root = JSON.parse(line);
  process.chdir(root);
  const worker = new Worker("./workflow.mjs", {
    env: { ...process.env, HOME: root, TMPDIR: root },
    execArgv: []
  });
  const [code] = await once(worker, "exit");
  if (code !== 0) process.exit(code);
  process.chdir(base);
  control.write("+");
}
