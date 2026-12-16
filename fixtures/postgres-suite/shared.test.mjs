import { expect, test } from "vitest";
import { whole } from "./shared.mjs";

test("reject fractional units", () => {
  expect(() => whole(0.5)).toThrow(RangeError);
});
