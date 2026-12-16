import { expect, test } from "vitest";
import { total } from "./total.mjs";

test("sum every row", () => {
  expect(total([12, 0, 7])).toBe(19);
});
