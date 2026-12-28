import { describe, expect, it } from "vitest";
import { subtotal } from "../src/cart.mjs";

describe("cart total", () => {
  it("returns zero for an empty cart", () => {
    expect(subtotal([])).toBe(0);
  });

  it("multiplies item prices by quantity", () => {
    const items = [{ price: 750, quantity: 2 }, { price: 119, quantity: 3 }];
    expect(subtotal(items)).toBe(1857);
  });

  it("rejects fractional quantities", () => {
    expect(() => subtotal([{ price: 900, quantity: 1.5 }])).toThrow(RangeError);
  });
});
