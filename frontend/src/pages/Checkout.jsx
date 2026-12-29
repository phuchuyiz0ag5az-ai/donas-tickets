import IframePage from "../components/IframePage";

export default function Checkout() {
  return (
    <IframePage
      src="/checkout.html"
      title="Checkout Bilheteria Digital"
      testId="checkout-iframe"
    />
  );
}
