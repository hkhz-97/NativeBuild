import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { globSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import ts from "typescript";
import { stage } from "./stage.mjs";

process.chdir(import.meta.dirname);
const read = path => readFileSync(path, "utf8");
const json = path => JSON.parse(read(path));
const tool = (...args) => execFileSync(process.execPath, args, { stdio: "inherit" });
const workers = process.env.NATIVEBUILD_WORKERS ?? "1";
const report = ".nativebuild/vitest.json";
mkdirSync(".nativebuild", { recursive: true });
rmSync(report, { force: true });
assert.match(workers, /^[1-4]$/);

await stage("typegen", () => {
  const routes = json("routes.json");
  assert(routes.length && routes.every(path => typeof path === "string" && path.startsWith("/")));
  const union = routes.map(path => JSON.stringify(path)).join(" | ");
  writeFileSync(".nativebuild/route-check.ts", [
    'import { links } from "../routes";',
    `type Route = ${union};`,
    "export const checked: readonly Route[] = links;",
    "",
  ].join("\n"));
});
await stage("typecheck", () => tool("node_modules/typescript/bin/tsc", "--noEmit"));

await stage("lint", () => {
  for (const file of globSync(["*.mjs", "*.ts", "pricing/*.mjs"])) {
    const source = ts.createSourceFile(file, read(file), ts.ScriptTarget.Latest);
    function visit(node) {
      assert(!ts.isDebuggerStatement(node), `${file}: remove debugger`);
      if (ts.isPropertyAccessExpression(node) && ["test", "it", "describe"].includes(node.expression.getText(source))) {
        assert(!["only", "skip"].includes(node.name.text), `${file}: run every test`);
      }
      ts.forEachChild(node, visit);
    }
    visit(source);
  }
});

const manifest = json("package.json");
await stage("dependencies", () => {
  const { packages } = json("package-lock.json");
  assert.deepEqual(packages[""].devDependencies, manifest.devDependencies);
  for (const [name, version] of Object.entries(manifest.devDependencies)) {
    const dir = `node_modules/${name}`;
    assert.equal(packages[dir].version, version, name);
    assert.equal(json(`${dir}/package.json`).version, version, name);
  }
});

await stage("vitest", () => tool("node_modules/vitest/vitest.mjs", "run",
  "--reporter=json", `--outputFile=${report}`, `--maxWorkers=${workers}`));
const result = json(report);
assert(result.success && result.numFailedTests === 0 && result.numPassedTests > 0);
assert(result.numPassedTests >= manifest.nativebuild.vitest.minimumTests, "Insufficient passing tests");
