/** @param {number} value */
export function whole(value) {
  if (!Number.isSafeInteger(value) || value < 0) throw new RangeError("Expected whole units");
  return value;
}
