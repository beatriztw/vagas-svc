"""Regras do mensageiro do Telegram: pareamento, vagas a avisar, resumo e conversa.

A nota de cada vaga é a mesma que a tela mostra (`PedidoIAService.notas_validas`: base vigente e versão atual do
prompt), e a lista é a mesma da tela (`HistoricoService.visiveis`: filtro do perfil, sem expiradas). Assim o aviso
nunca fala de uma vaga que a pessoa não veria ou com uma nota diferente da tela.
"""

import json
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from src.model.detalhe_vaga import salario_para_json
from src.model.erros import DadoInvalido
from src.model.mensageiro import (
    MAX_DADOS_TIMER_BYTES,
    MAX_PRAZO_TIMER,
    TOLERANCIA_PASSADO_TIMER,
    VALIDADE_CODIGO,
    Direcao,
    EstadoAviso,
    Mensagem,
    Pareamento,
    Timer,
    TipoTimer,
    hash_do_codigo,
    normalizar_codigo,
    novo_codigo,
    validar_chat_id,
    validar_texto,
)
from src.model.pedido_ia import NotaIA
from src.model.vaga_encontrada import VagaEncontrada
from src.repository.candidatura import validar_vaga_url
from src.repository.mensageiro import MensageiroRepository, id_de_timer_possivel
from src.repository.pessoa import PessoaRepository

if TYPE_CHECKING:  # o contexto é montado pelo controller; o serviço só o recebe
    from src.controller.contexto_pessoa import ContextoPessoa

log = logging.getLogger(__name__)

# Vagas por pessoa em cada rodada de aviso: o bot mostra as 3 melhores em cartão e o resto no "Ver todas".
MAX_VAGAS_POR_AVISO = 30
# No resumo: uma mensagem do Telegram, não uma lista inteira.
MAX_VAGAS_NO_RESUMO = 10
MAX_URLS_POR_REGISTRO = 100
MAX_MENSAGENS_LIDAS = 50
# Teto da memória de trabalho do bot (`estado`), em bytes do JSON em UTF-8.
MAX_ESTADO_BYTES = 64 * 1024
# Teto de `limite` em `GET /timers/vencidos`.
MAX_TIMERS_VENCIDOS = 100


class PessoaSemPareamento(Exception):
    """A pessoa não tem chat pareado: o mensageiro não fala com ela."""


def _agora() -> datetime:
    return datetime.now(timezone.utc)


def _vaga(vaga: VagaEncontrada, nota: NotaIA, motivos: dict[str, str]) -> dict:
    """A vaga do aviso e do resumo: o que o cartão do Telegram mostra. `salario` só se a vaga já tem (centavos);
    `motivo` é a primeira frase do resumo da compatibilidade que deu a nota."""
    return {
        "url": vaga.url,
        "titulo": vaga.titulo,
        "empresa": vaga.empresa,
        "nota": nota.nota,
        "plataforma": vaga.plataforma,
        "local": vaga.local,
        "remoto": vaga.remoto,
        "faixa": nota.faixa.value,
        "salario": salario_para_json(vaga.salario),
        "motivo": motivos.get(vaga.url),
    }


def _instante(valor, campo: str) -> datetime:
    """Data ISO 8601 COM fuso (texto). Sem fuso, número ou formato estranho é DadoInvalido."""
    if not isinstance(valor, str) or len(valor) > 64:
        raise DadoInvalido(f"{campo} tem que ser uma data ISO 8601 com fuso")
    try:
        instante = datetime.fromisoformat(valor)
    except ValueError:
        raise DadoInvalido(f"{campo} tem que ser uma data ISO 8601 com fuso") from None
    if instante.tzinfo is None or instante.utcoffset() is None:
        raise DadoInvalido(f"{campo} tem que ter fuso (ex.: 2026-12-12T10:00:00-03:00)")
    return instante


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

    def contexto_da_pareada(self, pessoa_id: int) -> "ContextoPessoa":
        """Os repositórios e serviços da pessoa (os mesmos da tela), só se ela tem chat pareado."""
        self._pareada(pessoa_id)
        return self._contexto_de(pessoa_id)

    def definir_nota_minima(self, pessoa_id: int, nota_minima: int) -> Pareamento:
        self._pareada(pessoa_id)
        if isinstance(nota_minima, bool) or not isinstance(nota_minima, int) or not 0 <= nota_minima <= 100:
            raise DadoInvalido("nota_minima tem que ser um inteiro de 0 a 100")
        pareamento = self.repositorio.definir_nota_minima(pessoa_id, nota_minima)
        if pareamento is None:  # desfeito entre a leitura e a gravação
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
            escolhidas = [
                (vaga, nota)
                for vaga, nota in self._acima_do_corte(ctx, pareamento.nota_minima)
                if vaga.url not in tratadas
                and vaga.primeira_vez_em is not None
                and vaga.primeira_vez_em >= pareamento.pareado_em
            ][:MAX_VAGAS_POR_AVISO]
            if escolhidas:
                motivos = ctx.ia.motivos(vaga.url for vaga, _ in escolhidas)
                vagas = [_vaga(vaga, nota, motivos) for vaga, nota in escolhidas]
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
        melhores = acima[:MAX_VAGAS_NO_RESUMO]
        motivos = ctx.ia.motivos(vaga.url for vaga, _ in melhores)
        return {
            "pessoa_id": pessoa_id,
            "nota_minima": pareamento.nota_minima,
            "nao_vistas": sum(1 for v in visiveis if v.vista_em is None),
            "avaliadas": sum(1 for v in visiveis if v.url in notas),
            "acima_do_corte": len(acima),
            "vagas": [_vaga(vaga, nota, motivos) for vaga, nota in melhores],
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

    # --- Memória de trabalho do bot -----------------------------------------------------------

    def estado(self, pessoa_id: int) -> dict:
        """O que o bot guardou para a pessoa (lista numerada, ação esperando confirmação...); `{}` se nada."""
        self._pareada(pessoa_id)
        return self.repositorio.obter_estado(pessoa_id) or {}

    def gravar_estado(self, pessoa_id: int, estado: dict) -> dict:
        self._pareada(pessoa_id)
        self.repositorio.gravar_estado(pessoa_id, validar_estado(estado))
        return estado

    # --- Timers do bot ------------------------------------------------------------------------------------------

    def _prazo(self, valor, campo: str) -> datetime:
        """`vence_em`/`reagendar_para`: até 1 min no passado (relógio do bot) e até 90 dias à frente."""
        instante = _instante(valor, campo)
        agora = self._relogio()
        if instante < agora - TOLERANCIA_PASSADO_TIMER:
            raise DadoInvalido(f"{campo} está no passado")
        if instante > agora + MAX_PRAZO_TIMER:
            raise DadoInvalido(f"{campo} passa de {MAX_PRAZO_TIMER.days} dias à frente")
        return instante

    @staticmethod
    def _tipo(tipo) -> TipoTimer:
        try:
            return TipoTimer(tipo)
        except ValueError:
            validos = ", ".join(t.value for t in TipoTimer)
            raise DadoInvalido(f"tipo tem que ser um destes: {validos}") from None

    def criar_timer(self, pessoa_id: int, tipo, vence_em, dados) -> Timer:
        self._pareada(pessoa_id)
        tipo = self._tipo(tipo)
        instante = self._prazo(vence_em, "vence_em")
        dados = validar_dados_timer(dados)
        timer = self.repositorio.criar_timer(pessoa_id, tipo, instante, dados, self._relogio())
        if timer is None:  # desfeito entre a leitura e a gravação
            raise PessoaSemPareamento()
        log.info("mensageiro: pessoa=%s criou timer=%s (%s)", pessoa_id, timer.id, tipo.value)
        return timer

    def timers(self, pessoa_id: int, tipo=None) -> list[Timer]:
        self._pareada(pessoa_id)
        return self.repositorio.timers_ativos(pessoa_id, self._tipo(tipo) if tipo is not None else None)

    def cancelar_timer(self, pessoa_id: int, timer_id: int) -> bool:
        self._pareada(pessoa_id)
        if not id_de_timer_possivel(timer_id):
            return False
        return self.repositorio.cancelar_timer(pessoa_id, timer_id, self._relogio())

    def timers_vencidos(self, limite: int) -> list[tuple[Timer, int]]:
        """Os vencidos de todas as pessoas pareadas (que ainda existem), do mais antigo ao mais novo."""
        if isinstance(limite, bool) or not isinstance(limite, int) or not 1 <= limite <= MAX_TIMERS_VENCIDOS:
            raise DadoInvalido(f"limite tem que estar entre 1 e {MAX_TIMERS_VENCIDOS}")
        pessoas = set(self._pessoas.listar())
        return [
            (timer, chat_id)
            for timer, chat_id in self.repositorio.timers_vencidos(self._relogio(), limite)
            if timer.pessoa_id in pessoas
        ]

    def disparar_timer(self, timer_id: int, reagendar_para=None, dados=None) -> Timer | None:
        """None se o timer não existe; TimerNaoAtivo (409) se já foi disparado ou cancelado. `dados` só valem
        junto com `reagendar_para` (o timer disparado não é lido de novo)."""
        instante = self._prazo(reagendar_para, "reagendar_para") if reagendar_para is not None else None
        dados = validar_dados_timer(dados) if dados is not None else None
        if not id_de_timer_possivel(timer_id):
            return None
        return self.repositorio.disparar_timer(timer_id, self._relogio(), instante, dados)


def _sem_nul(valor) -> bool:
    """O jsonb do Postgres não guarda \\u0000 em texto: isso seria 500 em vez de 422."""
    if isinstance(valor, str):
        return "\x00" not in valor
    if isinstance(valor, dict):
        return all(_sem_nul(k) and _sem_nul(v) for k, v in valor.items())
    if isinstance(valor, list):
        return all(_sem_nul(v) for v in valor)
    return True


def _objeto_json(valor, campo: str, max_bytes: int) -> dict:
    """Objeto JSON de até `max_bytes`, sem NaN/Infinity e sem NUL (o jsonb recusa os dois)."""
    if not isinstance(valor, dict):
        raise DadoInvalido(f"{campo} tem que ser um objeto JSON")
    try:
        tamanho = len(json.dumps(valor, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except UnicodeEncodeError:
        # Surrogate solto ("\ud83d", emoji cortado no meio): o JSON aceita, o UTF-8 e o jsonb não.
        raise DadoInvalido(f"{campo} tem texto que não é UTF-8 válido") from None
    except (ValueError, TypeError, RecursionError):
        raise DadoInvalido(f"{campo} tem que ser JSON sem NaN nem Infinity") from None
    if tamanho > max_bytes:
        raise DadoInvalido(f"{campo} passa de {max_bytes} bytes")
    if not _sem_nul(valor):
        raise DadoInvalido(f"{campo} não pode ter o caractere NUL")
    return valor


def validar_estado(estado) -> dict:
    return _objeto_json(estado, "estado", MAX_ESTADO_BYTES)


def validar_dados_timer(dados) -> dict:
    """`dados` do timer: o vagas-svc só guarda (quem interpreta é o bot), mas como objeto JSON de até 8 KB."""
    return _objeto_json(dados, "dados", MAX_DADOS_TIMER_BYTES)
