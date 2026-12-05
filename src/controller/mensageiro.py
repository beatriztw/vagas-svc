"""Rotas do mensageiro do Telegram (`/interno/mensageiro`, com Bearer próprio).

O service `mensageiro` do stack claude-pi lê os chats e escreve aqui; o Telegram nunca chama esta API. O token é
outro que o do worker de IA (`VAGAS_MENSAGEIRO_TOKEN_FILE`): um vazado não abre a fila do outro. Sem token
configurado as rotas respondem 503 e a app segue de pé. O servidor não loga chat_id, código nem texto de mensagem.
"""

import hmac
import os
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from src.controller.candidaturas import exigir_json
from src.model.mensageiro import MAX_TEXTO, Mensagem, Pareamento, Timer, TimerNaoAtivo
from src.service.mensageiro_service import (
    MAX_TIMERS_VENCIDOS,
    MAX_URLS_POR_REGISTRO,
    MensageiroService,
    PessoaSemPareamento,
)

PREFIXO = "/interno/mensageiro"
SEM_CACHE = {"Cache-Control": "no-store"}


def token_do_mensageiro() -> str | None:
    """O arquivo de VAGAS_MENSAGEIRO_TOKEN_FILE ou, na falta dele, VAGAS_MENSAGEIRO_TOKEN. Vazio é None."""
    arquivo = os.environ.get("VAGAS_MENSAGEIRO_TOKEN_FILE")
    if arquivo:
        try:
            with open(arquivo, encoding="utf-8") as f:
                token = f.read().strip()
        except (OSError, UnicodeDecodeError):
            token = ""
        if token:
            return token
    return os.environ.get("VAGAS_MENSAGEIRO_TOKEN", "").strip() or None


def exigir_mensageiro(request: Request, response: Response) -> None:
    """503 sem token configurado; 401 (com WWW-Authenticate) sem Bearer ou com token errado."""
    esperado = token_do_mensageiro()
    if esperado is None:
        raise HTTPException(503, "Token do mensageiro não configurado", headers=SEM_CACHE)
    esquema, _, enviado = request.headers.get("authorization", "").partition(" ")
    if esquema.lower() != "bearer" or not hmac.compare_digest(enviado.strip().encode(), esperado.encode()):
        raise HTTPException(401, "Token inválido", headers={**SEM_CACHE, "WWW-Authenticate": "Bearer"})
    response.headers["Cache-Control"] = "no-store"


class PareamentoJson(BaseModel):
    model_config = ConfigDict(extra="forbid")

    codigo: str = Field(min_length=1, max_length=64)
    chat_id: StrictInt


class AvisoJson(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ativo: StrictBool


class RegistroAvisosJson(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pessoa_id: StrictInt
    vaga_urls: list[str] = Field(min_length=1, max_length=MAX_URLS_POR_REGISTRO)
    estado: Literal["enviado", "silenciado"]


class MensagemJson(BaseModel):
    model_config = ConfigDict(extra="forbid")

    direcao: Literal["entrada", "saida"]
    texto: str = Field(min_length=1, max_length=MAX_TEXTO)


class DisparadoJson(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Data ISO 8601 com fuso, conferida no serviço (até 90 dias à frente).
    reagendar_para: str | None = None
    dados: dict[str, Any] | None = None


def timer_json(t: Timer) -> dict:
    return {
        "id": t.id,
        "pessoa_id": t.pessoa_id,
        "tipo": t.tipo.value,
        "vence_em": t.vence_em.isoformat(),
        "dados": t.dados,
        "estado": t.estado.value,
        "criado_em": t.criado_em.isoformat(),
    }


def pareamento_json(p: Pareamento) -> dict:
    return {
        "pessoa_id": p.pessoa_id,
        "chat_id": p.chat_id,
        "pareado_em": p.pareado_em.isoformat(),
        "aviso_ativo": p.aviso_ativo,
        "nota_minima": p.nota_minima,
    }


def _mensagem(m: Mensagem) -> dict:
    return {"id": m.id, "direcao": m.direcao.value, "texto": m.texto, "criada_em": m.criada_em.isoformat()}


def da_pareada(chamar):
    """Pessoa sem chat pareado (ou que não existe mais) é 404: o mensageiro só fala com quem pareou."""
    try:
        return chamar()
    except PessoaSemPareamento:
        raise HTTPException(404, "Pessoa sem chat pareado", headers=SEM_CACHE) from None


def criar_router_mensageiro(servico: MensageiroService) -> APIRouter:
    """Rotas de todas as pessoas (como a fila do worker): a pessoa vem do pareamento do chat, nunca da pessoa da
    requisição. Escritas exigem também o Content-Type JSON (`/interno` fica fora da proteção do app)."""
    router = APIRouter(prefix=PREFIXO, include_in_schema=False, dependencies=[Depends(exigir_mensageiro)])
    escrita = [Depends(exigir_json)]

    @router.post("/pareamentos", dependencies=escrita)
    def parear(corpo: PareamentoJson) -> dict:
        pareamento = servico.parear(corpo.codigo, corpo.chat_id)
        if pareamento is None:
            raise HTTPException(404, "Código inválido ou vencido", headers=SEM_CACHE)
        return pareamento_json(pareamento)

    @router.get("/chats/{chat_id}")
    def do_chat(chat_id: int) -> dict:
        pareamento = servico.do_chat(chat_id)
        if pareamento is None:
            raise HTTPException(404, "Chat não pareado", headers=SEM_CACHE)
        return pareamento_json(pareamento)

    @router.put("/chats/{chat_id}/aviso", dependencies=escrita)
    def definir_aviso(chat_id: int, corpo: AvisoJson) -> dict:
        pareamento = servico.definir_aviso(chat_id, corpo.ativo)
        if pareamento is None:
            raise HTTPException(404, "Chat não pareado", headers=SEM_CACHE)
        return pareamento_json(pareamento)

    @router.delete("/chats/{chat_id}", status_code=204, dependencies=escrita)
    def desparear(chat_id: int) -> Response:
        if not servico.desparear_chat(chat_id):
            raise HTTPException(404, "Chat não pareado", headers=SEM_CACHE)
        return Response(status_code=204, headers=SEM_CACHE)

    @router.get("/avisos")
    def avisos() -> dict:
        return {"pessoas": servico.avisos_pendentes()}

    @router.post("/avisos", status_code=204, dependencies=escrita)
    def registrar_avisos(corpo: RegistroAvisosJson) -> Response:
        da_pareada(lambda: servico.registrar_avisos(corpo.pessoa_id, corpo.vaga_urls, corpo.estado))
        return Response(status_code=204, headers=SEM_CACHE)

    @router.get("/timers/vencidos")
    def timers_vencidos(limite: int = Query(50, ge=1, le=MAX_TIMERS_VENCIDOS)) -> dict:
        return {
            "timers": [{**timer_json(t), "chat_id": chat_id} for t, chat_id in servico.timers_vencidos(limite)]
        }

    @router.post("/timers/{timer_id}/disparado", dependencies=escrita)
    def timer_disparado(timer_id: int, corpo: DisparadoJson) -> dict:
        try:
            timer = servico.disparar_timer(timer_id, corpo.reagendar_para, corpo.dados)
        except TimerNaoAtivo:
            raise HTTPException(409, "Timer não está ativo", headers=SEM_CACHE) from None
        if timer is None:
            raise HTTPException(404, "Timer não encontrado", headers=SEM_CACHE)
        return timer_json(timer)

    @router.get("/pessoas/{pessoa_id}/resumo")
    def resumo(pessoa_id: int) -> dict:
        return da_pareada(lambda: servico.resumo(pessoa_id))

    @router.get("/pessoas/{pessoa_id}/mensagens")
    def mensagens(pessoa_id: int, limite: int = Query(20, ge=1, le=50)) -> dict:
        return {"mensagens": [_mensagem(m) for m in da_pareada(lambda: servico.mensagens(pessoa_id, limite))]}

    @router.post("/pessoas/{pessoa_id}/mensagens", status_code=201, dependencies=escrita)
    def gravar_mensagem(pessoa_id: int, corpo: MensagemJson) -> dict:
        return _mensagem(da_pareada(lambda: servico.gravar_mensagem(pessoa_id, corpo.direcao, corpo.texto)))

    return router
