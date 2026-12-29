import IframePage from "../components/IframePage";

export default function Pix() {
  return (
    <IframePage
      src="/pix.html"
      title="Pagamento PIX - Bilheteria Digital"
      testId="pix-iframe"
      subtitle="Gerando seu QR Code PIX"
    />
  );
}
