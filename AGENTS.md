# Regras para agentes de IA — Coletor

O Coletor já funciona e está em uso na escola. Trate-o como sistema em operação: diagnosticar antes de mexer, alterar pouco, validar bem e preservar o que está aprovado. A prioridade é um programa leve, barato, sem camadas e sem lixo.

## O que é

- Programa de Windows: Python embutido, janela WebView2 com interface em React (`ui/`) e ícone na bandeja.
- Lê o Smecel com um Edge escondido e isolado (`app/coletor/manual_worker.py`) e envia ao Ecossistema (`mcpmieda/ecossistema`): frequência, grade de horários, ocorrências e relatório de alunos.
- O Edge é comandado direto pelo protocolo dele, por um canal privado (`app/coletor/edge.py`). O programa instalado não leva Playwright nem Node.js (eram 100 MB dos 135 MB); o Playwright fica só nos testes da interface, no CI.
- Roda em poucos computadores da escola. Um lidera a coleta e os outros ficam de reserva. Cerca de 15 turmas, a cada 15 minutos em dia letivo.
- Atualiza-se sozinho pelas Releases do GitHub. **O que entra na `main` chega aos computadores da escola em minutos.**

## Onde fica cada coisa

O motor da coleta é um objeto só (`FrequencyRuntime`, em `app/coletor/frequency_runtime.py`) montado de partes, cada uma num arquivo:

| Arquivo | O que faz |
|---|---|
| `runtime_core.py` | O que toda coleta usa: respostas do Ecossistema, concessão deste computador, estado mostrado na janela, pausas, encerramento |
| `run_scheduler.py` | Quando cada coleta começa: horários da agenda, horários que esperaram, o reserva assumindo |
| `run_frequency.py` | A coleta da frequência: lê cada diário, compara no computador e envia o que mudou |
| `run_steps.py` | O que a coleta da frequência lê além dos diários: grade de horários e ocorrências |
| `run_report.py` | A coleta do relatório de alunos |
| `agenda.py` | Regras das agendas: formato, horários e que ano letivo cada uma lê (funções puras) |
| `diary.py` | O diário no formato que o servidor recebe: chaves dos alunos, dias de aula, faltas (funções puras) |
| `local_copy.py` | A comparação no computador: o que mudou desde o último envio |
| `manual_session.py`, `manual_worker.py`, `edge.py` | O Edge isolado que lê o Smecel |
| `class_*.py`, `student_report.py`, `parser.py` | A leitura de cada página do Smecel |

Uma área nova de coleta ganha o seu arquivo; não entra num arquivo que faz outra coisa.

### O que uma área nova de coleta toca

Além do seu arquivo de leitura (o roteiro da página, o endereço, a conferência do endereço e a leitura do que voltou):

1. `manual_worker.py`: o comando em `_answer` e em `_next_command`, o motivo de página indisponível em `WORKER_REASONS`, o método do `BrowserWorker` com o seu limite de leitura (`*_READ_SECONDS`) e o endereço em `READ_PATHS`.
2. `manual_session.py`: o `operational_<área>`.
3. `run_steps.py`: a leitura e o envio (`_collect_<área>`) e uma linha em `run_steps`; some o passo ao total da barra em `run_frequency.py`. Uma tarefa com agenda própria segue o `run_report.py`.
4. `local_copy.py` e `protected_storage.py` (`COPY_PURPOSE`): a comparação no computador e o nome da cópia.
5. `history.py` (`KINDS`): o fato do histórico. `tests/test_registered_names.py` acusa o nome de cópia ou de fato que ficou de fora; sem ele, a falha é silenciosa.
6. A janela: `ui/src/collector.ts`, `ui/src/desktop/runs.ts` (o passo no detalhe da coleta e a linha dos Registros) e, para uma tarefa própria, um `TaskCard` em `TasksPage.tsx` e um `RunsTable` em `HistoryPages.tsx`.
7. `ui/preview/bridge.ts` e os testes: a fonte de mentira em `tests/test_frequency_runtime.py`.
8. Um método novo da ponte (`desktop_api.py`) entra na lista dos protegidos, a menos que tenha de responder antes do login.

## Leia antes de mexer

1. Este arquivo.
2. `docs/ARCHITECTURE.md`, `docs/SECURITY.md` e `docs/SMECEL_SOURCE_RULES.md`.
3. Para qualquer coisa que o servidor recebe ou devolve: no Ecossistema, `shared/attendance-contracts/frequency-v2.ts`, `server/attendance/service-v2.ts` e `docs/attendance/README.md`.

## Regras gerais

- Faça a menor mudança suficiente para o pedido. Não reescreva o que funciona nem refatore sem motivo real.
- Uma branch curta e um pull request por entrega. Merge por **merge commit**, só com os checks `verify` e `windows-portable` verdes. Não contorne checks.
- O repositório é público. Nunca inclua dado real em código, teste, fixture, issue, commit, log ou captura de tela: nome de aluno, falta, ocorrência, página do Smecel, senha, token. Testes usam dados sintéticos. Uma sondagem no Smecel real imprime só contagens e formatos.
- Não use `git add .` às cegas: confira o que vai no commit.
- **Derive, não fixe.** Datas, limites e contagens vêm de configuração ou de dados (o calendário da escola, a lista do Smecel, a resposta do servidor). Um valor fixo inevitável fica num lugar só, com comentário dizendo que é fixo e quando precisa mudar (hoje: `FIRST_YEAR` em `app/coletor/limits.py`, o ano da primeira pergunta de cada abertura, que não muda com o ano letivo).
- Textos da janela em português do Brasil, em linguagem simples para a Secretaria. Só o texto útil à operação: rótulo, resultado, estado e a mensagem indispensável. Nada de explicação técnica, justificativa de correção ou aviso que ninguém pediu.
- Não altere proteção de branch, permissões, segredos, assinatura do instalador ou recursos de nuvem sem autorização explícita.

## Código mínimo (escada de simplicidade)

Adaptado das regras do Ponytail (`DietrichGebert/ponytail`, licença MIT).

Antes de escrever, entenda o problema e leia o código que ele toca. Liste todo lugar que a mudança precisa alcançar: chamadores, testes, fixtures, configuração, a ponte da janela, o instalador. Veja o que ela pode quebrar para quem usa: dado que seria perdido ou exposto, chamador que para de funcionar. Isso é o escopo; recurso extra não é.

Pare no primeiro degrau que resolve por inteiro:

1. Isso precisa existir? Sem pedido ou uso real, não escreva. Diga em uma linha o que deixou de fora.
2. Já existe neste repositório? Reutilize, do jeito que o código em volta já usa.
3. A plataforma já faz? Biblioteca padrão do Python, o navegador, o Windows, HeroUI/React Aria, PostgreSQL no servidor.
4. Uma dependência já instalada faz? Nunca acrescente dependência para poucas linhas. Cada dependência pesa na instalação de todos os computadores.
5. Cabe em uma linha que se entende de relance? Uma linha.
6. Só então: o mínimo de código que funciona.

- Seja econômico na solução, nunca na mudança: termine tudo o que a tarefa exige, inclusive os chamadores, testes e fixtures que ela quebra.
- Nada de abstração, camada, invólucro, opção, flag, configuração ou código "para depois" que ninguém pediu. Mantenha os valores na forma em que a plataforma já entrega.
- **Substituir, não sobrepor.** Ao mudar um comportamento, uma tela ou um estilo, reescreva o que existe no lugar. Uma camada que desfaz outra é código antigo que devia ter saído.
- **Apagar vence acrescentar.** Ao substituir algo, remova a versão antiga e tudo o que só existia por ela: chamadores, testes, CSS, documentos, arquivos do instalador.
- O menor diff que funciona vence, depois de saber tudo o que ele precisa tocar. Uma linha que exige decifrar não é curta.
- Comente só o porquê que o código não mostra, em uma linha. Decisão do responsável leva a data.
- Em bug: procure todos os chamadores da função antes de editar e corrija a causa uma vez, no código compartilhado.
- Código movido ou unido mantém seu tratamento de erro e sua validação.
- Entre opções do mesmo tamanho, fique com a que acerta nos casos de borda.
- Lógica nova que não é trivial (um ramo, um laço, um leitor, uma comparação de datas, segurança) deixa um teste pequeno. Prefira testar comportamento. O teste novo tem de falhar com o código antigo.
- Atalho com limite conhecido leva comentário: `shortcut: <o limite>, <quando melhorar>`.
- Otimize medindo antes e depois, no ambiente real quando der, e diga o ganho medido.

Nunca corte: validação nas fronteiras de confiança (o que vem do Smecel, da ponte da janela e do servidor), tratamento de erro que evita perda de dados, a fila protegida e os recibos de envio, segurança, acessibilidade, os gates do CI e o que o responsável pediu.

## O que este programa não pode perder

- **O Smecel é só leitura.** O Coletor nunca preenche nem salva nada lá, fora o próprio login.
- **Mandar só o necessário** (decisão do responsável em 19/12/2026): a comparação é feita no computador e o Ecossistema recebe só dado novo. O diário de uma turma vai inteiro quando mudou e uma vez por dia; as turmas iguais vão numa única mensagem por coleta; das ocorrências vão só as novas e as corrigidas; o relatório, só quando mudou. Antes de acrescentar um pedido por turma ou por coleta, meça o custo (`attendance.receipt_v2` no banco conta os pedidos de cada coleta).
- **O Ecossistema é a autoridade.** A cópia local decide só o que tentar enviar; o servidor confirma. O que ele não confirmar segue pelo caminho completo.
- **O servidor precisa continuar sabendo que cada turma foi conferida.** O computador reserva decide se assume um horário por esse horário, e o ADM e o Portal o mostram.
- **O Smecel devolve a mesma coisa em ordens diferentes** de um pedido para outro. Compare e envie sempre numa ordem estável; nunca compare pelo HTML.
- **Versões misturadas existem.** Mudança que envolve o Ecossistema entra primeiro no servidor e depois no Coletor. O Coletor novo tem de funcionar com o servidor anterior, e o servidor novo com Coletores antigos.
- **Dois computadores.** Toda mudança na coleta considera o líder, o reserva, a concessão que expira e a troca entre eles no meio de um horário.
- **O histórico local não guarda dado de aluno**, com a única exceção já documentada em `app/coletor/history.py`.
- **O ano vem do Ecossistema** (decisões do responsável em 22 e 23/12/2026; BN-DEC-135 e 136 de lá). Cada resposta diz o que ler de cada ano, e nenhum ano novo nem data fica escrito aqui. A frequência trabalha no ano mais novo cujas aulas começaram e, depois do fim dele, só começa pelo botão. A lista de alunos é lida de cada ano que ele disser, às vezes de dois na mesma volta. Concessão, pausa, agenda e turmas escolhidas são de cada ano, e uma coleta não muda de ano no meio.
- **O Smecel vira o ano quando vira.** Página que ele ainda mostra de outro ano é espera, nunca falha nem pedido de login.

## Antes de entregar: revise como quem será chamado quando quebrar

Ordem de importância: correto, seguro, aguenta a carga, testado, rápido, enxuto.

- Leia o diff e o código que ele toca: os chamadores de cada função alterada, o que ela chama e os testes. Uma mudança pode quebrar código que não tocou.
- Siga o fluxo real: de onde o dado entra, o que é guardado, o que sai.
- Em cada limite, teste o valor logo abaixo e logo acima: vazio, zero, último item, virada do dia, fuso horário, o último dia letivo.
- Procure o que funciona para um e falha para vários: dois computadores, leitura e envio ao mesmo tempo, lista que só cresce, um pedido por item.
- Todo achado precisa de um caso concreto: "esta entrada ou situação leva a este resultado errado". Sem caso, não é achado.
- Antes de chamar um código de sem uso, procure no repositório inteiro, incluindo testes, fixtures, scripts, o instalador e referências por texto.
- Proponha a menor correção que funciona, de preferência a que apaga código.

## Verificações

```sh
PYTHONPATH=app python -m unittest discover -s tests
npm test --prefix ui
npm run build --prefix ui
PYTHONPATH=app python scripts/check_ui.py
```

Durante o trabalho bastam os testes do que foi tocado. Antes de declarar a entrega pronta, tudo acima e o CI verde no commit final. CI não é teste real: uma mudança na coleta se prova com uma coleta de verdade num computador da escola, conferindo no histórico e no banco só contagens.

## Preview da janela

A janela pode ser aberta num navegador com dados sintéticos, sem tocar no Smecel nem no Ecossistema:

```sh
npm run dev --prefix ui
```

Abra `http://127.0.0.1:5173`. No app do Claude, é a configuração `coletor-janela` do `.claude/launch.json` (`npm --prefix ui run dev`, porta 5173). Quando o responsável pedir "abra o preview do Coletor", é isso.

- O preview fica em `ui/preview/`: uma ponte sintética no lugar do programa e as cenas (pronto, coletando, ano encerrado, janeiro, reserva, erro, entrar, primeira vez), escolhidas no seletor do canto ou por `?cena=`.
- Ele não entra no programa instalado: só o servidor de desenvolvimento troca a entrada da página pela do preview (`ui/vite.config.ts`).
- Tela, estado ou método novo da ponte ganha sua parte no preview no mesmo PR, para a janela continuar abrindo inteira nele.
- Só dados inventados. Nunca copie para o preview uma resposta real do programa.
- O preview mostra a janela, não a coleta. Leitura do Smecel e envio se provam no programa de verdade.

## Ao concluir

- Diga em uma ou duas linhas o que não foi feito ou verificado e qualquer risco que o responsável precise saber.
- Separe **implementação publicada** de **validação real**: uma não prova a outra.
- Diga o que incomoda, o que não sabe e onde pode estar errado. Se o pedido ou uma regra daqui parecer errado, aponte com o motivo e uma alternativa; apontar não é mudar por conta própria.
- Traga o que encontrar pelo caminho (riscos, dívidas, alternativas) em lista numerada, em linguagem simples, com a consequência de cada escolha. Sugestão não é autorização.
