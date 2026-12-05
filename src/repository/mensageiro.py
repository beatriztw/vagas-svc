"""Pareamentos, avisos e conversa do mensageiro do Telegram.

Como a fila do worker de IA, este repositório é de TODAS as pessoas: o mensageiro olha os chats de todas e cada
método recebe a pessoa explicitamente. Quem chama (o `MensageiroService`) só passa uma pessoa que veio do
pareamento ou da requisição, nunca de corpo vindo do Telegram.
"""

import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import datetime

from src.model.erros import DadoInvalido
from src.model.mensageiro import (
    MAX_MENSAGENS_POR_PESSOA,
    MAX_TIMERS_ATIVOS,
    Direcao,
    EstadoAviso,
    EstadoTimer,
    Mensagem,
    Pareamento,
    Timer,
    TimerNaoAtivo,
    TipoTimer,
)

# Maior id que cabe no BIGINT: acima disso o timer não existe (sem ir ao banco).
MAX_ID_TIMER = 2**63 - 1


def id_de_timer_possivel(id: int) -> bool:
    return not isinstance(id, bool) and isinstance(id, int) and 1 <= id <= MAX_ID_TIMER


class MensageiroRepository(ABC):
    @abstractmethod
    def gravar_codigo(self, pessoa_id: int, codigo_hash: str, expira_em: datetime) -> None:
        """Troca o código vigente da pessoa por este (o anterior deixa de valer)."""

    @abstractmethod
    def parear(self, codigo_hash: str, chat_id: int, agora: datetime) -> Pareamento | None:
        """Consome o código (vale uma vez) e liga o chat à pessoa dele. Código inexistente ou vencido: None.

        O chat que já era de outra pessoa passa para esta, e o chat anterior desta pessoa deixa de ser dela: um
        chat aponta para uma pessoa só e uma pessoa tem um chat só."""

    @abstractmethod
    def do_chat(self, chat_id: int) -> Pareamento | None: ...

    @abstractmethod
    def da_pessoa(self, pessoa_id: int) -> Pareamento | None: ...

    @abstractmethod
    def listar(self) -> list[Pareamento]:
        """Todos os pareamentos, por pessoa."""

    @abstractmethod
    def desparear_pessoa(self, pessoa_id: int) -> bool:
        """Desfaz o pareamento da pessoa, apaga o código vigente e cancela os timers ativos dela. False se não havia
        pareamento."""

    @abstractmethod
    def definir_aviso(self, chat_id: int, ativo: bool) -> Pareamento | None: ...

    @abstractmethod
    def definir_nota_minima(self, pessoa_id: int, nota_minima: int) -> Pareamento | None:
        """Troca o corte dos avisos da pessoa. None se ela não está pareada."""

    @abstractmethod
    def obter_estado(self, pessoa_id: int) -> dict | None:
        """A memória de trabalho do bot para a pessoa (objeto JSON); None se nunca gravada."""

    @abstractmethod
    def gravar_estado(self, pessoa_id: int, estado: dict) -> None:
        """Troca a memória de trabalho inteira (já validada pelo serviço). Parear e desparear a apagam."""

    @abstractmethod
    def avisadas(self, pessoa_id: int) -> set[str]:
        """URLs de vaga que o mensageiro já tratou (enviadas ou silenciadas)."""

    @abstractmethod
    def registrar_avisos(self, pessoa_id: int, urls: Iterable[str], estado: EstadoAviso) -> None:
        """Marca as vagas como tratadas. Vaga já marcada fica como estava."""

    @abstractmethod
    def gravar_mensagem(self, pessoa_id: int, direcao: Direcao, texto: str, agora: datetime) -> Mensagem:
        """Grava e apaga as mais antigas que passarem de MAX_MENSAGENS_POR_PESSOA."""

    @abstractmethod
    def mensagens(self, pessoa_id: int, limite: int) -> list[Mensagem]:
        """As `limite` mais recentes, da mais antiga para a mais nova."""

    # --- Timers do bot ------------------------------------------------------------------------------------------

    @abstractmethod
    def criar_timer(self, pessoa_id: int, tipo: TipoTimer, vence_em: datetime, dados: dict, agora: datetime) -> Timer | None:
        """Grava um timer ativo (já validado pelo serviço). None se a pessoa não está pareada; DadoInvalido se ela já
        tem MAX_TIMERS_ATIVOS ativos. Contar e gravar é atômico: dois pedidos juntos não passam do teto, e um
        desparear no meio não deixa timer ativo para trás."""

    @abstractmethod
    def timers_ativos(self, pessoa_id: int, tipo: TipoTimer | None = None) -> list[Timer]:
        """Os ativos da pessoa (de um tipo, se dado), por `vence_em`."""

    @abstractmethod
    def timers_vencidos(self, agora: datetime, limite: int) -> list[tuple[Timer, int]]:
        """(timer, chat_id) dos ativos com `vence_em <= agora` de pessoas pareadas, do mais antigo ao mais novo."""

    @abstractmethod
    def disparar_timer(
        self, timer_id: int, agora: datetime, reagendar_para: datetime | None, dados: dict | None
    ) -> Timer | None:
        """Sem `reagendar_para` o timer vira `disparado`; com ele, continua ativo com o novo `vence_em` (e os `dados`
        novos, se vierem). None se o timer não existe; TimerNaoAtivo se já foi disparado ou cancelado."""

    @abstractmethod
    def cancelar_timer(self, pessoa_id: int, timer_id: int, agora: datetime) -> bool:
        """Cancela o timer ativo da pessoa. False se não existe, não é dela ou não está ativo."""


class MensageiroRepositoryMemoria(MensageiroRepository):
    def __init__(self, vaga_existe: Callable[[int, str], bool] | None = None) -> None:
        # Imita a FK (pessoa_id, vaga_url) do Postgres; sem a função, toda vaga existe.
        self._vaga_existe = vaga_existe or (lambda pessoa_id, url: True)
        self._codigos: dict[int, tuple[str, datetime]] = {}
        self._pareamentos: dict[int, Pareamento] = {}
        self._avisos: dict[tuple[int, str], EstadoAviso] = {}
        self._mensagens: list[Mensagem] = []
        self._estados: dict[int, dict] = {}
        self._timers: dict[int, Timer] = {}
        self._ultimo_id = 0
        self._ultimo_timer = 0

    def _cancelar_timers(self, pessoa_id: int) -> None:
        for id, t in list(self._timers.items()):
            if t.pessoa_id == pessoa_id and t.estado == EstadoTimer.ATIVO:
                self._timers[id] = replace(t, estado=EstadoTimer.CANCELADO)

    def gravar_codigo(self, pessoa_id: int, codigo_hash: str, expira_em: datetime) -> None:
        self._codigos[pessoa_id] = (codigo_hash, expira_em)

    def parear(self, codigo_hash: str, chat_id: int, agora: datetime) -> Pareamento | None:
        dono = next((p for p, (h, _) in self._codigos.items() if h == codigo_hash), None)
        if dono is None:
            return None
        _, expira_em = self._codigos.pop(dono)
        if expira_em <= agora:
            return None
        for pessoa_id, atual in list(self._pareamentos.items()):
            if atual.chat_id == chat_id or pessoa_id == dono:
                del self._pareamentos[pessoa_id]
                # O par (pessoa, chat) mudou: é um desparear, e os timers ativos dele são cancelados.
                if (pessoa_id, atual.chat_id) != (dono, chat_id):
                    self._cancelar_timers(pessoa_id)
        pareamento = Pareamento(dono, chat_id, agora)
        self._pareamentos[dono] = pareamento
        self._estados.pop(dono, None)
        return pareamento

    def do_chat(self, chat_id: int) -> Pareamento | None:
        return next((p for p in self._pareamentos.values() if p.chat_id == chat_id), None)

    def da_pessoa(self, pessoa_id: int) -> Pareamento | None:
        return self._pareamentos.get(pessoa_id)

    def listar(self) -> list[Pareamento]:
        return [self._pareamentos[p] for p in sorted(self._pareamentos)]

    def desparear_pessoa(self, pessoa_id: int) -> bool:
        self._codigos.pop(pessoa_id, None)
        self._estados.pop(pessoa_id, None)
        self._cancelar_timers(pessoa_id)
        return self._pareamentos.pop(pessoa_id, None) is not None

    def definir_aviso(self, chat_id: int, ativo: bool) -> Pareamento | None:
        atual = self.do_chat(chat_id)
        if atual is None:
            return None
        novo = Pareamento(atual.pessoa_id, atual.chat_id, atual.pareado_em, ativo, atual.nota_minima)
        self._pareamentos[atual.pessoa_id] = novo
        return novo

    def definir_nota_minima(self, pessoa_id: int, nota_minima: int) -> Pareamento | None:
        atual = self._pareamentos.get(pessoa_id)
        if atual is None:
            return None
        novo = Pareamento(atual.pessoa_id, atual.chat_id, atual.pareado_em, atual.aviso_ativo, nota_minima)
        self._pareamentos[pessoa_id] = novo
        return novo

    def obter_estado(self, pessoa_id: int) -> dict | None:
        estado = self._estados.get(pessoa_id)
        # Cópia por JSON, como o jsonb: quem lê não mexe no que ficou gravado.
        return json.loads(json.dumps(estado)) if estado is not None else None

    def gravar_estado(self, pessoa_id: int, estado: dict) -> None:
        self._estados[pessoa_id] = json.loads(json.dumps(estado))

    def avisadas(self, pessoa_id: int) -> set[str]:
        return {url for (p, url) in self._avisos if p == pessoa_id}

    def registrar_avisos(self, pessoa_id: int, urls: Iterable[str], estado: EstadoAviso) -> None:
        urls = list(urls)
        faltando = [u for u in urls if not self._vaga_existe(pessoa_id, u)]
        if faltando:
            # Como a FK (pessoa_id, vaga_url) do Postgres, que o repositório de lá traduz para DadoInvalido.
            raise DadoInvalido("vaga não encontrada no histórico")
        for url in urls:
            self._avisos.setdefault((pessoa_id, url), estado)

    def gravar_mensagem(self, pessoa_id: int, direcao: Direcao, texto: str, agora: datetime) -> Mensagem:
        self._ultimo_id += 1
        mensagem = Mensagem(self._ultimo_id, pessoa_id, direcao, texto, agora)
        self._mensagens.append(mensagem)
        dela = [m for m in self._mensagens if m.pessoa_id == pessoa_id]
        sobrando = {m.id for m in dela[:-MAX_MENSAGENS_POR_PESSOA]}
        self._mensagens = [m for m in self._mensagens if m.id not in sobrando]
        return mensagem

    def mensagens(self, pessoa_id: int, limite: int) -> list[Mensagem]:
        dela = [m for m in self._mensagens if m.pessoa_id == pessoa_id]
        return dela[-limite:] if limite > 0 else []

    # --- Timers do bot ------------------------------------------------------------------------------------------

    @staticmethod
    def _copia(timer: Timer) -> Timer:
        # Cópia por JSON, como o jsonb: quem lê não mexe no que ficou gravado.
        return replace(timer, dados=json.loads(json.dumps(timer.dados)))

    def criar_timer(self, pessoa_id: int, tipo: TipoTimer, vence_em: datetime, dados: dict, agora: datetime) -> Timer | None:
        if pessoa_id not in self._pareamentos:
            return None
        if len(self.timers_ativos(pessoa_id)) >= MAX_TIMERS_ATIVOS:
            raise DadoInvalido(f"a pessoa já tem {MAX_TIMERS_ATIVOS} timers ativos")
        self._ultimo_timer += 1
        timer = Timer(self._ultimo_timer, pessoa_id, TipoTimer(tipo), vence_em, dados, EstadoTimer.ATIVO, agora)
        self._timers[timer.id] = self._copia(timer)
        return self._copia(timer)

    def timers_ativos(self, pessoa_id: int, tipo: TipoTimer | None = None) -> list[Timer]:
        dela = [
            t for t in self._timers.values()
            if t.pessoa_id == pessoa_id and t.estado == EstadoTimer.ATIVO and (tipo is None or t.tipo == tipo)
        ]
        return [self._copia(t) for t in sorted(dela, key=lambda t: (t.vence_em, t.id))]

    def timers_vencidos(self, agora: datetime, limite: int) -> list[tuple[Timer, int]]:
        vencidos = sorted(
            (
                t for t in self._timers.values()
                if t.estado == EstadoTimer.ATIVO and t.vence_em <= agora and t.pessoa_id in self._pareamentos
            ),
            key=lambda t: (t.vence_em, t.id),
        )
        return [(self._copia(t), self._pareamentos[t.pessoa_id].chat_id) for t in vencidos[: max(0, limite)]]

    def disparar_timer(
        self, timer_id: int, agora: datetime, reagendar_para: datetime | None, dados: dict | None
    ) -> Timer | None:
        atual = self._timers.get(timer_id)
        if atual is None:
            return None
        if atual.estado != EstadoTimer.ATIVO:
            raise TimerNaoAtivo()
        if reagendar_para is None:
            novo = replace(atual, estado=EstadoTimer.DISPARADO)
        else:
            novo = replace(atual, vence_em=reagendar_para, dados=atual.dados if dados is None else dados)
        self._timers[timer_id] = self._copia(novo)
        return self._copia(novo)

    def cancelar_timer(self, pessoa_id: int, timer_id: int, agora: datetime) -> bool:
        atual = self._timers.get(timer_id)
        if atual is None or atual.pessoa_id != pessoa_id or atual.estado != EstadoTimer.ATIVO:
            return False
        self._timers[timer_id] = replace(atual, estado=EstadoTimer.CANCELADO)
        return True
