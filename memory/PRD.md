# PRD – Bilheteria Digital (SUPERCOPA REI 2027 | FLAMENGO X PALMEIRAS)

## Original problem statement
Importar repo `donas-eventim-ticket-001` (React + FastAPI + MongoDB) e transformá-lo em outro projeto de venda de ingressos. A página inicial passa a ser exatamente o HTML enviado pelo usuário (Bilheteria Digital – Supercopa Rei 2027), setores retraídos por padrão e expandindo ao clique (mostrando valores), perfeito em Android/iOS. Checkout continua, com ajustes visuais. Painel admin continua intacto.

## Implemented (2026-12)
- Repo clonado/rodando; JWT_SECRET adicionado ao backend/.env.
- `frontend/public/home.html` = HTML enviado (a.htm) com widgets/links externos removidos (acessibilidade, vlibras, stay22, doação, modais/chat). Setores retraídos; JS próprio: accordion, +/- qty (limite 4), total (valor+taxa), contador, "Comprar ingressos" → grava `dr_cart` e vai para `/checkout`; collapse Informações/Mapa; popup mapa; contagem regressiva.
- Páginas Alanis/Eventim removidas (rotas, CartBar, assets). Poster em `/supercopa/poster.jpg`, logo em `/brand/bilheteria-logo.png` (extraídos do HTML enviado).
- Checkout/funil: logo trocado, textos Eventim → Bilheteria Digital, cor primária #024DDF, header branco (`public/bd-theme.css`), taxa 15%.
- Backend: seed de eventos/labels/slug atualizados para `supercopa-rei-2027`; painel admin (/donaspainel, donas / Seinao10@@) verificado (login, eventos, visitas).

## Backlog
- DONE: mapa do evento inserido (/supercopa/mapa.jpg) no popup e no painel Mapa do Evento.
- P0: Push inicial para GitHub (usuário pulou a conexão; usar "Save to GitHub" ou conectar).
- P1: Login do cabeçalho da home (Entrar/Cadastrar) está inerte; integrar ao AuthModal.
- P1: Ajustes finos mobile do funil (pix/cartão) e imagens do hero em mobile.
- P2: Compartilhar link ("Copie e compartilhe") funcional.
- 2026-12: rebrand total (Eventim->Bilheteria Digital), eventos demo antigos removidos, sem desconto PIX.
- Fluxo: home -> /pagamento (termos + biometria facial) -> /dados -> pagamento-final -> pix/cartão. /checkout e /identificacao removidos (redirect).
- Página de dados pessoais mantida (/dados). Em /pagamento-final, cada ingresso agora exige atribuição ('para mim' ou 'para outra pessoa' com CPF/nome/e-mail e botão Atribuir Ingresso) antes de permitir 'Confirme a reserva'. Dados salvos em order.ticket_holders e visíveis no painel admin (OrderDetailsModal).
