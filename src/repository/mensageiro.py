"""Pareamentos, avisos e conversa do mensageiro do Telegram.

Como a fila do worker de IA, este repositório é de TODAS as pessoas: o mensageiro olha os chats de todas e cada
método recebe a pessoa explicitamente. Quem chama (o `MensageiroService`) só passa uma pessoa que veio do
pareamento ou da requisição, nunca de corpo vindo do Telegram.
"""

import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from datetime import datetime

from src.model.erros import DadoInvalido
from src.model.mensageiro import (
    MAX_MENSAGENS_POR_PESSOA,
    Direcao,
    EstadoAviso,
    Mensagem,
    Pareamento,
)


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
        """Desfaz o pareamento da pessoa e apaga o código vigente. False se não havia pareamento."""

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


class MensageiroRepositoryMemoria(MensageiroRepository):
    def __init__(self, vaga_existe: Callable[[int, str], bool] | None = None) -> None:
        # Imita a FK (pessoa_id, vaga_url) do Postgres; sem a função, toda vaga existe.
        self._vaga_existe = vaga_existe or (lambda pessoa_id, url: True)
        self._codigos: dict[int, tuple[str, datetime]] = {}
        self._pareamentos: dict[int, Pareamento] = {}
        self._avisos: dict[tuple[int, str], EstadoAviso] = {}
        self._mensagens: list[Mensagem] = []
        self._estados: dict[int, dict] = {}
        self._ultimo_id = 0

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
            if atual.chat_id == chat_id:
                del self._pareamentos[pessoa_id]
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
