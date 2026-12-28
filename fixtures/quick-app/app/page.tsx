import { shipping, subtotal } from "../src/cart.mjs";

export default function Page() {
  const cents = subtotal([{ price: 1250, quantity: 2 }]);
  return <main>Order total in cents: {cents + shipping(cents)}</main>;
}
