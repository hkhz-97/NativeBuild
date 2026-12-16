import { total } from "../total.mjs";
import { price } from "./price.mjs";

/** @param {{ cents: number, quantity: number }[]} rows */
export const invoice = rows => total(rows.map(row => price(row.cents, row.quantity)));
