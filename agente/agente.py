"""Agente da Central de Salas: servidor A2A por fora, host MCP por dentro.

Sem LLM: o pedido tem formato fixo e a decisao e por regra. O agente traduz
protocolo e nao implementa regra de sala: conflito, politica e alternativas sao
do servidor MCP.

A PONTE esta em `Agente._aplicar_resultado` (input_required do MCP vira
TASK_STATE_INPUT_REQUIRED e o requestState e guardado na Task) e em
`Agente._continuar` (o requestState volta ao servidor MCP em um tools/call novo,
com id novo).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_client import ClienteMcp, ErroMcp

PORTA = int(os.environ.get("AGENT_PORT", "7300"))
HOST = os.environ.get("AGENT_HOST", "127.0.0.1")
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
URL_PUBLICA = os.environ.get("AGENT_PUBLIC_URL")  # padrao: derivado do Host da request

SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
COMPLETED = "TASK_STATE_COMPLETED"
CANCELED = "TASK_STATE_CANCELED"
FAILED = "TASK_STATE_FAILED"
TERMINAIS = {COMPLETED, CANCELED, FAILED}

# Codigos JSON-RPC / A2A
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602
TASK_NOT_FOUND, UNSUPPORTED_OPERATION = -32001, -32004

TOOL_RESERVA = "reservar_sala"
CAMPOS_PEDIDO = ("sala", "inicio", "fim", "responsavel")
FORMATO = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"


def log(*partes: object) -> None:
    print(*partes, file=sys.stderr, flush=True)


class ErroA2A(Exception):
    def __init__(self, codigo: int, mensagem: str) -> None:
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem


# --------------------------------------------------------------------------- Task


@dataclass
class Pausa:
    """Estado da pausa, ligado a UMA Task. Privado: nunca sai pelo A2A.

    O `request_state` e opaco: guardado e ecoado, nunca aberto.
    """

    argumentos: dict
    chave: str
    request_state: str
    alternativas: list[str]


@dataclass
class Task:
    id: str
    context_id: str
    trace_id: str
    estado: str = SUBMITTED
    mensagem_status: dict | None = None
    historico: list[dict] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)
    pausa: Pausa | None = None
    trava: asyncio.Lock = field(default_factory=asyncio.Lock)

    def para_a2a(self) -> dict:
        status: dict[str, Any] = {"state": self.estado}
        if self.mensagem_status:
            status["message"] = self.mensagem_status
        return {
            "id": self.id,
            "contextId": self.context_id,
            "status": status,
            "history": list(self.historico),
            "artifacts": list(self.artifacts),
        }


def _id(prefixo: str) -> str:
    return f"{prefixo}-{secrets.token_hex(6)}"


def _texto_da_mensagem(mensagem: dict) -> str:
    return " ".join(p.get("text", "") for p in mensagem.get("parts", []) if isinstance(p, dict)).strip()


def _trace_id(traceparent: str | None) -> str:
    """Extrai o trace-id do header `traceparent` do cliente A2A; sem header, gera um."""
    if traceparent:
        partes = traceparent.strip().split("-")
        if len(partes) == 4 and re.fullmatch(r"[0-9a-f]{32}", partes[1]) and partes[1] != "0" * 32:
            return partes[1]
    return secrets.token_hex(16)


def _parse_pedido(texto: str) -> dict | None:
    """`reservar sala=.. inicio=.. fim=.. responsavel=..`. O nome pode ter espacos."""
    m = re.fullmatch(r"reservar\s+(.+)", texto.strip(), flags=re.DOTALL)
    if not m:
        return None
    corpo = m.group(1)
    achados = list(re.finditer(r"(?:^|\s)(\w+)=", corpo))
    pares: dict[str, str] = {}
    for i, a in enumerate(achados):
        fim = achados[i + 1].start() if i + 1 < len(achados) else len(corpo)
        pares[a.group(1)] = corpo[a.end() : fim].strip()
    if not all(pares.get(c) for c in CAMPOS_PEDIDO):
        return None
    return {c: pares[c] for c in CAMPOS_PEDIDO}


def _parse_escolha(texto: str) -> str | None:
    m = re.fullmatch(r"escolha=(\S+)", texto.strip())
    return m.group(1) if m else None


def _texto_do_resultado(resultado: dict) -> str:
    return " ".join(b.get("text", "") for b in resultado.get("content", []) if isinstance(b, dict)).strip()


# --------------------------------------------------------------------------- agente


class Agente:
    def __init__(self, mcp: ClienteMcp) -> None:
        self.mcp = mcp
        self.tasks: dict[str, Task] = {}  # estado das Tasks: em memoria, por id

    # -- helpers de Task ------------------------------------------------------

    def _msg_agente(self, task: Task, texto: str) -> dict:
        return {
            "messageId": _id("msg"),
            "role": "ROLE_AGENT",
            "parts": [{"text": texto}],
            "taskId": task.id,
            "contextId": task.context_id,
        }

    def _status(self, task: Task, estado: str, texto: str | None = None) -> None:
        """Transicao de estado. Estado terminal e definitivo."""
        if task.estado in TERMINAIS:
            raise ErroA2A(UNSUPPORTED_OPERATION, f"Task {task.id} ja esta em estado terminal ({task.estado})")
        task.estado = estado
        if texto is None:
            task.mensagem_status = None
            return
        mensagem = self._msg_agente(task, texto)
        task.mensagem_status = mensagem
        task.historico.append(mensagem)

    # -- A2A: SendMessage / GetTask ------------------------------------------

    async def send_message(self, params: dict, traceparent: str | None) -> dict:
        mensagem = params.get("message")
        if not isinstance(mensagem, dict) or not isinstance(mensagem.get("parts"), list):
            raise ErroA2A(INVALID_PARAMS, "message com parts e obrigatorio")
        texto = _texto_da_mensagem(mensagem)
        task_id = mensagem.get("taskId")

        if task_id:
            task = self.tasks.get(task_id)
            if task is None:
                raise ErroA2A(TASK_NOT_FOUND, f"Task nao encontrada: {task_id}")
            async with task.trava:
                if task.estado in TERMINAIS:
                    raise ErroA2A(UNSUPPORTED_OPERATION, f"Task {task.id} ja esta em estado terminal ({task.estado})")
                if task.estado != INPUT_REQUIRED or task.pausa is None:
                    raise ErroA2A(UNSUPPORTED_OPERATION, f"Task {task.id} nao aguarda entrada ({task.estado})")
                task.historico.append({**mensagem, "contextId": task.context_id})
                await self._continuar(task, texto)
            return {"task": task.para_a2a()}

        task = Task(id=_id("task"), context_id=mensagem.get("contextId") or _id("ctx"), trace_id=_trace_id(traceparent))
        self.tasks[task.id] = task
        async with task.trava:
            task.historico.append({**mensagem, "contextId": task.context_id})
            await self._iniciar(task, texto)
        return {"task": task.para_a2a()}

    def get_task(self, params: dict) -> dict:
        task = self.tasks.get(str(params.get("id", "")))
        if task is None:
            raise ErroA2A(TASK_NOT_FOUND, f"Task nao encontrada: {params.get('id')}")
        return {"task": task.para_a2a()}

    # -- fluxo ------------------------------------------------------------------

    async def _iniciar(self, task: Task, texto: str) -> None:
        pedido = _parse_pedido(texto)
        if pedido is None:
            self._status(task, FAILED, f"Pedido invalido. Formato esperado: {FORMATO}")
            return
        self._status(task, WORKING)
        try:
            resultado = await self.mcp.chamar_tool(TOOL_RESERVA, pedido, task.trace_id)
            await self._aplicar_resultado(task, pedido, resultado)
        except ErroMcp as e:
            self._status(task, FAILED, e.mensagem)
        except httpx.HTTPError as e:
            self._status(task, FAILED, f"Servidor MCP indisponivel: {type(e).__name__}")

    async def _continuar(self, task: Task, texto: str) -> None:
        pausa = task.pausa
        assert pausa is not None
        escolha = _parse_escolha(texto)
        if escolha == "recusar":
            resposta = {"action": "decline"}
        elif escolha in pausa.alternativas:
            resposta = {"action": "accept", "content": {"sala": escolha}}
        else:
            # Escolha invalida: a Task continua pausada e repete as alternativas.
            self._status(task, INPUT_REQUIRED, "alternativas: " + ", ".join(pausa.alternativas))
            return
        self._status(task, WORKING)
        try:
            # A PONTE, volta: repete o tools/call original com id de JSON-RPC novo
            # (o cliente MCP gera um id a cada request), inputResponses com a mesma
            # chave de inputRequests e o requestState ecoado sem modificacao.
            resultado = await self.mcp.chamar_tool(
                TOOL_RESERVA,
                pausa.argumentos,
                task.trace_id,
                input_responses={pausa.chave: resposta},
                request_state=pausa.request_state,
            )
            task.pausa = None
            await self._aplicar_resultado(task, pausa.argumentos, resultado)
        except ErroMcp as e:
            task.pausa = None
            self._status(task, FAILED, e.mensagem)
        except httpx.HTTPError as e:
            task.pausa = None
            self._status(task, FAILED, f"Servidor MCP indisponivel: {type(e).__name__}")

    async def _aplicar_resultado(self, task: Task, pedido: dict, resultado: dict) -> None:
        tipo = resultado.get("resultType", "complete")

        if tipo == "input_required":
            # A PONTE, ida: o input_required do MCP vira TASK_STATE_INPUT_REQUIRED.
            # O requestState fica na Task, fora de qualquer resposta A2A.
            pedidos = resultado.get("inputRequests") or {}
            chave = next(iter(pedidos))
            esquema = pedidos[chave]["params"]["requestedSchema"]["properties"]["sala"]
            alternativas = esquema.get("enum") or ([esquema["const"]] if "const" in esquema else [])
            task.pausa = Pausa(
                argumentos=pedido,
                chave=chave,
                request_state=resultado["requestState"],
                alternativas=list(alternativas),
            )
            self._status(task, INPUT_REQUIRED, "alternativas: " + ", ".join(alternativas))
            return

        if resultado.get("isError"):
            self._status(task, FAILED, _texto_do_resultado(resultado))
            return

        dados = resultado.get("structuredContent") or {}
        if dados.get("reservado") is False:
            self._status(task, CANCELED, "Reserva cancelada: alternativas recusadas.")
            return

        politica = await self.mcp.versao_da_politica(task.trace_id)
        reserva = {
            "reserva": dados.get("reserva"),
            "sala": dados.get("sala"),
            "inicio": dados.get("inicio"),
            "fim": dados.get("fim"),
            "responsavel": dados.get("responsavel"),
            "politica": politica,
        }
        task.artifacts.append(
            {"artifactId": _id("art"), "name": "reserva", "parts": [{"text": json.dumps(reserva)}]}
        )
        self._status(task, COMPLETED, f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}.")


# --------------------------------------------------------------------------- HTTP


def card(base: str) -> dict:
    return {
        "name": "Central de Salas",
        "description": "Reserva salas de reuniao da Hill Valley Tech.",
        "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
        "version": "1.0.0",
        "supportedInterfaces": [{"url": f"{base}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
        "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "reservar-sala",
                "name": "Reservar sala",
                "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
                "tags": ["salas", "agenda"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
                "examples": [
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                    "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            }
        ],
    }


def criar_app(agente: Agente) -> Starlette:
    async def agent_card(request: Request) -> JSONResponse:
        base = URL_PUBLICA or f"{request.url.scheme}://{request.headers.get('host', f'{HOST}:{PORTA}')}"
        return JSONResponse(card(base.rstrip("/")))

    async def a2a(request: Request) -> JSONResponse:
        try:
            corpo = await request.json()
        except ValueError:
            return _erro(None, PARSE_ERROR, "JSON invalido")
        if not isinstance(corpo, dict) or corpo.get("jsonrpc") != "2.0" or "method" not in corpo:
            return _erro(corpo.get("id") if isinstance(corpo, dict) else None, INVALID_REQUEST, "Request invalido")
        rid, metodo = corpo.get("id"), corpo["method"]
        params = corpo.get("params") or {}
        traceparent = request.headers.get("traceparent")
        log(f"[a2a] metodo={metodo} id={rid} traceparent={traceparent or '-'}")
        try:
            if metodo == "SendMessage":
                resultado = await agente.send_message(params, traceparent)
            elif metodo == "GetTask":
                resultado = agente.get_task(params)
            else:
                return _erro(rid, METHOD_NOT_FOUND, f"Metodo nao suportado: {metodo}")
        except ErroA2A as e:
            return _erro(rid, e.codigo, e.mensagem)
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": resultado})

    @asynccontextmanager
    async def ciclo(_: Starlette):
        yield
        await agente.mcp.fechar()

    return Starlette(
        routes=[
            Route("/.well-known/agent-card.json", agent_card, methods=["GET"]),
            Route("/a2a", a2a, methods=["POST"]),
        ],
        lifespan=ciclo,
    )


def _erro(rid: Any, codigo: int, mensagem: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": codigo, "message": mensagem}})


app = criar_app(Agente(ClienteMcp(MCP_URL)))

if __name__ == "__main__":
    log(f"[a2a] Central de Salas em http://{HOST}:{PORTA}/a2a (MCP em {MCP_URL})")
    uvicorn.run(app, host=HOST, port=PORTA, log_level="warning")
