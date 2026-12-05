"""Mensageiro do Telegram contra um Postgres de verdade. Só roda com PGHOST definido (o CI sobe um postgres:16-alpine).

Mesmo esquema descartável de `test_postgres_pedido_ia` (todas as migrations, duas vezes). Pessoas, vagas, chats e
textos são inventados e escritos à mão.
"""

import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from src.model.perfil import Perfil

from tests.test_postgres_pedido_ia import _conexao_extra, _schema

URL_A = "https://exemplo.com/vaga-a"
URL_B = "https://exemplo.com/vaga-b"
AGORA = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
HASH_1 = "1" * 64
HASH_2 = "2" * 64


@unittest.skipUnless(os.environ.get("PGHOST"), "PGHOST não definido: integração com Postgres pulada")
class MensageiroPostgresTest(unittest.TestCase):
    def setUp(self):
        from src.model.vaga_externa import VagaExterna
        from src.repository.mensageiro_postgres import MensageiroRepositoryPostgres
        from src.repository.postgres import VagaEncontradaRepositoryPostgres

        self.conn, self.schema = _schema(self)
        self.conn.execute("INSERT INTO pessoa (id, nome_exibicao) VALUES (2, 'Pessoa 2')")
        # A mesma URL A nas duas pessoas; a B só na pessoa 1.
        VagaEncontradaRepositoryPostgres(self.conn, 1).registrar(
            [VagaExterna(titulo="Analista", empresa="Acme", plataforma="Remotar", url=u) for u in (URL_A, URL_B)], "dados"
        )
        VagaEncontradaRepositoryPostgres(self.conn, 2).registrar(
            [VagaExterna(titulo="Analista", empresa="Acme", plataforma="Remotar", url=URL_A)], "dados"
        )
        self.classe = MensageiroRepositoryPostgres
        self.repo = MensageiroRepositoryPostgres(self.conn)

    def test_codigo_pareia_uma_vez_e_o_vencido_nao(self):
        self.repo.gravar_codigo(1, HASH_1, AGORA + timedelta(minutes=15))
        pareamento = self.repo.parear(HASH_1, 555, AGORA)
        self.assertEqual((pareamento.pessoa_id, pareamento.chat_id, pareamento.aviso_ativo, pareamento.nota_minima), (1, 555, True, 70))
        self.assertIsNone(self.repo.parear(HASH_1, 555, AGORA))

        self.repo.gravar_codigo(2, HASH_2, AGORA)
        self.assertIsNone(self.repo.parear(HASH_2, 777, AGORA))
        self.assertIsNone(self.repo.da_pessoa(2))

    def test_codigo_novo_troca_o_anterior(self):
        self.repo.gravar_codigo(1, HASH_1, AGORA + timedelta(minutes=15))
        self.repo.gravar_codigo(1, HASH_2, AGORA + timedelta(minutes=15))
        self.assertIsNone(self.repo.parear(HASH_1, 555, AGORA))
        self.assertEqual(self.repo.parear(HASH_2, 555, AGORA).pessoa_id, 1)

    def test_chat_muda_de_pessoa_e_pessoa_troca_de_chat(self):
        self.repo.gravar_codigo(1, HASH_1, AGORA + timedelta(minutes=15))
        self.repo.parear(HASH_1, 555, AGORA)
        self.repo.gravar_codigo(2, HASH_2, AGORA + timedelta(minutes=15))
        self.repo.parear(HASH_2, 555, AGORA)
        self.assertIsNone(self.repo.da_pessoa(1))
        self.assertEqual(self.repo.do_chat(555).pessoa_id, 2)

        self.repo.gravar_codigo(2, HASH_1, AGORA + timedelta(minutes=15))
        self.repo.parear(HASH_1, 666, AGORA)
        self.assertIsNone(self.repo.do_chat(555))
        self.assertEqual([(p.pessoa_id, p.chat_id) for p in self.repo.listar()], [(2, 666)])

    def test_dois_starts_com_o_mesmo_codigo_so_um_pareia(self):
        self.repo.gravar_codigo(1, HASH_1, AGORA + timedelta(minutes=15))
        repos = [self.classe(_conexao_extra(self, self.schema)) for _ in range(2)]
        with ThreadPoolExecutor(2) as executor:
            resultados = list(executor.map(lambda par: par[0].parear(HASH_1, par[1], AGORA), zip(repos, (555, 666))))
        self.assertEqual(sum(r is not None for r in resultados), 1)

    def test_aviso_desparear_e_codigo_some_junto(self):
        self.repo.gravar_codigo(1, HASH_1, AGORA + timedelta(minutes=15))
        self.repo.parear(HASH_1, 555, AGORA)
        self.assertFalse(self.repo.definir_aviso(555, False).aviso_ativo)
        self.assertIsNone(self.repo.definir_aviso(999, False))
        self.repo.gravar_codigo(1, HASH_2, AGORA + timedelta(minutes=15))
        self.assertTrue(self.repo.desparear_pessoa(1))
        self.assertFalse(self.repo.desparear_pessoa(1))
        self.assertIsNone(self.repo.parear(HASH_2, 555, AGORA))

    def test_avisos_por_pessoa_com_fk_composta(self):
        from src.model.erros import DadoInvalido

        self.repo.registrar_avisos(1, [URL_A, URL_B, URL_A], "enviado")
        self.repo.registrar_avisos(1, [URL_A], "silenciado")  # já tratada: fica como estava
        self.assertEqual(self.repo.avisadas(1), {URL_A, URL_B})
        self.assertEqual(self.repo.avisadas(2), set())
        estado = self.conn.execute("SELECT estado FROM aviso_vaga WHERE pessoa_id = 1 AND vaga_url = %s", (URL_A,)).fetchone()
        self.assertEqual(estado, ("enviado",))
        with self.assertRaises(DadoInvalido):
            self.repo.registrar_avisos(2, [URL_B], "enviado")  # a B não é da pessoa 2
        self.assertEqual(self.repo.avisadas(2), set())

    def test_mensagens_por_pessoa_em_ordem_e_com_teto(self):
        from src.model.mensageiro import MAX_MENSAGENS_POR_PESSOA

        for i in range(MAX_MENSAGENS_POR_PESSOA + 3):
            self.repo.gravar_mensagem(1, "entrada", f"m{i}", AGORA)
        self.repo.gravar_mensagem(2, "saida", "da outra", AGORA)
        ultimas = self.repo.mensagens(1, 2)
        self.assertEqual([m.texto for m in ultimas], [f"m{MAX_MENSAGENS_POR_PESSOA + 1}", f"m{MAX_MENSAGENS_POR_PESSOA + 2}"])
        total = self.conn.execute("SELECT count(*) FROM mensagem_agente WHERE pessoa_id = 1").fetchone()[0]
        self.assertEqual(total, MAX_MENSAGENS_POR_PESSOA)
        self.assertEqual([m.texto for m in self.repo.mensagens(2, 10)], ["da outra"])
        self.assertEqual(self.repo.mensagens(1, 0), [])

    def test_nota_minima_so_da_pessoa_pareada(self):
        self.repo.gravar_codigo(1, HASH_1, AGORA + timedelta(minutes=15))
        self.repo.parear(HASH_1, 555, AGORA)
        self.assertEqual(self.repo.definir_nota_minima(1, 85).nota_minima, 85)
        self.assertEqual(self.repo.da_pessoa(1).nota_minima, 85)
        self.assertIsNone(self.repo.definir_nota_minima(2, 85))  # a 2 não está pareada

    def test_estado_por_pessoa_jsonb_e_apagado_ao_parear_e_desparear(self):
        import psycopg

        self.assertIsNone(self.repo.obter_estado(1))
        estado = {"lista": [URL_A, URL_B], "esperando": {"acao": "salvar", "n": 2}, "texto": "ação"}
        self.repo.gravar_estado(1, estado)
        self.repo.gravar_estado(1, {**estado, "n": 3})  # upsert: uma linha por pessoa
        self.repo.gravar_estado(2, {"da": "outra"})
        self.assertEqual(self.repo.obter_estado(1), {**estado, "n": 3})
        self.assertEqual(self.repo.obter_estado(2), {"da": "outra"})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM estado_mensageiro").fetchone()[0], 2)
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute("INSERT INTO estado_mensageiro (pessoa_id, estado) VALUES (2, '[1]') "
                              "ON CONFLICT (pessoa_id) DO UPDATE SET estado = EXCLUDED.estado")

        self.repo.gravar_codigo(1, HASH_1, AGORA + timedelta(minutes=15))
        self.repo.parear(HASH_1, 555, AGORA)
        self.assertIsNone(self.repo.obter_estado(1))
        self.assertEqual(self.repo.obter_estado(2), {"da": "outra"})
        self.repo.gravar_estado(1, {"x": 1})
        self.repo.desparear_pessoa(1)
        self.assertIsNone(self.repo.obter_estado(1))


@unittest.skipUnless(os.environ.get("PGHOST"), "PGHOST não definido: integração com Postgres pulada")
class TimersPostgresTest(unittest.TestCase):
    """`timer_agente` (migration 020): as duas pessoas pareadas, cada uma no seu chat."""

    def setUp(self):
        from src.repository.mensageiro_postgres import MensageiroRepositoryPostgres

        self.conn, self.schema = _schema(self)
        self.conn.execute("INSERT INTO pessoa (id, nome_exibicao) VALUES (2, 'Pessoa 2')")
        self.classe = MensageiroRepositoryPostgres
        self.repo = MensageiroRepositoryPostgres(self.conn)
        for pessoa_id, codigo, chat in ((1, HASH_1, 555), (2, HASH_2, 666)):
            self.repo.gravar_codigo(pessoa_id, codigo, AGORA + timedelta(minutes=15))
            self.repo.parear(codigo, chat, AGORA)

    def criar(self, pessoa_id, minutos, tipo="lembrete", dados=None):
        from src.model.mensageiro import TipoTimer

        return self.repo.criar_timer(
            pessoa_id, TipoTimer(tipo), AGORA + timedelta(minutes=minutos), dados or {"texto": "x"}, AGORA
        )

    def estado(self, timer_id):
        return self.conn.execute("SELECT estado FROM timer_agente WHERE id = %s", (timer_id,)).fetchone()[0]

    def test_cria_lista_ativos_por_vence_em_e_por_tipo(self):
        tarde = self.criar(2, 120, dados={"texto": "ação", "vaga_url": URL_A})
        cedo = self.criar(2, 5, "acompanhar", {"tipo_pedido": "coleta", "pedido_id": None})
        self.criar(1, 1)
        self.assertEqual((tarde.pessoa_id, tarde.tipo.value, tarde.estado.value), (2, "lembrete", "ativo"))
        self.assertEqual((tarde.dados, tarde.vence_em, tarde.criado_em), ({"texto": "ação", "vaga_url": URL_A}, AGORA + timedelta(minutes=120), AGORA))
        self.assertEqual([t.id for t in self.repo.timers_ativos(2)], [cedo.id, tarde.id])
        self.assertEqual([t.id for t in self.repo.timers_ativos(2, tarde.tipo)], [tarde.id])
        self.assertTrue(self.repo.cancelar_timer(2, cedo.id, AGORA))
        self.assertEqual([t.id for t in self.repo.timers_ativos(2)], [tarde.id])

    def test_pessoa_sem_pareamento_nao_cria_e_teto_de_ativos(self):
        from src.model.erros import DadoInvalido
        from src.model.mensageiro import MAX_TIMERS_ATIVOS

        self.repo.desparear_pessoa(1)
        self.assertIsNone(self.criar(1, 5))
        for _ in range(MAX_TIMERS_ATIVOS):
            self.criar(2, 5)
        with self.assertRaises(DadoInvalido):
            self.criar(2, 5)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM timer_agente").fetchone()[0], MAX_TIMERS_ATIVOS)

    def test_teto_vale_com_dois_pedidos_juntos(self):
        from src.model.erros import DadoInvalido
        from src.model.mensageiro import MAX_TIMERS_ATIVOS, TipoTimer

        for _ in range(MAX_TIMERS_ATIVOS - 1):
            self.criar(2, 5)
        repos = [self.classe(_conexao_extra(self, self.schema)) for _ in range(2)]

        def criar(repo):
            try:
                return repo.criar_timer(2, TipoTimer.LEMBRETE, AGORA, {}, AGORA)
            except DadoInvalido:
                return None

        with ThreadPoolExecutor(2) as executor:
            resultados = list(executor.map(criar, repos))
        self.assertEqual(sum(r is not None for r in resultados), 1)
        self.assertEqual(len(self.repo.timers_ativos(2)), MAX_TIMERS_ATIVOS)

    def test_cancelar_so_o_ativo_da_pessoa(self):
        dela = self.criar(2, 5)
        self.assertFalse(self.repo.cancelar_timer(1, dela.id, AGORA))
        self.assertEqual(self.estado(dela.id), "ativo")
        self.assertTrue(self.repo.cancelar_timer(2, dela.id, AGORA))
        self.assertFalse(self.repo.cancelar_timer(2, dela.id, AGORA))
        self.assertEqual(self.estado(dela.id), "cancelado")

    def test_vencidos_so_ativos_ja_vencidos_de_pareadas_do_mais_antigo(self):
        dois = self.criar(2, -30)
        um = self.criar(1, -10)
        self.criar(2, 30)  # ainda não venceu
        cancelado = self.criar(2, -40)
        self.repo.cancelar_timer(2, cancelado.id, AGORA)
        disparado = self.criar(1, -50)
        self.repo.disparar_timer(disparado.id, AGORA, None, None)

        vencidos = self.repo.timers_vencidos(AGORA, 50)
        self.assertEqual([(t.id, chat) for t, chat in vencidos], [(dois.id, 666), (um.id, 555)])
        self.assertEqual([t.id for t, _ in self.repo.timers_vencidos(AGORA, 1)], [dois.id])
        self.assertEqual(self.repo.timers_vencidos(AGORA, 0), [])
        # Pareamento sumido sem passar pelo desparear: o timer ativo não vai para chat nenhum.
        self.conn.execute("DELETE FROM pessoa_telegram WHERE pessoa_id = 1")
        self.assertEqual([t.id for t, _ in self.repo.timers_vencidos(AGORA, 50)], [dois.id])

    def test_disparar_e_reagendar(self):
        from src.model.mensageiro import TimerNaoAtivo

        timer = self.criar(2, -1, "acompanhar", {"rotulo": "Coleta"})
        depois = AGORA + timedelta(minutes=1)
        reagendado = self.repo.disparar_timer(timer.id, AGORA, depois, {"rotulo": "Coleta", "tentativas": 2})
        self.assertEqual((reagendado.estado.value, reagendado.vence_em, reagendado.dados),
                         ("ativo", depois, {"rotulo": "Coleta", "tentativas": 2}))
        self.assertEqual(self.repo.disparar_timer(timer.id, AGORA, depois + timedelta(minutes=1), None).dados,
                         {"rotulo": "Coleta", "tentativas": 2})
        self.assertEqual(self.repo.timers_vencidos(AGORA, 50), [])

        disparado = self.repo.disparar_timer(timer.id, AGORA, None, None)
        self.assertEqual(disparado.estado.value, "disparado")
        with self.assertRaises(TimerNaoAtivo):
            self.repo.disparar_timer(timer.id, AGORA, None, None)
        with self.assertRaises(TimerNaoAtivo):
            self.repo.disparar_timer(timer.id, AGORA, depois, None)
        self.assertIsNone(self.repo.disparar_timer(999999, AGORA, None, None))

    def test_desparear_cancela_os_ativos_so_da_pessoa(self):
        do_um = self.criar(1, 5)
        do_dois = self.criar(2, 5)
        self.repo.desparear_pessoa(1)
        self.assertEqual((self.estado(do_um.id), self.estado(do_dois.id)), ("cancelado", "ativo"))
        self.repo.gravar_codigo(1, HASH_1, AGORA + timedelta(minutes=15))
        self.repo.parear(HASH_1, 555, AGORA)
        self.assertEqual(self.repo.timers_ativos(1), [])

    def test_desparear_no_meio_de_um_criar_timer_cancela_o_timer_novo(self):
        """O `criar_timer` de outra conexão segura a trava do pareamento e grava; o desparear chega no meio."""
        outra = _conexao_extra(self, self.schema)
        terminou = threading.Event()

        def desparear():
            self.classe(_conexao_extra(self, self.schema)).desparear_pessoa(2)
            terminou.set()

        executor = ThreadPoolExecutor(1)
        self.addCleanup(executor.shutdown)
        with outra.transaction():
            outra.execute("SELECT 1 FROM pessoa_telegram WHERE pessoa_id = 2 FOR UPDATE")
            timer_id = outra.execute(
                "INSERT INTO timer_agente (pessoa_id, tipo, vence_em) VALUES (2, 'lembrete', now()) RETURNING id"
            ).fetchone()[0]
            futuro = executor.submit(desparear)
            time.sleep(0.5)
            self.assertFalse(terminou.is_set())  # esperando a trava do criar_timer
        # O criar_timer confirmou; o desparear segue e tem que cancelar o timer que acabou de nascer.
        futuro.result(10)
        self.assertIsNone(self.repo.da_pessoa(2))
        self.assertEqual(self.estado(timer_id), "cancelado")

    def test_parear_que_muda_o_par_cancela_e_o_mesmo_par_mantem(self):
        do_um = self.criar(1, 5)
        do_dois = self.criar(2, 5)
        self.repo.gravar_codigo(2, HASH_2, AGORA + timedelta(minutes=15))
        self.repo.parear(HASH_2, 666, AGORA)  # o mesmo chat de antes
        self.assertEqual(self.estado(do_dois.id), "ativo")
        self.repo.gravar_codigo(2, HASH_2, AGORA + timedelta(minutes=15))
        self.repo.parear(HASH_2, 555, AGORA)  # o chat da pessoa 1 passa para a 2
        self.assertEqual((self.estado(do_um.id), self.estado(do_dois.id)), ("cancelado", "cancelado"))

    def test_banco_recusa_dados_que_nao_sao_objeto_e_tipo_estranho(self):
        import psycopg

        for valores in (("lembrete", "[1]"), ("alarme", "{}")):
            with self.subTest(valores=valores):
                with self.assertRaises(psycopg.errors.CheckViolation):
                    self.conn.execute(
                        "INSERT INTO timer_agente (pessoa_id, tipo, vence_em, dados) VALUES (1, %s, now(), %s::jsonb)",
                        valores,
                    )


@unittest.skipUnless(os.environ.get("PGHOST"), "PGHOST não definido: integração com Postgres pulada")
class CandidaturasParadasPostgresTest(unittest.TestCase):
    """`GET .../candidaturas/paradas` com candidaturas e timers no Postgres (a mesma URL nas duas pessoas)."""

    def setUp(self):
        from types import SimpleNamespace

        from src.model.vaga_externa import VagaExterna
        from src.repository.candidatura_postgres import CandidaturaRepositoryPostgres
        from src.repository.mensageiro_postgres import MensageiroRepositoryPostgres
        from src.repository.pessoa_postgres import PessoaRepositoryPostgres
        from src.repository.postgres import VagaEncontradaRepositoryPostgres
        from src.service.candidatura_service import CandidaturaService
        from src.service.mensageiro_ferramentas import FerramentasMensageiro
        from src.service.mensageiro_service import MensageiroService

        self.conn, self.schema = _schema(self)
        self.conn.execute("INSERT INTO pessoa (id, nome_exibicao) VALUES (2, 'Pessoa 2')")
        for pessoa_id in (1, 2):
            VagaEncontradaRepositoryPostgres(self.conn, pessoa_id).registrar(
                [VagaExterna(titulo=f"Analista {pessoa_id}", empresa="Acme", plataforma="Remotar", url=u) for u in (URL_A, URL_B)],
                "dados",
            )
        repo = MensageiroRepositoryPostgres(self.conn)
        for pessoa_id, codigo, chat in ((1, HASH_1, 555), (2, HASH_2, 666)):
            repo.gravar_codigo(pessoa_id, codigo, AGORA + timedelta(minutes=15))
            repo.parear(codigo, chat, AGORA)
        self.candidaturas = {p: CandidaturaRepositoryPostgres(self.conn, p) for p in (1, 2)}
        contexto = lambda p: SimpleNamespace(candidaturas=CandidaturaService(self.candidaturas[p]))  # noqa: E731
        self.mensageiro = MensageiroService(repo, PessoaRepositoryPostgres(self.conn), contexto, relogio=lambda: AGORA)
        self.ferramentas = FerramentasMensageiro(self.mensageiro, None, relogio=lambda: AGORA)

    def candidatar(self, pessoa_id, url, status, dias_parada):
        c, _ = self.candidaturas[pessoa_id].criar(url)
        self.candidaturas[pessoa_id].atualizar_status(c.id, status)
        self.conn.execute(
            "UPDATE candidatura SET atualizada_em = %s WHERE id = %s", (AGORA - timedelta(days=dias_parada), c.id)
        )
        return c.id

    def test_status_dias_timer_ativo_e_pessoa(self):
        enviada = self.candidatar(2, URL_A, "enviada", 10)
        entrevista = self.candidatar(2, URL_B, "entrevista", 7)
        self.candidatar(1, URL_A, "recusada", 30)
        recente = self.candidatar(1, URL_B, "em_analise", 3)

        self.assertEqual([c["id"] for c in self.ferramentas.candidaturas_paradas(2)], [enviada, entrevista])
        self.assertEqual([c["titulo"] for c in self.ferramentas.candidaturas_paradas(2)], ["Analista 2", "Analista 2"])
        self.assertEqual(self.ferramentas.candidaturas_paradas(1), [])
        self.assertEqual([c["id"] for c in self.ferramentas.candidaturas_paradas(1, dias=3)], [recente])
        self.assertEqual([c["id"] for c in self.ferramentas.candidaturas_paradas(2, dias=8)], [enviada])

        timer = self.mensageiro.criar_timer(2, "candidatura_parada", (AGORA + timedelta(days=7)).isoformat(), {"candidatura_id": enviada})
        self.mensageiro.criar_timer(1, "candidatura_parada", (AGORA + timedelta(days=7)).isoformat(), {"candidatura_id": entrevista})
        self.assertEqual([c["id"] for c in self.ferramentas.candidaturas_paradas(2)], [entrevista])
        self.mensageiro.disparar_timer(timer.id)
        self.assertEqual([c["id"] for c in self.ferramentas.candidaturas_paradas(2)], [enviada, entrevista])


@unittest.skipUnless(os.environ.get("PGHOST"), "PGHOST não definido: integração com Postgres pulada")
class PerfilConcorrentePostgresTest(unittest.TestCase):
    """O PATCH do perfil pelo mensageiro (`PerfilBuscaRepository.atualizar`) não perde escrita concorrente."""

    def setUp(self):
        from src.repository.postgres import PerfilBuscaRepositoryPostgres

        self.conn, self.schema = _schema(self)
        self.conn.execute("INSERT INTO pessoa (id, nome_exibicao) VALUES (2, 'Pessoa 2')")
        self.classe = PerfilBuscaRepositoryPostgres
        self.classe(self.conn, 1).salvar(Perfil(termos=["inicial"]))
        self.classe(self.conn, 2).salvar(Perfil(termos=["da outra"]))

    def _concorrentes(self, segunda):
        """A 1ª mudança lê e segura a trava por um tempo; a `segunda` (noutra conexão) começa no meio dela."""
        leu = threading.Event()
        repo_a = self.classe(_conexao_extra(self, self.schema), 1)

        def lenta(atual):
            leu.set()
            time.sleep(0.5)
            return replace(atual, termos=[*atual.termos, "da primeira"])

        def depois_de_ler():
            self.assertTrue(leu.wait(5))
            segunda(self.classe(_conexao_extra(self, self.schema), 1))

        with ThreadPoolExecutor(2) as executor:
            primeira = executor.submit(repo_a.atualizar, lenta)
            outra = executor.submit(depois_de_ler)
            primeira.result(10)
            outra.result(10)

    def test_dois_patches_juntos_nao_se_atropelam(self):
        self._concorrentes(lambda repo: repo.atualizar(lambda atual: replace(atual, termos=[*atual.termos, "da segunda"])))
        self.assertEqual(self.classe(self.conn, 1).obter().termos, ["inicial", "da primeira", "da segunda"])
        self.assertEqual(self.classe(self.conn, 2).obter().termos, ["da outra"])

    def test_put_no_meio_do_patch_espera_e_nao_e_apagado(self):
        self._concorrentes(lambda repo: repo.salvar(Perfil(termos=["do put"])))
        # O PUT esperou o PATCH terminar e gravou por cima, inteiro: nada misturado, nada perdido do PUT.
        self.assertEqual(self.classe(self.conn, 1).obter().termos, ["do put"])

    def test_antes_e_depois_e_sem_perfil(self):
        self.conn.execute("DELETE FROM perfil_busca WHERE pessoa_id = 1")
        antes, depois = self.classe(self.conn, 1).atualizar(lambda atual: Perfil(termos=["novo", "novo"]))
        self.assertIsNone(antes)
        self.assertEqual(depois.termos, ["novo"])

    def test_mudanca_invalida_nao_grava(self):
        from src.model.erros import DadoInvalido

        with self.assertRaises(DadoInvalido):
            self.classe(self.conn, 1).atualizar(lambda atual: replace(atual, publicada_desde_dias=0))
        self.assertEqual(self.classe(self.conn, 1).obter().termos, ["inicial"])


if __name__ == "__main__":
    unittest.main()
