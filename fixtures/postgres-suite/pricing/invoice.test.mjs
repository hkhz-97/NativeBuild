import { expect, test } from "vitest";
import { invoice } from "./invoice.mjs";

test("sum invoice lines in cents", () => {
  expect(invoice([{ cents: 125, quantity: 2 }, { cents: 75, quantity: 1 }])).toBe(325);
});
