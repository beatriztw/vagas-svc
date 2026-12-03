"""Mensageiro do Telegram contra um Postgres de verdade. Só roda com PGHOST definido (o CI sobe um postgres:16-alpine).

Mesmo esquema descartável de `test_postgres_pedido_ia` (todas as migrations, duas vezes). Pessoas, vagas, chats e
textos são inventados e escritos à mão.
"""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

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


if __name__ == "__main__":
    unittest.main()
