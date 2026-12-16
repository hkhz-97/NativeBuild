/** @param {number[]} amounts */
export const total = amounts => amounts.reduce((sum, value) => sum + value, 0);
