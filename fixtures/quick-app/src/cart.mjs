// Prices and shipping fees are in whole cents.
export function subtotal(items) {
  return items.reduce((sum, { price, quantity }) => {
    if (!Number.isInteger(quantity) || quantity <= 0) {
      throw new RangeError("Expected a positive whole quantity");
    }
    return sum + price * quantity;
  }, 0);
}

export function shipping(cents) {
  return cents === 0 || cents >= 5000 ? 0 : 395;
}
