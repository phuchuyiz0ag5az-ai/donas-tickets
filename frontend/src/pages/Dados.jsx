import IframePage from "../components/IframePage";

export default function Dados() {
  return (
    <IframePage
      src="/dados.html"
      title="Dados pessoais - Bilheteria Digital"
      testId="dados-iframe"
      subtitle="Carregando seus dados"
    />
  );
}
