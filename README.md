# A Ponte: um agente A2A com MCP por dentro

Central de Salas da Hill Valley Tech. Dois processos separados, em Python:

- `servidor-mcp/server.py`: servidor MCP (SDK oficial `mcp` v2, revisao `2026-07-28`) em Streamable HTTP, porta `7301`, endpoint `/mcp`. Tres tools, um resource e o ciclo MRTR na reserva.
- `agente/`: agente que e host MCP por dentro (`mcp_client.py`) e servidor A2A v1.0 por fora (`agente.py`), porta `7300`, endpoint `/a2a`, card em `/.well-known/agent-card.json`. Sem LLM.

## Como rodar

Precisa de Python 3.10 ou superior (testado com 3.13). A partir de um clone limpo:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install .            # instala as dependencias travadas do pyproject.toml

# chave de integridade do requestState (minimo 32 bytes). Gere a sua, nunca commite o valor:
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
```

Terminal 1, servidor MCP (o stderr dele e o instrumento de depuracao, deixe visivel):

```bash
source .venv/bin/activate
export REQUEST_STATE_SECRET=...   # a mesma chave da sua sessao
python servidor-mcp/server.py
```

Terminal 2, agente:

```bash
source .venv/bin/activate
python agente/agente.py
```

Terminal 3, validador (suba os dois processos do zero antes: reservas criadas mudam o resultado da execucao seguinte):

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Variaveis opcionais, com os padroes entre parenteses: `MCP_HOST` (`127.0.0.1`), `MCP_PORT` (`7301`), `AGENT_HOST` (`127.0.0.1`), `AGENT_PORT` (`7300`), `MCP_URL` (`http://127.0.0.1:7301/mcp`), `AGENT_PUBLIC_URL` (derivada do header `Host`).

Para reiniciar o servidor MCP sem invalidar `requestState` em voo, reexporte a **mesma** `REQUEST_STATE_SECRET`. Sem ela o servidor recusa subir.

## Onde a ponte acontece

No arquivo `agente/agente.py`. O `input_required` do MCP vira `TASK_STATE_INPUT_REQUIRED` em `Agente._aplicar_resultado` (por volta da linha 265): o agente le o unico `inputRequests`, guarda a chave, o `requestState` e as alternativas em um objeto `Pausa` preso aquela Task, e devolve ao cliente A2A so a linha `alternativas: a, b`. O `requestState` volta ao servidor em `Agente._continuar` (por volta da linha 232): a mensagem `escolha=<valor>` vira `inputResponses` com a mesma chave, e o `tools/call` original e repetido com o `requestState` ecoado sem modificacao e com um id de JSON-RPC novo (`ClienteMcp` incrementa o id a cada request). O agente usa um cliente MCP cru sobre `httpx`, e nao o cliente do SDK com callback de elicitation, justamente para enxergar o `input_required` e nao responder a pergunta sozinho. No servidor, o lado correspondente e o resolver `escolher_sala` em `servidor-mcp/server.py`, que devolve a elicitation em vez de perguntar de forma sincrona.

## Decisoes tecnicas

- **Protecao do `requestState`.** Usa o utilitario do SDK, `RequestStateSecurity(keys=[...])`: AES-256-GCM com chave derivada por HKDF-SHA256. E assinado e cifrado, e o SDK ainda amarra o token ao metodo, ao nome da tool e a um digest dos argumentos, ao audience e a expiracao. Qualquer adulteracao do token, ou do pedido que o acompanha, resulta em `-32602` ("Invalid or expired requestState"). Por isso argumentos adulterados no retry sao rejeitados em vez de entrarem em vigor.
- **Chave.** Vem de `REQUEST_STATE_SECRET`. O servidor nao sobe sem ela, ou com menos de 32 bytes. Nao ha segredo no codigo.
- **Validade.** 5 minutos (`TTL_REQUEST_STATE = 300`). O enunciado aceita de 5 a 30.
- **Sem estado no servidor.** Entre o `input_required` e o retry o servidor MCP nao guarda nada: o estado viaja no `requestState`. Como a chave vem do ambiente, o retry continua valido depois de reiniciar o processo (testado com `curl`).
- **Sem sessao.** O servidor roda com `stateless_http=True` e valida o `_meta` em todo request. O agente declara `{"elicitation": {"form": {}}}` e os headers `MCP-Protocol-Version`, `Mcp-Method` e `Mcp-Name` em cada request.
- **Estado das Tasks.** Em memoria, em um dicionario `id -> Task` dentro do processo do agente (`Agente.tasks`). Cada Task carrega a sua propria `Pausa`, entao duas Tasks pausadas ao mesmo tempo nao trocam de `requestState`. Nao sobrevive a restart do agente, o que o enunciado permite.
- **Traceparent.** O trace-id do header `traceparent` do cliente A2A e guardado na Task e reutilizado, com span-id novo, em todo request MCP daquela Task. O servidor registra metodo, id e `traceparent` no stderr, com o log inserido como o middleware mais externo para tambem ver requests rejeitados pela verificacao do `requestState`.
- **Regra de dominio so no servidor.** O agente nao conhece salas, politica nem alternativas. Ele so traduz protocolo.
- **Determinismo.** Nenhuma dependencia de SDK de LLM; o pedido e o `escolha=` tem formato fixo.

## Saida do validador

Execucao com os dois processos recem-iniciados, codigo de saida 0:

```
trace-id desta execucao: 65ac02aea9959fc45097bfcc93ee5f31
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
