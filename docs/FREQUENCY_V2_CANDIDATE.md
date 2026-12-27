# Coletor 0.4: candidato operacional de frequência V2

Implementação para revisão e merge junto do backend Ecossistema. Não equivale a
publicação, configuração produtiva ou validação real de Microsoft/TPM/Smecel.
Os marcos anteriores de prévia continuam úteis como histórico; esta entrega
substitui suas descrições de coleta, agenda e persistência como etapas futuras.

## Operação

Login Ecossistema, autorização nativa da chave Windows, login Smecel diretamente
no Edge, carregar turmas, seleção por nomes e ativar coleta. A agenda vem do
servidor e é compartilhada por escola/ano com revisão CAS. O rascunho local de
desenvolvimento nunca serve como agenda do runtime Windows. Tema, raposa e
seleções sem alunos continuam locais. Sem serviço: o instalador oferece
(marcado) uma tarefa de logon do usuário que abre o Coletor ao lado do
relógio, e a coleta ativa é retomada ao reabrir. Histórico operacional sem
nomes de alunos fica neste PC por 30 dias.

Um processo por perfil do Windows, com lock liberado pelo SO. Um dispositivo
ativo por escola/ano, por concessão do banco; os outros ficam de reserva. Lease
de 120 segundos, heartbeat a cada 30 segundos. Heartbeat reporta e não renova.
Cada turma recebe nova concessão/fencing; se expirar durante a captura, uma nova
lease precede o primeiro envio. Não se renova um lote cuja resposta ficou incerta
sem consultar seu recibo original. Não há coleta sobreposta ou replay de horários
perdidos. IANA vem de tzdata fixado no pacote, inclusive fins de semana opcionais.

O Centro também pede uma coleta na hora ("Coletar agora", decisão do responsável em
26/12/2026). O pedido vem no status (`requests`); um computador o pega, lê como
pelo botão da janela e conta ao Centro como terminou. Longe da agenda, em que o
status completo só sai a cada 9 minutos, o Coletor pergunta a cada minuto se há
pedido, sem prova assinada: o Ecossistema responde sem abrir o banco.

Pausa local interrompe o trabalho deste PC; pausa escolar é CAS no servidor.
Sessão Smecel expirada: com o acesso salvo (DPAPI, só leitura pelo worker), o
Coletor entra sozinho uma vez por coleta; senha recusada para a coleta até o
acesso ser corrigido, com aviso ao lado do relógio, sem tentar em loop.
Lista/contexto/ano e diário/URL exatos são revalidados antes de cada captura
(a lista, por até 5 min na mesma sessão enquanto ninguém mais navegou a janela).
Status, concessão, leitura e status pós-leitura de uma turma ficam num único
bloco verificado online na entrada e na saída; o envio abre o seu próprio.
Não se seguem vínculos de alunos para buscar identidade. Contexto observado não
é prova criptográfica de identidade da conta Smecel.

## Transporte e domínio

Contrato autoritativo: `ecossistema-escola/shared/attendance-contracts/frequency-v2.ts`.
O webview não recebe método genérico de envio. Somente o adaptador privado do
worker gera lotes. HTML selecionado, demonstração e prévia manual continuam sem
envio. Cada operação passa pelo gate online antes/depois: autorização, revogação
e Diretório. TLS somente em admin.escolaieda.com, sem redirecionar, cookies ou
proxy ambiental. Frequência tem limite de 16 MiB; APIs antigas mantêm seus limites.

O pedido canônico UTF-8 usa chaves ordenadas, sem espaços, sem ASCII escaping.
SHA-256 base64url vincula todo o payload ao desafio, nonce, destino, purpose e
assinatura CNG. Provas anteriores não ganham campo extra. A versão de observação
é SHA-256 do JSON canônico `{academicYear,sourceClassId,observedAt,htmlSha256,
parserVersion}`; uma reobservação tem versão própria, enquanto retries mantêm
bytes/requestId/version/observedAt idênticos e usam um novo nonce.

O PC manda referências opacas SHA-256 do nome/turma normalizados, ano e classe de origem, nome e turma observados;
nunca escolhe ou envia studentUid. A referência fica estável entre reobservações de mesmo nome/turma, não entre renomeações; homônimos idênticos levam ordinal local e nunca decidem identidade. A decisão central do Ecossistema resolve a
identidade. As seis posições nativas são preservadas. Apenas X/J conhecidos são
esparsos; pontos, desconhecidos, vazios e falhas não viram presença. Cobertura e
roster não são certificados pelo cliente. Captura parcial pode preservar X/J
alinhados e cabeçalhos conferidos, mantendo `complete:false/rosterComplete:false`.
Desde 17/11/2026 a posição de símbolo desconhecido entra na lista de aulas do dia, sempre
com `complete:false`: um dia só com posições desconhecidas é enviado, nunca omitido, porque
um dia ausente da leitura faz o Ecossistema retirar as faltas que guardava para ele.
Pelo mesmo motivo, uma grade que o leitor não consegue ler inteira (célula sem as seis posições,
linha de dia sem os onze meses, linha faltando) faz a turma falhar naquela coleta, em vez de
seguir sem os dias que não leu; ela é lida de novo no horário seguinte.
Desde 18/11/2026 o Smecel não dá mais presença sozinho: o professor marca cada aula como presente
(ponto) ou ausente (X), e a aula ainda não marcada mostra **FP** ("frequência pendente", legenda
própria). O leitor reconhece o FP pelo símbolo, a classe `freq-grade-fp` e a legenda juntos (estado
`pending`). A partir de 19/11/2026 (`PENDING_FROM`) a posição FP entra na lista de aulas do dia e
também em `pending`, com o dia completo: no Ecossistema ela fica "a confirmar", fora do percentual,
só no próprio dia; a partir do dia seguinte vira aula sem falta (decisão do dono em 19/11/2026).
Antes de 19/11 o Smecel mostrava ponto nessas aulas; um FP de lá conta como antes, aula sem falta
(decisão do dono em 19/11/2026). O FP também serve de evidência da "6ª aula fantasma": ele só aparece
em aulas que existem. O Ecossistema precisa aceitar `pending` antes desta versão do Coletor.
Datas futuras usam o corte civil no fuso da escola. Percentuais e denominadores
permanecem indisponíveis enquanto não houver evidência suficiente no servidor.

## Proteção local

Ativar pergunta em diálogo nativo antes de persistir sessão/fila. Recusar mantém
somente memória. Chromium storage_state transita apenas na pipe privada do worker
e memória; não se cria arquivo JSON/plaintext de perfil autenticado. DPAPI usuário
cifra os dois blobs próprios, com propósito exclusivo, deviceId e generation na
entropia. Chave Microsoft/refresh de servidor nunca vai ao PC. Desde 17/11/2026 o
acesso Smecel salvo e a resposta desse diálogo não levam deviceId/generation na
entropia (veja SECURITY.md); sessão, fila e cópias continuam como acima.

Fila: no máximo 64 lotes / 64 MiB / sete dias. GC toca só os blobs próprios.
Recebimento confirmado exige receipt servidor; timeout consulta receipt antes
de até três tentativas com backoff limitado. Fencing/CAS alterados não mudam o
lote silenciosamente: o operador descarta e recaptura. Perda de rede cancela
trabalho e navegador; não é recibo de revogação e pode conservar a fila cifrada
consentida para reconciliação. Logout/revogação limpa dados operacionais e blobs;
fechamento encerra processos e retém somente o que foi expressamente protegido.

## Aceite e validação

Suítes existentes preservadas, com novas regressões de hash/purpose, sexta posição,
observação parcial, receipt após timeout, CAS, pausas, lease expirada/takeover,
login expirado sem loop, cancelamento tardio, DPAPI/entropia/corrupção/retensão e
exclusão da segunda instância. Native CI testa runtime embutido, WinForms,
WebView2, Edge isolado e CNG anônimo contra o validador real do backend.
O ZIP só passa pela função de empacotamento após todas as evidências nativas.

Após revisão e merge do responsável: configurar/publicar backend pelas rotas
oficiais, aplicar migrations aprovadas, validar login Microsoft/TPM real, login
Smecel, seleção de turmas, primeira coleta/recibo, reserva/takeover e reabertura
no PC da escola. Nada disso é simulado como homologação produtiva nos testes.
