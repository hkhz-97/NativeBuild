/** @param {string} pathFromConfig */
export const lookup = async pathFromConfig => (await import(pathFromConfig)).price;
