import { describe, expect, it } from "vitest";
import { shipping } from "../src/cart.mjs";

describe("shipping", () => {
  it("charges a flat fee below the threshold", () => {
    expect(shipping(4999)).toBe(395);
  });

  it("waives the fee at exactly 5000 cents", () => {
    expect(shipping(5000)).toBe(0);
  });

  it("does not ship an empty cart", () => {
    expect(shipping(0)).toBe(0);
  });
});
