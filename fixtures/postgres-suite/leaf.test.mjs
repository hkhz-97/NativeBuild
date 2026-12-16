import { expect, test } from "vitest";
import { receipt } from "./leaf.mjs";

test("identify the receipt", () => {
  expect(receipt(12)).toBe("Receipt #12");
});
