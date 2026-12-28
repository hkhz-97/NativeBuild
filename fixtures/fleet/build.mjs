import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join, resolve } from "node:path";
import ts from "./typescript.cjs";

function writeCart(src) {
  const artifacts = [];
  function write(name, text) {
    writeFileSync(join(src, `${name}.ts`), text, { flag: "wx" });
    artifacts.push(`${name}.js`, `${name}.d.ts`);
  }
  write("inventory", `
export interface Item {
  readonly sku: string;
  readonly unitCents: number;
  readonly available: number;
}
export interface Total {
  units: number;
  cents: number;
}
`);
  write("pricing", `
import type { Item, Total } from "./inventory";
const threshold: number = 4;
export function price(item: Item, requested: number): Total {
  const units = Math.min(requested, item.available);
  const percent = units >= threshold ? 90 : 100;
  return { units, cents: Math.floor(item.unitCents * units * percent / 100) };
}
`);
  const warehouses = ["north", "east", "south", "west"];
  for (const [index, warehouse] of warehouses.entries()) {
    const items = [];
    for (let slot = 1; slot <= 9; slot++) {
      const id = index * 9 + slot;
      const name = `item${id}`;
      write(name, `
import type { Item } from "./inventory";
export const ${name}: Item = { sku: "SKU-${id}", unitCents: ${100 + id * 25}, available: ${1 + id % 6} };
`);
      items.push(name);
    }
    write(warehouse, `
import type { Item } from "./inventory";
${items.map(name => `import { ${name} } from "./${name}";`).join("\n")}
export const ${warehouse}: readonly Item[] = [${items.join(", ")}];
`);
  }
  write("checkout", `
import type { Total } from "./inventory";
import { price } from "./pricing";
${warehouses.map(name => `import { ${name} } from "./${name}";`).join("\n")}
const catalog = [${warehouses.map(name => `...${name}`).join(", ")}];
export function checkout(requested: number): Total {
  return catalog.reduce((sum, item) => {
    const line = price(item, requested);
    return { units: sum.units + line.units, cents: sum.cents + line.cents };
  }, { units: 0, cents: 0 });
}
`);
  return artifacts.sort();
}

function build() {
  assert.equal(ts.version, "5.9.3");
  const root = mkdtempSync(resolve(".build-"));
  try {
    const src = join(root, "src");
    const out = join(root, "out");
    mkdirSync(src);
    const expected = writeCart(src);
    const program = ts.createProgram([
      join(src, "checkout.ts"), resolve("lib.es5.d.ts"),
      resolve("lib.decorators.d.ts"), resolve("lib.decorators.legacy.d.ts"),
    ], {
      rootDir: src, outDir: out, strict: true, noEmitOnError: true, declaration: true,
      target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS, newLine: ts.NewLineKind.LineFeed,
      noLib: true, types: [],
    });
    const result = program.emit();
    if (result.diagnostics.length) {
      const { code, messageText } = result.diagnostics[0];
      throw new Error(`TS${code} ${ts.flattenDiagnosticMessageText(messageText, "\n")}`);
    }
    assert(!result.emitSkipped);
    const names = readdirSync(out).sort();
    assert.deepEqual(names, expected);
    const { checkout } = createRequire(import.meta.url)(join(out, "checkout.js"));
    assert.deepEqual(checkout(1), { units: 36, cents: 20250 });
    assert.deepEqual(checkout(4), { units: 108, cents: 56460 });

    const hash = createHash("sha256");
    for (const name of names) {
      const data = readFileSync(join(out, name));
      hash.update(`${name}\0${data.length}\0`).update(data);
    }
    return `build ${names.length} ${hash.digest("hex")}\n`;
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}

export const evidence = build();
