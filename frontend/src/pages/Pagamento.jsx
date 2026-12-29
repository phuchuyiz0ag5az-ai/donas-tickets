import IframePage from "../components/IframePage";

export default function Pagamento() {
  return (
    <IframePage
      src="/pagamento.html"
      title="Pagamento Bilheteria Digital"
      testId="pagamento-iframe"
    />
  );
}
