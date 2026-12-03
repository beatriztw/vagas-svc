"""Regras do mensageiro do Telegram: pareamento, vagas a avisar, resumo e conversa.

A nota de cada vaga é a mesma que a tela mostra (`PedidoIAService.notas_validas`: base vigente e versão atual do
prompt), e a lista é a mesma da tela (`HistoricoService.visiveis`: filtro do perfil, sem expiradas). Assim o aviso
nunca fala de uma vaga que a pessoa não veria ou com uma nota diferente da tela.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from src.model.erros import DadoInvalido
from src.model.mensageiro import (
    VALIDADE_CODIGO,
    Direcao,
    EstadoAviso,
    Mensagem,
    Pareamento,
    hash_do_codigo,
    normalizar_codigo,
    novo_codigo,
    validar_chat_id,
    validar_texto,
)
from src.model.pedido_ia import NotaIA
from src.model.vaga_encontrada import VagaEncontrada
from src.repository.candidatura import validar_vaga_url
from src.repository.mensageiro import MensageiroRepository
from src.repository.pessoa import PessoaRepository

if TYPE_CHECKING:  # o contexto é montado pelo controller; o serviço só o recebe
    from src.controller.contexto_pessoa import ContextoPessoa

log = logging.getLogger(__name__)

# Vagas por pessoa em cada rodada de aviso e no resumo: uma mensagem do Telegram, não uma lista inteira.
MAX_VAGAS_POR_AVISO = 10
MAX_VAGAS_NO_RESUMO = 10
MAX_URLS_POR_REGISTRO = 100
MAX_MENSAGENS_LIDAS = 50


class PessoaSemPareamento(Exception):
    """A pessoa não tem chat pareado: o mensageiro não fala com ela."""


def _agora() -> datetime:
    return datetime.now(timezone.utc)


def _vaga(vaga: VagaEncontrada, nota: NotaIA) -> dict:
    return {"url": vaga.url, "titulo": vaga.titulo, "empresa": vaga.empresa, "nota": nota.nota}


class MensageiroService:
    def __init__(
        self,
        repositorio: MensageiroRepository,
        pessoas: PessoaRepository,
        contexto_de: Callable[[int], "ContextoPessoa"],
        relogio: Callable[[], datetime] = _agora,
    ) -> None:
        self.repositorio = repositorio
        self._pessoas = pessoas
        self._contexto_de = contexto_de
        self._relogio = relogio

    # --- Pareamento ---------------------------------------------------------------------------

    def novo_codigo(self, pessoa_id: int) -> tuple[str, datetime]:
        """Gera o código que a pessoa manda ao bot (`/start <código>`); o anterior deixa de valer."""
        codigo = novo_codigo()
        expira_em = self._relogio() + VALIDADE_CODIGO
        self.repositorio.gravar_codigo(pessoa_id, hash_do_codigo(codigo), expira_em)
        return codigo, expira_em

    def parear(self, codigo: str, chat_id: int) -> Pareamento | None:
        chat_id = validar_chat_id(chat_id)
        normalizado = normalizar_codigo(codigo)
        if normalizado is None:
            return None
        pareamento = self.repositorio.parear(hash_do_codigo(normalizado), chat_id, self._relogio())
        if pareamento is not None:
            log.info("mensageiro: pessoa=%s pareada", pareamento.pessoa_id)
        return pareamento

    def do_chat(self, chat_id: int) -> Pareamento | None:
        return self.repositorio.do_chat(validar_chat_id(chat_id))

    def da_pessoa(self, pessoa_id: int) -> Pareamento | None:
        return self.repositorio.da_pessoa(pessoa_id)

    def desparear_chat(self, chat_id: int) -> bool:
        pareamento = self.do_chat(chat_id)
        return pareamento is not None and self.desparear_pessoa(pareamento.pessoa_id)

    def desparear_pessoa(self, pessoa_id: int) -> bool:
        desfeito = self.repositorio.desparear_pessoa(pessoa_id)
        if desfeito:
            log.info("mensageiro: pessoa=%s despareada", pessoa_id)
        return desfeito

    def definir_aviso(self, chat_id: int, ativo: bool) -> Pareamento | None:
        return self.repositorio.definir_aviso(validar_chat_id(chat_id), ativo)

    # --- Avisos e resumo ----------------------------------------------------------------------

    def _pareada(self, pessoa_id: int) -> Pareamento:
        pareamento = self.repositorio.da_pessoa(pessoa_id)
        if pareamento is None or pessoa_id not in self._pessoas.listar():
            raise PessoaSemPareamento()
        return pareamento

    def _acima_do_corte(self, ctx: "ContextoPessoa", nota_minima: int) -> list[tuple[VagaEncontrada, NotaIA]]:
        """Vagas visíveis e ainda não vistas na tela com nota >= corte, da maior nota para a menor."""
        notas = ctx.ia.notas_validas()
        escolhidas = [
            (vaga, notas[vaga.url])
            for vaga in ctx.historico.visiveis()
            if vaga.vista_em is None and vaga.url in notas and notas[vaga.url].nota >= nota_minima
        ]
        # sorted é estável: empate de nota mantém a ordem da tela.
        return sorted(escolhidas, key=lambda par: -par[1].nota)

    def avisos_pendentes(self) -> list[dict]:
        """Para cada pessoa pareada com aviso ligado: as vagas acima do corte ainda não tratadas e achadas depois
        do pareamento (parear não despeja o histórico antigo no chat). Pessoa sem nada a avisar fica de fora."""
        pessoas = set(self._pessoas.listar())
        pendentes = []
        for pareamento in self.repositorio.listar():
            if not pareamento.aviso_ativo or pareamento.pessoa_id not in pessoas:
                continue
            ctx = self._contexto_de(pareamento.pessoa_id)
            tratadas = self.repositorio.avisadas(pareamento.pessoa_id)
            vagas = [
                _vaga(vaga, nota)
                for vaga, nota in self._acima_do_corte(ctx, pareamento.nota_minima)
                if vaga.url not in tratadas
                and vaga.primeira_vez_em is not None
                and vaga.primeira_vez_em >= pareamento.pareado_em
            ][:MAX_VAGAS_POR_AVISO]
            if vagas:
                pendentes.append(
                    {"pessoa_id": pareamento.pessoa_id, "chat_id": pareamento.chat_id, "vagas": vagas}
                )
        return pendentes

    def registrar_avisos(self, pessoa_id: int, urls: list[str], estado: EstadoAviso | str) -> None:
        self._pareada(pessoa_id)
        try:
            estado = EstadoAviso(estado)
        except ValueError:
            raise DadoInvalido("estado tem que ser enviado ou silenciado") from None
        if len(urls) > MAX_URLS_POR_REGISTRO:
            raise DadoInvalido(f"no máximo {MAX_URLS_POR_REGISTRO} vagas por registro")
        self.repositorio.registrar_avisos(pessoa_id, [validar_vaga_url(u) for u in urls], estado)

    def resumo(self, pessoa_id: int) -> dict:
        """O que o bot responde a "resumo": contagens da lista da tela e as melhores vagas não vistas."""
        pareamento = self._pareada(pessoa_id)
        ctx = self._contexto_de(pessoa_id)
        visiveis = ctx.historico.visiveis()
        notas = ctx.ia.notas_validas()
        acima = self._acima_do_corte(ctx, pareamento.nota_minima)
        return {
            "pessoa_id": pessoa_id,
            "nota_minima": pareamento.nota_minima,
            "nao_vistas": sum(1 for v in visiveis if v.vista_em is None),
            "avaliadas": sum(1 for v in visiveis if v.url in notas),
            "acima_do_corte": len(acima),
            "vagas": [_vaga(vaga, nota) for vaga, nota in acima[:MAX_VAGAS_NO_RESUMO]],
        }

    # --- Conversa (memória) -------------------------------------------------------------------

    def gravar_mensagem(self, pessoa_id: int, direcao: Direcao | str, texto: str) -> Mensagem:
        self._pareada(pessoa_id)
        try:
            direcao = Direcao(direcao)
        except ValueError:
            raise DadoInvalido("direcao tem que ser entrada ou saida") from None
        return self.repositorio.gravar_mensagem(pessoa_id, direcao, validar_texto(texto), self._relogio())

    def mensagens(self, pessoa_id: int, limite: int) -> list[Mensagem]:
        self._pareada(pessoa_id)
        return self.repositorio.mensagens(pessoa_id, max(0, min(limite, MAX_MENSAGENS_LIDAS)))
