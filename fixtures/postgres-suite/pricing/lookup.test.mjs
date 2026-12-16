import { expect, test } from "vitest";
import { lookup } from "./lookup.mjs";

test("load the configured pricing module", async () => {
  const calculate = await lookup("./price.mjs");
  expect(calculate(75, 4)).toBe(300);
});
