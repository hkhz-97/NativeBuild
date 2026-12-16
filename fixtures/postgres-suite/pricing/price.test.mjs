import { expect, test } from "vitest";
import { price } from "./price.mjs";

test("multiply unit price by quantity", () => {
  expect(price(125, 2)).toBe(250);
});
