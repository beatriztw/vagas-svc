from collections.abc import Iterable
from datetime import datetime

import psycopg
from psycopg import errors
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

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
from src.repository.mensageiro import MensageiroRepository

_COLUNAS = "pessoa_id, chat_id, pareado_em, aviso_ativo, nota_minima"
_COLUNAS_TIMER = "id, pessoa_id, tipo, vence_em, dados, estado, criado_em"
# Cancela os timers ativos de uma pessoa (desparear, ou parear que tira o chat dela).
_CANCELAR_TIMERS = (
    "UPDATE timer_agente SET estado = 'cancelado', atualizado_em = now() WHERE pessoa_id = %s AND estado = 'ativo'"
)


def _pareamento(linha: dict | None) -> Pareamento | None:
    return Pareamento(**linha) if linha is not None else None


def _timer(linha: dict) -> Timer:
    return Timer(
        linha["id"],
        linha["pessoa_id"],
        TipoTimer(linha["tipo"]),
        linha["vence_em"],
        linha["dados"],
        EstadoTimer(linha["estado"]),
        linha["criado_em"],
    )


def _mensagem(linha: dict) -> Mensagem:
    return Mensagem(
        linha["id"], linha["pessoa_id"], Direcao(linha["direcao"]), linha["texto"], linha["criada_em"]
    )


class MensageiroRepositoryPostgres(MensageiroRepository):
    """De todas as pessoas, como a fila do worker: cada método recebe a pessoa (ver `mensageiro.py`)."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def gravar_codigo(self, pessoa_id: int, codigo_hash: str, expira_em: datetime) -> None:
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                "INSERT INTO pareamento_telegram (pessoa_id, codigo_hash, expira_em) VALUES (%s, %s, %s) "
                "ON CONFLICT (pessoa_id) DO UPDATE SET codigo_hash = EXCLUDED.codigo_hash, expira_em = EXCLUDED.expira_em",
                (pessoa_id, codigo_hash, expira_em),
            )

    def parear(self, codigo_hash: str, chat_id: int, agora: datetime) -> Pareamento | None:
        with self._conn.transaction(), self._conn.cursor(row_factory=dict_row) as cur:
            # DELETE ... RETURNING consome o código: dois /start com o mesmo código, só um pareia.
            cur.execute(
                "DELETE FROM pareamento_telegram WHERE codigo_hash = %s RETURNING pessoa_id, expira_em",
                (codigo_hash,),
            )
            linha = cur.fetchone()
            if linha is None or linha["expira_em"] <= agora:
                return None
            pessoa_id = linha["pessoa_id"]
            # O chat sai de quem o tinha e a pessoa perde o chat anterior; depois grava o novo par.
            cur.execute(
                "DELETE FROM pessoa_telegram WHERE chat_id = %s OR pessoa_id = %s RETURNING pessoa_id, chat_id",
                (chat_id, pessoa_id),
            )
            # Par (pessoa, chat) que mudou é um desparear: os timers ativos dele são cancelados.
            for desfeito in cur.fetchall():
                if (desfeito["pessoa_id"], desfeito["chat_id"]) != (pessoa_id, chat_id):
                    cur.execute(_CANCELAR_TIMERS, (desfeito["pessoa_id"],))
            # Conversa nova: a memória de trabalho do chat anterior (ação esperando "sim") não vale para este.
            cur.execute("DELETE FROM estado_mensageiro WHERE pessoa_id = %s", (pessoa_id,))
            cur.execute(
                f"INSERT INTO pessoa_telegram (pessoa_id, chat_id, pareado_em) VALUES (%s, %s, %s) RETURNING {_COLUNAS}",
                (pessoa_id, chat_id, agora),
            )
            return _pareamento(cur.fetchone())

    def do_chat(self, chat_id: int) -> Pareamento | None:
        with self._conn.cursor(row_factory=dict_row) as cur:
            cur.execute(f"SELECT {_COLUNAS} FROM pessoa_telegram WHERE chat_id = %s", (chat_id,))
            return _pareamento(cur.fetchone())

    def da_pessoa(self, pessoa_id: int) -> Pareamento | None:
        with self._conn.cursor(row_factory=dict_row) as cur:
            cur.execute(f"SELECT {_COLUNAS} FROM pessoa_telegram WHERE pessoa_id = %s", (pessoa_id,))
            return _pareamento(cur.fetchone())

    def listar(self) -> list[Pareamento]:
        with self._conn.cursor(row_factory=dict_row) as cur:
            cur.execute(f"SELECT {_COLUNAS} FROM pessoa_telegram ORDER BY pessoa_id")
            return [_pareamento(linha) for linha in cur.fetchall()]

    def desparear_pessoa(self, pessoa_id: int) -> bool:
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute("DELETE FROM pareamento_telegram WHERE pessoa_id = %s", (pessoa_id,))
            cur.execute("DELETE FROM estado_mensageiro WHERE pessoa_id = %s", (pessoa_id,))
            # O DELETE vem antes do cancelamento: ele espera a trava de um `criar_timer` em andamento (FOR UPDATE na
            # mesma linha), e o UPDATE seguinte, com foto nova do banco, já vê o timer que ele gravou.
            cur.execute("DELETE FROM pessoa_telegram WHERE pessoa_id = %s", (pessoa_id,))
            desfeito = cur.rowcount > 0
            cur.execute(_CANCELAR_TIMERS, (pessoa_id,))
            return desfeito

    def definir_aviso(self, chat_id: int, ativo: bool) -> Pareamento | None:
        with self._conn.transaction(), self._conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"UPDATE pessoa_telegram SET aviso_ativo = %s WHERE chat_id = %s RETURNING {_COLUNAS}",
                (ativo, chat_id),
            )
            return _pareamento(cur.fetchone())

    def definir_nota_minima(self, pessoa_id: int, nota_minima: int) -> Pareamento | None:
        with self._conn.transaction(), self._conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"UPDATE pessoa_telegram SET nota_minima = %s WHERE pessoa_id = %s RETURNING {_COLUNAS}",
                (nota_minima, pessoa_id),
            )
            return _pareamento(cur.fetchone())

    def obter_estado(self, pessoa_id: int) -> dict | None:
        with self._conn.cursor() as cur:
            cur.execute("SELECT estado FROM estado_mensageiro WHERE pessoa_id = %s", (pessoa_id,))
            linha = cur.fetchone()
        return linha[0] if linha is not None else None

    def gravar_estado(self, pessoa_id: int, estado: dict) -> None:
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                "INSERT INTO estado_mensageiro (pessoa_id, estado, atualizado_em) VALUES (%s, %s, now()) "
                "ON CONFLICT (pessoa_id) DO UPDATE SET estado = EXCLUDED.estado, atualizado_em = now()",
                (pessoa_id, Jsonb(estado)),
            )

    def avisadas(self, pessoa_id: int) -> set[str]:
        with self._conn.cursor() as cur:
            cur.execute("SELECT vaga_url FROM aviso_vaga WHERE pessoa_id = %s", (pessoa_id,))
            return {url for (url,) in cur.fetchall()}

    def registrar_avisos(self, pessoa_id: int, urls: Iterable[str], estado: EstadoAviso) -> None:
        urls = list(dict.fromkeys(urls))
        if not urls:
            return
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO aviso_vaga (pessoa_id, vaga_url, estado) VALUES (%s, %s, %s) "
                    "ON CONFLICT (pessoa_id, vaga_url) DO NOTHING",
                    [(pessoa_id, url, EstadoAviso(estado).value) for url in urls],
                )
        except errors.ForeignKeyViolation:
            raise DadoInvalido("vaga não encontrada no histórico") from None

    def gravar_mensagem(self, pessoa_id: int, direcao: Direcao, texto: str, agora: datetime) -> Mensagem:
        with self._conn.transaction(), self._conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "INSERT INTO mensagem_agente (pessoa_id, direcao, texto, criada_em) VALUES (%s, %s, %s, %s) "
                "RETURNING id, pessoa_id, direcao, texto, criada_em",
                (pessoa_id, Direcao(direcao).value, texto, agora),
            )
            mensagem = _mensagem(cur.fetchone())
            cur.execute(
                "DELETE FROM mensagem_agente WHERE pessoa_id = %(p)s AND id NOT IN ("
                "SELECT id FROM mensagem_agente WHERE pessoa_id = %(p)s ORDER BY id DESC LIMIT %(max)s)",
                {"p": pessoa_id, "max": MAX_MENSAGENS_POR_PESSOA},
            )
            return mensagem

    def mensagens(self, pessoa_id: int, limite: int) -> list[Mensagem]:
        if limite <= 0:
            return []
        with self._conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT id, pessoa_id, direcao, texto, criada_em FROM mensagem_agente "
                "WHERE pessoa_id = %s ORDER BY id DESC LIMIT %s",
                (pessoa_id, limite),
            )
            return [_mensagem(linha) for linha in reversed(cur.fetchall())]

    # --- Timers do bot ------------------------------------------------------------------------------------------

    def criar_timer(self, pessoa_id: int, tipo: TipoTimer, vence_em: datetime, dados: dict, agora: datetime) -> Timer | None:
        with self._conn.transaction(), self._conn.cursor(row_factory=dict_row) as cur:
            # A trava na linha do pareamento serializa os POSTs da pessoa (o teto não estoura) e o desparear (que
            # apaga a linha): ou o timer nasce antes e é cancelado junto, ou a pessoa já não está pareada.
            cur.execute("SELECT 1 FROM pessoa_telegram WHERE pessoa_id = %s FOR UPDATE", (pessoa_id,))
            if cur.fetchone() is None:
                return None
            cur.execute(
                "SELECT count(*) AS n FROM timer_agente WHERE pessoa_id = %s AND estado = 'ativo'", (pessoa_id,)
            )
            if cur.fetchone()["n"] >= MAX_TIMERS_ATIVOS:
                raise DadoInvalido(f"a pessoa já tem {MAX_TIMERS_ATIVOS} timers ativos")
            cur.execute(
                "INSERT INTO timer_agente (pessoa_id, tipo, vence_em, dados, criado_em, atualizado_em) "
                f"VALUES (%s, %s, %s, %s, %s, %s) RETURNING {_COLUNAS_TIMER}",
                (pessoa_id, TipoTimer(tipo).value, vence_em, Jsonb(dados), agora, agora),
            )
            return _timer(cur.fetchone())

    def timers_ativos(self, pessoa_id: int, tipo: TipoTimer | None = None) -> list[Timer]:
        with self._conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT {_COLUNAS_TIMER} FROM timer_agente WHERE pessoa_id = %(p)s AND estado = 'ativo' "
                "AND (%(tipo)s::text IS NULL OR tipo = %(tipo)s::text) ORDER BY vence_em, id",
                {"p": pessoa_id, "tipo": TipoTimer(tipo).value if tipo is not None else None},
            )
            return [_timer(linha) for linha in cur.fetchall()]

    def timers_vencidos(self, agora: datetime, limite: int) -> list[tuple[Timer, int]]:
        if limite <= 0:
            return []
        colunas = ", ".join(f"t.{c.strip()}" for c in _COLUNAS_TIMER.split(","))
        with self._conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT {colunas}, p.chat_id FROM timer_agente t JOIN pessoa_telegram p ON p.pessoa_id = t.pessoa_id "
                "WHERE t.estado = 'ativo' AND t.vence_em <= %s ORDER BY t.vence_em, t.id LIMIT %s",
                (agora, limite),
            )
            return [(_timer(linha), linha["chat_id"]) for linha in cur.fetchall()]

    def disparar_timer(
        self, timer_id: int, agora: datetime, reagendar_para: datetime | None, dados: dict | None
    ) -> Timer | None:
        with self._conn.transaction(), self._conn.cursor(row_factory=dict_row) as cur:
            if reagendar_para is None:
                cur.execute(
                    "UPDATE timer_agente SET estado = 'disparado', atualizado_em = %s "
                    f"WHERE id = %s AND estado = 'ativo' RETURNING {_COLUNAS_TIMER}",
                    (agora, timer_id),
                )
            else:
                cur.execute(
                    "UPDATE timer_agente SET vence_em = %s, dados = COALESCE(%s, dados), atualizado_em = %s "
                    f"WHERE id = %s AND estado = 'ativo' RETURNING {_COLUNAS_TIMER}",
                    (reagendar_para, Jsonb(dados) if dados is not None else None, agora, timer_id),
                )
            linha = cur.fetchone()
            if linha is not None:
                return _timer(linha)
            cur.execute("SELECT 1 FROM timer_agente WHERE id = %s", (timer_id,))
            if cur.fetchone() is None:
                return None
        raise TimerNaoAtivo()

    def cancelar_timer(self, pessoa_id: int, timer_id: int, agora: datetime) -> bool:
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                "UPDATE timer_agente SET estado = 'cancelado', atualizado_em = %s "
                "WHERE id = %s AND pessoa_id = %s AND estado = 'ativo'",
                (agora, timer_id, pessoa_id),
            )
            return cur.rowcount > 0
