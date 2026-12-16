import { whole } from "../shared.mjs";

/** @param {number} cents @param {number} quantity */
export const price = (cents, quantity) => whole(cents) * whole(quantity);
