import IframePage from "../components/IframePage";

export default function MeusPedidos() {
  return (
    <IframePage
      src="/meus-pedidos.html"
      title="Meus Pedidos - Bilheteria Digital"
      testId="meus-pedidos-iframe"
      subtitle="Carregando seus pedidos"
    />
  );
}
