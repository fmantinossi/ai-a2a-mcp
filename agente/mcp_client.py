"""Cliente MCP cru do agente (o agente como host MCP).

Fala JSON-RPC sobre Streamable HTTP com o servidor MCP, sem sessao: cada request
carrega o `_meta` completo (versao, capabilities, traceparent) e os headers que o
transporte espelha do corpo. Nao usa o cliente do SDK de proposito: o callback de
elicitation do SDK responderia a pergunta sozinho e o `input_required` nunca
chegaria ao cliente A2A. Aqui o agente enxerga a resposta crua.

O `requestState` e opaco: este modulo so o repassa, nunca o abre.
"""

from __future__ import annotations

import itertools
import secrets
import sys
from typing import Any

import httpx

PROTOCOLO = "2026-07-28"
CAPABILITIES = {"elicitation": {"form": {}}}
CLIENT_INFO = {"name": "agente-central-de-salas", "version": "1.0.0"}


def log(*partes: object) -> None:
    print(*partes, file=sys.stderr, flush=True)


class ErroMcp(Exception):
    """Erro de protocolo JSON-RPC devolvido pelo servidor MCP."""

    def __init__(self, codigo: int, mensagem: str, dados: Any = None) -> None:
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem
        self.dados = dados


def novo_traceparent(trace_id: str) -> str:
    """Mesmo trace-id da Task, span-id novo a cada request."""
    return f"00-{trace_id}-{secrets.token_hex(8)}-01"


class ClienteMcp:
    def __init__(self, url: str) -> None:
        self._url = url
        self._http = httpx.AsyncClient(timeout=30.0)
        self._ids = itertools.count(1)  # id novo a cada request, inclusive no retry do MRTR
        self._tools: dict[str, dict] | None = None

    async def fechar(self) -> None:
        await self._http.aclose()

    async def _requisitar(self, metodo: str, params: dict, trace_id: str, nome: str | None = None) -> dict:
        corpo = {
            "jsonrpc": "2.0",
            "id": next(self._ids),
            "method": metodo,
            "params": {
                **params,
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": PROTOCOLO,
                    "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
                    "io.modelcontextprotocol/clientCapabilities": CAPABILITIES,
                    "traceparent": novo_traceparent(trace_id),
                },
            },
        }
        cabecalhos = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOLO,
            "Mcp-Method": metodo,
        }
        if nome is not None:
            cabecalhos["Mcp-Name"] = nome
        log(f"[agente->mcp] metodo={metodo} id={corpo['id']} traceparent={corpo['params']['_meta']['traceparent']}")
        resposta = await self._http.post(self._url, json=corpo, headers=cabecalhos)
        dados = resposta.json()
        if "error" in dados:
            erro = dados["error"]
            raise ErroMcp(erro.get("code", -32603), erro.get("message", ""), erro.get("data"))
        return dados["result"]

    async def descobrir_tools(self, trace_id: str) -> dict[str, dict]:
        """tools/list antes da primeira chamada; o resultado fica em cache no processo."""
        if self._tools is None:
            resultado = await self._requisitar("tools/list", {}, trace_id)
            self._tools = {t["name"]: t for t in resultado.get("tools", [])}
        return self._tools

    async def versao_da_politica(self, trace_id: str) -> str:
        """Le o resource politica://uso e extrai a versao declarada na primeira linha."""
        uri = "politica://uso"
        resultado = await self._requisitar("resources/read", {"uri": uri}, trace_id, nome=uri)
        texto = resultado["contents"][0]["text"]
        primeira = texto.splitlines()[0]
        return primeira.split(":", 1)[1].strip()

    async def chamar_tool(
        self,
        nome: str,
        argumentos: dict,
        trace_id: str,
        input_responses: dict | None = None,
        request_state: str | None = None,
    ) -> dict:
        """tools/call. Devolve o resultado cru: `complete` ou `input_required`."""
        tools = await self.descobrir_tools(trace_id)
        if nome not in tools:
            raise ErroMcp(-32602, f"Tool nao anunciada pelo servidor: {nome}")
        params: dict[str, Any] = {"name": nome, "arguments": argumentos}
        if input_responses is not None:
            params["inputResponses"] = input_responses
        if request_state is not None:
            params["requestState"] = request_state
        return await self._requisitar("tools/call", params, trace_id, nome=nome)
