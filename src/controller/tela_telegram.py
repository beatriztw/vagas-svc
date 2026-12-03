"""Avisos pelo Telegram em "Meu perfil" (`/tela/telegram`): gerar o código de pareamento e desligar.

O seletor de pessoa não é autenticação: quem abre a tela de uma pessoa pode parear o próprio Telegram a ela e
receber os avisos dela, o mesmo que já consegue ver na tela. O login por pessoa (#68) fecha isso para os dois.
"""

import os
import re
from collections.abc import Callable

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from src.controller.contexto_pessoa import ContextoPessoa
from src.controller.tela_seguranca import PREFIXO_TELA, eh_htmx, exigir_mutacao_da_tela, templates
from src.model.mensageiro import VALIDADE_CODIGO
from src.service.mensageiro_service import MensageiroService

SEM_CACHE = {"Cache-Control": "no-store"}
# Regra do Telegram para username de bot: 5 a 32 caracteres, letra no começo, termina em "bot".
_USERNAME_BOT = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,28}[Bb][Oo][Tt]$")


def username_do_bot() -> str | None:
    """TELEGRAM_BOT_USERNAME (com ou sem @). Inválida ou ausente: None, e a tela mostra só o comando."""
    valor = os.environ.get("TELEGRAM_BOT_USERNAME", "").strip().removeprefix("@")
    return valor if _USERNAME_BOT.match(valor) else None


def criar_router_tela_telegram(
    contexto_da_pessoa: Callable[..., ContextoPessoa], servico: MensageiroService
) -> APIRouter:
    router = APIRouter(prefix=f"{PREFIXO_TELA}/telegram", include_in_schema=False)

    def bloco(request: Request, pessoa_id: int, codigo: str | None = None, validade_min: int | None = None):
        contexto = {
            "pareamento": servico.da_pessoa(pessoa_id),
            "codigo": codigo,
            "validade_min": validade_min,
            "bot": username_do_bot(),
        }
        return templates.TemplateResponse(request, "tela/_telegram.html", contexto, headers=SEM_CACHE)

    @router.get("")
    def estado(request: Request, ctx: ContextoPessoa = Depends(contexto_da_pessoa)):
        # Só o bloco de "Meu perfil", carregado pelo HTMX; a página inteira é a do perfil.
        if not eh_htmx(request):
            return RedirectResponse(f"{PREFIXO_TELA}/perfil", status_code=303)
        return bloco(request, ctx.pessoa_id)

    @router.post("/codigo", dependencies=[Depends(exigir_mutacao_da_tela)])
    def gerar_codigo(request: Request, ctx: ContextoPessoa = Depends(contexto_da_pessoa)):
        codigo, _ = servico.novo_codigo(ctx.pessoa_id)
        return bloco(request, ctx.pessoa_id, codigo, int(VALIDADE_CODIGO.total_seconds() // 60))

    @router.delete("", dependencies=[Depends(exigir_mutacao_da_tela)])
    def desligar(request: Request, ctx: ContextoPessoa = Depends(contexto_da_pessoa)):
        servico.desparear_pessoa(ctx.pessoa_id)
        return bloco(request, ctx.pessoa_id)

    return router
