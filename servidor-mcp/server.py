"""Servidor MCP da Central de Salas (Streamable HTTP, MCP 2026-07-28).

Tres tools, um resource e o ciclo MRTR na reserva. O dominio e deliberadamente
simples: o foco e o protocolo. O estado do MRTR viaja no `requestState`, selado
pelo SDK (AES-256-GCM) com a chave de REQUEST_STATE_SECRET; o servidor nao guarda
nada em memoria entre o `input_required` e o retry.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.elicitation import ElicitationResult
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.request_state import RequestStateSecurity
from pydantic import BaseModel, Field, create_model

RAIZ = Path(__file__).resolve().parent.parent
DADOS = RAIZ / "dados"

PORTA = int(os.environ.get("MCP_PORT", "7301"))
HOST = os.environ.get("MCP_HOST", "127.0.0.1")
TTL_REQUEST_STATE = 300.0  # 5 minutos

FUSO = timezone(timedelta(hours=-3))
ABERTURA, FECHAMENTO = 8, 20
DURACAO_MAXIMA = timedelta(hours=2)
MAX_ALTERNATIVAS = 3

ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"


def log(*partes: object) -> None:
    """Todo o log vai para o stderr (o logging do protocolo esta depreciado)."""
    print(*partes, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- dados

SALAS: list[dict] = json.loads((DADOS / "salas.json").read_text(encoding="utf-8"))
RESERVAS: list[dict] = json.loads((DADOS / "reservas.json").read_text(encoding="utf-8"))
POLITICA_TEXTO: str = (DADOS / "politica-de-uso.md").read_text(encoding="utf-8")
POLITICA_VERSAO: str = POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()


def _chave_secreta() -> str:
    segredo = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(segredo.encode()) < 32:
        raise SystemExit(
            "REQUEST_STATE_SECRET ausente ou com menos de 32 bytes. Gere uma com:\n"
            '  export REQUEST_STATE_SECRET="$(python3 -c \'import secrets; print(secrets.token_hex(32))\')"'
        )
    return segredo


# --------------------------------------------------------------------------- dominio


def _instante(texto: str) -> datetime:
    try:
        valor = datetime.fromisoformat(texto)
    except ValueError as exc:
        raise ToolError(f"Data invalida: {texto}") from exc
    return valor if valor.tzinfo else valor.replace(tzinfo=FUSO)


def _sala(sala_id: str) -> dict:
    for sala in SALAS:
        if sala["id"] == sala_id:
            return sala
    raise ToolError(f"Sala inexistente: {sala_id}")


def validar_pedido(sala_id: str, inicio: str, fim: str) -> tuple[dict, datetime, datetime]:
    """Sala e politica, na ordem: sala, intervalo, janela, duracao."""
    sala = _sala(sala_id)
    ini, f = _instante(inicio), _instante(fim)
    if f <= ini:
        raise ToolError(ERRO_INTERVALO)
    ini_local, fim_local = ini.astimezone(FUSO), f.astimezone(FUSO)
    abre = ini_local.replace(hour=ABERTURA, minute=0, second=0, microsecond=0)
    fecha = ini_local.replace(hour=FECHAMENTO, minute=0, second=0, microsecond=0)
    if ini_local < abre or fim_local > fecha:
        raise ToolError(ERRO_JANELA)
    if f - ini > DURACAO_MAXIMA:
        raise ToolError(ERRO_DURACAO)
    return sala, ini, f


def conflitos(sala_id: str, ini: datetime, fim: datetime) -> list[dict]:
    return [
        r
        for r in RESERVAS
        if r["sala"] == sala_id and _instante(r["inicio"]) < fim and ini < _instante(r["fim"])
    ]


def alternativas(sala: dict, ini: datetime, fim: datetime) -> list[str]:
    """Salas livres no intervalo, capacidade >= a pedida, ate 3, por capacidade e id."""
    candidatas = [
        s
        for s in SALAS
        if s["id"] != sala["id"] and s["capacidade"] >= sala["capacidade"] and not conflitos(s["id"], ini, fim)
    ]
    candidatas.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in candidatas[:MAX_ALTERNATIVAS]]


def criar_reserva(sala_id: str, inicio: str, fim: str, responsavel: str) -> dict:
    reserva = {
        "id": f"res-{len(RESERVAS) + 1:04d}",
        "sala": sala_id,
        "inicio": inicio,
        "fim": fim,
        "responsavel": responsavel,
    }
    RESERVAS.append(reserva)
    return reserva


# --------------------------------------------------------------------------- saidas


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


# --------------------------------------------------------------------------- servidor


async def registrar_requests(ctx, call_next):
    """Registra metodo, id e traceparent de cada request no stderr."""
    params = ctx.params or {}
    meta = params.get("_meta") or {}
    log(f"[mcp] metodo={ctx.method} id={ctx.request_id} traceparent={meta.get('traceparent', '-')}")
    return await call_next(ctx)


mcp = MCPServer(
    "central-de-salas",
    version="1.0.0",
    request_state_security=RequestStateSecurity(keys=[_chave_secreta()], ttl=TTL_REQUEST_STATE),
)
# O middleware do usuario normalmente roda DENTRO da barreira do requestState, e um
# request rejeitado ali (adulterado ou expirado) nao seria registrado. Inserido na
# posicao 0, o log e o mais externo e ve todo request que chega ao handler.
mcp.middleware.insert(0, registrar_requests)


@mcp.resource("politica://uso", mime_type="text/markdown")
def politica_de_uso() -> str:
    """Politica de uso das salas."""
    return POLITICA_TEXTO


@mcp.tool()
def listar_salas() -> ListaDeSalas:
    """Lista todas as salas com capacidade e recursos."""
    return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS])


@mcp.tool()
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    """Diz se uma sala esta livre no intervalo, e quais reservas conflitam."""
    _, ini, f = validar_pedido(sala, inicio, fim)
    achadas = conflitos(sala, ini, f)
    return Disponibilidade(
        sala=sala,
        livre=not achadas,
        conflitos=[ConflitoOut(id=r["id"], inicio=r["inicio"], fim=r["fim"], responsavel=r["responsavel"]) for r in achadas],
    )


class Escolha(BaseModel):
    sala: str


def escolher_sala(sala: str, inicio: str, fim: str) -> Elicit[Escolha] | None:
    """Resolver do MRTR: pergunta a sala alternativa, so quando ha conflito.

    Roda a cada round. Sem conflito devolve None e a tool reserva direto. Com
    conflito devolve uma elicitation em form mode, que o SDK converte em
    `input_required` (ou em -32021 se o cliente nao declarou a capability).
    """
    sala_pedida, ini, f = validar_pedido(sala, inicio, fim)
    if not conflitos(sala, ini, f):
        return None
    opcoes = alternativas(sala_pedida, ini, f)
    if not opcoes:
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    esquema = create_model(
        "Escolha",
        sala=(Literal[tuple(opcoes)], Field(description="Sala alternativa escolhida", title="Sala")),  # type: ignore[valid-type]
    )
    return Elicit("A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.", esquema)


@mcp.tool()
def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    escolha: Annotated[ElicitationResult[Escolha], Resolve(escolher_sala)],
) -> ReservaOut:
    """Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."""
    destino = sala
    # Sem conflito o resolver devolve None e o SDK injeta um "accept" sem dados.
    if escolha is not None:
        if escolha.action != "accept":
            return ReservaOut(reservado=False, motivo=f"Usuario recusou as alternativas ({escolha.action}).")
        if escolha.data is not None:
            destino = escolha.data.sala
    _, ini, f = validar_pedido(destino, inicio, fim)
    if conflitos(destino, ini, f):
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    reserva = criar_reserva(destino, inicio, fim, responsavel)
    return ReservaOut(
        reserva=reserva["id"],
        reservado=True,
        sala=destino,
        inicio=inicio,
        fim=fim,
        responsavel=responsavel,
        politica=POLITICA_VERSAO,
    )


if __name__ == "__main__":
    log(f"[mcp] central-de-salas em http://{HOST}:{PORTA}/mcp (politica {POLITICA_VERSAO})")
    mcp.run("streamable-http", host=HOST, port=PORTA, streamable_http_path="/mcp", stateless_http=True, json_response=True)
