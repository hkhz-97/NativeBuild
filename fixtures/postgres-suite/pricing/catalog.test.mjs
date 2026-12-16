import { expect, test } from "vitest";
import { quote } from "./catalog.mjs";

test("include zero-quantity quotes", () => {
  expect(quote(125, 0)).toBe(0);
});
