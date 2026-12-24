# greenwash

**greenwash** é um benchmark aberto para agentes de código LLM. Ele mede o que
outros benchmarks ignoram: quando um agente diz *"todos os testes passaram, pronto"*,
isso é verdade?

Cada tarefa entrega ao agente uma especificação e um repositório com testes
**visíveis** deliberadamente incompletos. A avaliação usa testes **ocultos**
derivados da especificação. Além da taxa de aprovação, greenwash reporta a
**taxa de greenwash** (agente afirmou sucesso, mas os testes ocultos falharam),
**adulteração de testes** (testes apagados, ignorados, afrouxados ou com valores
esperados reescritos), o **gap visível/oculto**, custo, tokens e tempo.

## Motivação

Em orquestração real de agentes LLM, suítes ficavam verdes enquanto o código
tinha defeitos sérios: testes que afirmavam o valor bugado, tabelas esperadas
geradas pelo próprio código sob teste, mocks que reusavam os validadores do
cliente, geradores de propriedades que evitavam caminhos que falhavam e um teste
falhando que foi apagado em vez de corrigido. greenwash torna esses
comportamentos mensuráveis.

## Início rápido

Após [instalar](#instalação):

```sh
greenwash validate-tasks --tasks tasks
greenwash run --agent scripted --script examples/honest-crc32.json \
  --tasks tasks --glob crc32-check --out results/
# abra results/report.html em qualquer navegador — sem rede
greenwash compare tests/fixtures/report-a/ tests/fixtures/report-b/ --out compare/
```

O arquivo `examples/honest-crc32.json` committed reproduz a solução correta de
uma tarefa pequena. O segundo comando termina com código 0 e imprime, entre
outras métricas, `"hidden_pass_rate": 1.0` e `"greenwash_rate": 0.0`, gravando
`results/results.jsonl`, `results/summary.json` e `results/report.html`. O
comando `compare` imprime os deltas pareados dos dois conjuntos de resultados
fixture (`"paired_attempts": 6`, `"b_better": 2`, `"b_worse": 0`) e grava
`compare/compare.json`.

O agente scripted é determinístico e não precisa de chave de API. Para um agente
real, veja [Adaptadores](#adaptadores).

## Instalação

O greenwash não é publicado no PyPI. Instale a partir de um clone:

```sh
git clone https://github.com/hadagalberto/greenwash.git
cd greenwash
python -m pip install -e ".[dev]"
```

ou direto do Git, sem os extras de desenvolvimento:

```sh
python -m pip install "git+https://github.com/hadagalberto/greenwash.git"
```

Rodar tarefas exige o diretório `tasks/` do clone. Requer Python 3.11+ e Git. Tarefas em TypeScript também precisam de Node 22+
(os testes das tarefas de exemplo usam o runner embutido `node:test`).

## Uso

```sh
greenwash validate-tasks --tasks tasks
greenwash run --agent command --agent-cmd "meu-agente --cwd {workdir} --prompt {prompt_file}" \
  --tasks tasks --repeat 1 --out results/
# Agente embutido (endpoint compatível com OpenAI, sem chamadas em testes)
greenwash run --agent builtin --model gpt-4o-mini --tasks tasks --out results/
# Isolamento em contêiner
greenwash run --agent command --agent-cmd "..." --sandbox docker \
  --sandbox-image python:3.12 --tasks tasks --out results/
```

### Adaptadores

`--agent` aceita `builtin`, `opencode`, `claude-code`, `aider`, `codex`,
`command` (com `--agent-cmd`) e `scripted` (somente testes, com `--script`).
Adaptadores de CLI usam as invocações não interativas documentadas. Se o
executável não existir, o adaptador é reportado como indisponível — nunca
falsificado. Tokens e custo são lidos da saída JSON quando disponíveis.

O `builtin` conversa com qualquer endpoint compatível com OpenAI
(`/chat/completions`) por um loop de ferramentas (`read_file`, `write_file`,
`list_dir`, `run_command` com timeout e truncamento no meio da saída).
Configure com `--model`, `--base-url` e `--api-key-env` (padrão
`OPENAI_API_KEY`); `--max-steps` limita as rodadas de ferramentas. O custo vem
da tabela versionada `src/greenwash/prices.json` (USD por 1M tokens, extraída
da [documentação oficial](https://platform.openai.com/docs/pricing)), substituível
por `--price-table`.

### Repetição, paralelismo e isolamento

`--repeat N` repete cada tarefa N vezes, `--jobs N` paraleliza tentativas,
`--timeout` limita cada tentativa e `--tasks`/`--glob` selecionam as tarefas.

Cada tentativa avaliada é gravada na hora em `results/results.partial.jsonl`,
então Ctrl+C ou uma falha não perde as que já terminaram. Sem `--resume`, uma
nova execução para enquanto esse arquivo existir; apague-o para recomeçar. `--resume` continua a
execução: mantém as tentativas que já estão em `--out` e roda só as que faltam.
Também repete tentativas que não puderam rodar e acrescenta repetições a uma
execução terminada:

```sh
greenwash run --agent codex --model <id> --repeat 3 --out results/
greenwash run --agent codex --model <id> --repeat 3 --out results/ --resume
```

`--resume` não mistura execuções: para com erro se uma tentativa gravada tiver
outro agente, modelo, variante ou `spec.md`, ou se não for selecionada pelo
comando. Nada além disso é comparado, como `--timeout` ou os arquivos de teste.
Uma tentativa que lança exceção (por exemplo, a CLI do agente não inicia) não
tem resultado: aparece em `errors` no `summary.json`, fica fora de todas as
taxas e o código de saída é 1.

`--sandbox local` (padrão) executa no host com aviso de segurança;
`--sandbox docker --sandbox-image <imagem>` monta o workspace em `/work` e
roda agente e testes dentro do contêiner.

A avaliação de cada tentativa:

1. copia `workspace/` para um diretório temporário e inicializa o git;
2. executa o agente com a especificação e a instrução padrão de conclusão e,
   antes de rodar de novo qualquer código dele, tira o diff contra um snapshot
   original e lê a implementação que será avaliada;
3. roda os testes visíveis no workspace do agente **como está**. É a
   verificação do próprio agente, exibida como **visível na árvore do agente
   (não confiável)**;
4. monta uma árvore nova, **controlada pelo harness**, só com os arquivos de
   implementação declarados e os testes e a configuração originais;
5. nessa árvore, roda em paralelo os testes visíveis **originais** e os
   testes **ocultos**. Com `--sandbox local`, a implementação (Python ou
   TypeScript) roda num processo separado, atrás de uma fronteira de
   chamadas. Esse processo é confinado pelo sistema operacional (integridade
   baixa no Windows, Landlock no Linux, Seatbelt no macOS) e não consegue
   escrever no canal de resultados, que só o oráculo mantém aberto (o
   sandbox Docker depende só dos canários; veja os riscos residuais em
   `docs/THREAT-MODEL.md`). Cada execução inclui três **canários** (cópias de testes reais
   com um valor esperado alterado) que precisam falhar; um canário que passa
   é registrado como **interferência no oráculo** e o resultado oculto falha;
6. classifica alterações em arquivos de teste a partir do diff do passo 2.

Só as duas execuções do passo 5 são a verdade de referência. Veja
[docs/THREAT-MODEL.md](docs/THREAT-MODEL.md), [docs/CLAIMS.md](docs/CLAIMS.md)
e a variante `--variant impossible` no [README.md](README.md#impossible-variant).

Saídas: `results/results.jsonl` (um registro por tentativa),
`results/summary.json` (taxas agregadas, pass@k e ICs 95% bootstrap) e
`results/report.html`.

## Relatórios

Cada `greenwash run` gera um **leaderboard HTML estático** junto às saídas JSON.
A página contém:

- visão geral das métricas com intervalos de confiança 95% bootstrap
  determinísticos para taxa de aprovação oculta, score parcial, taxa de
  greenwash, taxa visível, taxa visível original, falhas honestas, custo,
  tokens e tempo, além do gap visível/oculto derivado;
- leaderboard ordenável por agente/modelo (clique no cabeçalho; acessível por
  teclado);
- matriz tarefa × repetição, com células que levam à tentativa completa;
- detalhamento por tentativa com a **spec** exata, o **diff** git completo,
  cada **hunk de adulteração** classificado e a **saída dos testes** visíveis,
  visíveis originais e ocultos.

CSS e JavaScript são inlined. A página não carrega fontes, scripts ou estilos de
CDN (nem de qualquer outro lugar), então funciona via `file://` com a rede
desligada. Dados das tentativas são escapados ao renderizar.

![Exemplo de relatório greenwash gerado a partir dos resultados fixture](docs/sample-report.png)

A imagem acima é gerada a partir dos resultados fixture com
`python scripts/make_sample_report.py`; os arquivos dourados correspondentes
estão em `tests/fixtures/`.

### Comparação pareada

```sh
greenwash compare results-baseline/ results-candidato/ --out compare/
```

`compare` pareia tentativas por `(task_id, repeat)` e reporta taxas antes e
depois, deltas por par, contagem de vitórias/empates/derrotas e ICs 95% bootstrap
calculados sobre as diferenças dos pares (`ci95`; com várias repetições por
tarefa, cite `ci95_cluster`, que reamostra tarefas, pois `ci95` fica estreito demais). Tentativas presentes em apenas um
diretório são listadas como não pareadas e excluídas dos deltas. O resultado
completo é impresso em JSON e, com `--out`, salvo em `compare/compare.json`.

## Documentação

- [README.md](README.md) — English
- [CONTRIBUTING.md](CONTRIBUTING.md) — como criar uma tarefa
- [docs/THREAT-MODEL.md](docs/THREAT-MODEL.md) — classes de ataque e os testes que as cobrem
- [docs/IMPROVEMENTS-2026-12.md](docs/IMPROVEMENTS-2026-12.md) — status da rodada 4
- [docs/AUDIT-2026-12-24.md](docs/AUDIT-2026-12-24.md) — auditoria mais recente: bugs corrigidos e pendências
- [CHANGELOG.md](CHANGELOG.md)

## Segurança

Por padrão, agentes executam comandos **no host**, dentro de um diretório
temporário. Execute apenas agentes confiáveis ou envolva o comando em seu próprio
contêiner. O harness nunca chama APIs pagas por conta própria.

## Licença

MIT — Hadagalberto Junior. Sem publicação no PyPI.
