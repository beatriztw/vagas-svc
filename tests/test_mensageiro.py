"""Mensageiro do Telegram: pareamento pela tela, avisos de vaga com nota alta, resumo e conversa (`/interno/mensageiro`).

Tudo escrito à mão: pessoas, vagas, códigos e chats inventados (nada aqui é resposta gravada nem dado real).
As notas da IA entram trocando `notas_compatibilidade` do repositório de pedidos da pessoa: é a única fonte de
`notas_validas`, a mesma leitura que a tela usa.
"""

import os
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from src.model.mensageiro import MAX_MENSAGENS_POR_PESSOA, VALIDADE_CODIGO, hash_do_codigo, normalizar_codigo
from src.model.pedido_ia import Faixa, NotaIA
from src.repository.mensageiro import MensageiroRepositoryMemoria
from tests.test_seletor_pessoa import HX, JSON, Mundo, _base, vaga

TOKEN = "token-do-mensageiro-de-teste"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ESCRITA = {**AUTH, **JSON}
CHAT_UM = 111111
CHAT_DOIS = 222222
URL_X = "https://exemplo.test/vaga/x"  # nas duas pessoas
URL_Y = "https://exemplo.test/vaga/y"  # só na pessoa 2
URL_Z = "https://exemplo.test/vaga/z"  # só na pessoa 2


def nota(n: int) -> NotaIA:
    return NotaIA(n, Faixa.ALTA if n >= 70 else Faixa.MEDIA if n >= 40 else Faixa.BAIXA)


class Base(unittest.TestCase):
    def setUp(self):
        ambiente = mock.patch.dict(os.environ, {"VAGAS_MENSAGEIRO_TOKEN": TOKEN, "TELEGRAM_BOT_USERNAME": "teste_bot"})
        ambiente.start()
        self.addCleanup(ambiente.stop)
        os.environ.pop("VAGAS_MENSAGEIRO_TOKEN_FILE", None)
        self.m = Mundo()
        for i in self.m.ids:
            self.m.curriculos[i].salvar(_base(f"Base de teste {i}"))
        self.api = self.m.cliente()
        self.servico = self.m.app.state.mensageiro

    def dar_notas(self, pessoa_id: int, notas: dict[str, int]):
        self.m.pedidos[pessoa_id].notas_compatibilidade = lambda base_id, versao: {u: nota(n) for u, n in notas.items()}

    def codigo_pela_tela(self, pessoa_id: int) -> str:
        r = self.api.post("/tela/telegram/codigo", headers={**HX, "X-Person-Id": str(pessoa_id)})
        self.assertEqual(r.status_code, 200, r.text)
        achado = re.search(r"/start ([A-Z0-9]{8})</code>", r.text)
        self.assertIsNotNone(achado, r.text)
        return achado.group(1)

    def parear(self, pessoa_id: int, chat_id: int) -> dict:
        r = self.api.post(
            "/interno/mensageiro/pareamentos",
            headers=ESCRITA,
            json={"codigo": self.codigo_pela_tela(pessoa_id), "chat_id": chat_id},
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def avisos(self) -> dict[int, list[dict]]:
        r = self.api.get("/interno/mensageiro/avisos", headers=AUTH)
        self.assertEqual(r.status_code, 200, r.text)
        return {p["pessoa_id"]: p for p in r.json()["pessoas"]}


class TokenTest(Base):
    def test_sem_token_configurado_responde_503(self):
        with mock.patch.dict(os.environ, {"VAGAS_MENSAGEIRO_TOKEN": ""}):
            r = self.api.get("/interno/mensageiro/avisos", headers=AUTH)
        self.assertEqual(r.status_code, 503)

    def test_sem_bearer_ou_com_o_token_do_worker_de_ia_e_401(self):
        with mock.patch.dict(os.environ, {"VAGAS_IA_TOKEN": "token-do-worker"}):
            for cabecalho in ({}, {"Authorization": "Bearer token-do-worker"}, {"Authorization": TOKEN}):
                with self.subTest(cabecalho=cabecalho):
                    r = self.api.get("/interno/mensageiro/avisos", headers=cabecalho)
                    self.assertEqual(r.status_code, 401)
                    self.assertEqual(r.headers["WWW-Authenticate"], "Bearer")

    def test_token_lido_do_arquivo(self):
        with mock.patch("builtins.open", mock.mock_open(read_data=" outro-token \n")):
            with mock.patch.dict(os.environ, {"VAGAS_MENSAGEIRO_TOKEN_FILE": "/run/secrets/x"}):
                self.assertEqual(self.api.get("/interno/mensageiro/avisos", headers=AUTH).status_code, 401)
                r = self.api.get("/interno/mensageiro/avisos", headers={"Authorization": "Bearer outro-token"})
        self.assertEqual(r.status_code, 200)

    def test_escrita_sem_content_type_json_e_415(self):
        r = self.api.post("/interno/mensageiro/pareamentos", headers=AUTH, content=b'{"codigo":"x","chat_id":1}')
        self.assertEqual(r.status_code, 415)


class PareamentoTest(Base):
    def test_tela_mostra_codigo_e_link_do_bot(self):
        r = self.api.post("/tela/telegram/codigo", headers={**HX, "X-Person-Id": "2"})
        codigo = re.search(r"/start ([A-Z0-9]{8})</code>", r.text).group(1)
        self.assertIn(f"https://t.me/teste_bot?start={codigo}", r.text)

    def test_username_invalido_nao_vira_link(self):
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_USERNAME": "javascript:alert(1)//bot"}):
            r = self.api.post("/tela/telegram/codigo", headers={**HX, "X-Person-Id": "2"})
        self.assertNotIn("t.me", r.text)
        self.assertIn("/start ", r.text)

    def test_gerar_codigo_exige_htmx(self):
        r = self.api.post("/tela/telegram/codigo", headers={"X-Person-Id": "2"})
        self.assertEqual(r.status_code, 403)

    def test_codigo_pareia_a_pessoa_da_tela_e_vale_uma_vez(self):
        codigo = self.codigo_pela_tela(2)
        r = self.api.post("/interno/mensageiro/pareamentos", headers=ESCRITA, json={"codigo": codigo.lower(), "chat_id": CHAT_DOIS})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["pessoa_id"], 2)
        self.assertEqual(r.json()["nota_minima"], 70)

        de_novo = self.api.post("/interno/mensageiro/pareamentos", headers=ESCRITA, json={"codigo": codigo, "chat_id": CHAT_UM})
        self.assertEqual(de_novo.status_code, 404)
        self.assertEqual(self.api.get(f"/interno/mensageiro/chats/{CHAT_UM}", headers=AUTH).status_code, 404)
        self.assertEqual(self.api.get(f"/interno/mensageiro/chats/{CHAT_DOIS}", headers=AUTH).json()["pessoa_id"], 2)

    def test_codigo_novo_invalida_o_anterior(self):
        velho = self.codigo_pela_tela(1)
        novo = self.codigo_pela_tela(1)
        r = self.api.post("/interno/mensageiro/pareamentos", headers=ESCRITA, json={"codigo": velho, "chat_id": CHAT_UM})
        self.assertEqual(r.status_code, 404)
        r = self.api.post("/interno/mensageiro/pareamentos", headers=ESCRITA, json={"codigo": novo, "chat_id": CHAT_UM})
        self.assertEqual(r.status_code, 200)

    def test_codigo_vencido_nao_pareia(self):
        codigo = self.codigo_pela_tela(1)
        depois = datetime.now(timezone.utc) + VALIDADE_CODIGO + timedelta(seconds=1)
        with mock.patch.object(self.servico, "_relogio", lambda: depois):
            r = self.api.post("/interno/mensageiro/pareamentos", headers=ESCRITA, json={"codigo": codigo, "chat_id": CHAT_UM})
        self.assertEqual(r.status_code, 404)

    def test_codigo_torto_e_404_sem_tocar_no_repositorio(self):
        with mock.patch.object(self.servico.repositorio, "parear") as parear:
            for codigo in ("curto", "ABCDEFG0", "ABCDEFGH1"):
                r = self.api.post("/interno/mensageiro/pareamentos", headers=ESCRITA, json={"codigo": codigo, "chat_id": 1})
                self.assertEqual(r.status_code, 404, codigo)
        parear.assert_not_called()

    def test_chat_id_que_nao_e_inteiro_e_422(self):
        for chat_id in ("123", 1.5, True):
            r = self.api.post("/interno/mensageiro/pareamentos", headers=ESCRITA, json={"codigo": "ABCDEFGH", "chat_id": chat_id})
            self.assertEqual(r.status_code, 422, chat_id)

    def test_chat_passa_para_a_pessoa_do_novo_codigo(self):
        self.parear(1, CHAT_UM)
        self.parear(2, CHAT_UM)
        self.assertIsNone(self.servico.da_pessoa(1))
        self.assertEqual(self.servico.do_chat(CHAT_UM).pessoa_id, 2)

    def test_tela_mostra_o_estado_e_desliga_so_a_propria_pessoa(self):
        self.parear(1, CHAT_UM)
        self.parear(2, CHAT_DOIS)
        r = self.api.get("/tela/telegram", headers={**HX, "X-Person-Id": "2"})
        self.assertIn("Telegram ligado", r.text)
        self.assertNotIn(str(CHAT_DOIS), r.text)  # o chat_id não vai para a tela

        r = self.api.delete("/tela/telegram", headers={**HX, "X-Person-Id": "2"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("Gerar código", r.text)
        self.assertIsNone(self.servico.da_pessoa(2))
        self.assertEqual(self.servico.da_pessoa(1).chat_id, CHAT_UM)

    def test_get_da_tela_sem_htmx_volta_para_o_perfil(self):
        r = self.api.get("/tela/telegram", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/tela/perfil")

    def test_pagina_do_perfil_carrega_o_bloco(self):
        r = self.api.get("/tela/perfil")
        self.assertIn('hx-get="/tela/telegram"', r.text)

    def test_parar_e_voltar_pelo_chat(self):
        self.parear(2, CHAT_DOIS)
        r = self.api.put(f"/interno/mensageiro/chats/{CHAT_DOIS}/aviso", headers=ESCRITA, json={"ativo": False})
        self.assertFalse(r.json()["aviso_ativo"])
        r = self.api.put(f"/interno/mensageiro/chats/{CHAT_UM}/aviso", headers=ESCRITA, json={"ativo": False})
        self.assertEqual(r.status_code, 404)

    def test_desparear_pelo_chat(self):
        self.parear(2, CHAT_DOIS)
        r = self.api.delete(f"/interno/mensageiro/chats/{CHAT_DOIS}", headers=ESCRITA)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(self.api.delete(f"/interno/mensageiro/chats/{CHAT_DOIS}", headers=ESCRITA).status_code, 404)


class AvisosTest(Base):
    def setUp(self):
        super().setUp()
        self.parear(1, CHAT_UM)
        self.parear(2, CHAT_DOIS)
        # A mesma URL nas duas pessoas, com nota alta só na 2.
        self.m.vagas[1].registrar([vaga(URL_X, "Analista Um")], "termo")
        self.m.vagas[2].registrar(
            [vaga(URL_X, "Analista Dois"), vaga(URL_Y, "Engenheira Dois"), vaga(URL_Z, "Estagio Dois")], "termo"
        )
        self.dar_notas(1, {URL_X: 40})
        self.dar_notas(2, {URL_X: 75, URL_Y: 92, URL_Z: 69})

    def test_so_vagas_com_nota_no_corte_da_pessoa_certa_da_maior_para_a_menor(self):
        avisos = self.avisos()
        self.assertNotIn(1, avisos)
        self.assertEqual(avisos[2]["chat_id"], CHAT_DOIS)
        self.assertEqual([(v["url"], v["nota"]) for v in avisos[2]["vagas"]], [(URL_Y, 92), (URL_X, 75)])
        self.assertEqual(avisos[2]["vagas"][1]["titulo"], "Analista Dois")

    def test_registrar_tira_da_lista_e_vale_para_silenciado(self):
        r = self.api.post(
            "/interno/mensageiro/avisos", headers=ESCRITA, json={"pessoa_id": 2, "vaga_urls": [URL_Y], "estado": "enviado"}
        )
        self.assertEqual(r.status_code, 204, r.text)
        self.api.post(
            "/interno/mensageiro/avisos", headers=ESCRITA, json={"pessoa_id": 2, "vaga_urls": [URL_X], "estado": "silenciado"}
        )
        self.assertNotIn(2, self.avisos())

    def test_registrar_vaga_de_outra_pessoa_e_422(self):
        r = self.api.post(
            "/interno/mensageiro/avisos", headers=ESCRITA, json={"pessoa_id": 1, "vaga_urls": [URL_Y], "estado": "enviado"}
        )
        self.assertEqual(r.status_code, 422)

    def test_registrar_para_pessoa_sem_pareamento_e_404(self):
        self.servico.desparear_pessoa(1)
        r = self.api.post(
            "/interno/mensageiro/avisos", headers=ESCRITA, json={"pessoa_id": 1, "vaga_urls": [URL_X], "estado": "enviado"}
        )
        self.assertEqual(r.status_code, 404)

    def test_vista_na_tela_expirada_ou_aviso_desligado_nao_avisa(self):
        self.m.vagas[2].marcar_vistas([URL_Y])
        self.m.vagas[2].marcar_expirada(URL_X)
        self.assertNotIn(2, self.avisos())

        self.m.vagas[2].registrar([vaga("https://exemplo.test/vaga/nova", "Nova Dois")], "termo")
        self.dar_notas(2, {"https://exemplo.test/vaga/nova": 80})
        self.assertIn(2, self.avisos())
        self.servico.definir_aviso(CHAT_DOIS, False)
        self.assertNotIn(2, self.avisos())

    def test_vaga_achada_antes_do_pareamento_nao_e_avisada(self):
        depois = datetime.now(timezone.utc) + timedelta(hours=1)
        with mock.patch.object(self.servico, "_relogio", lambda: depois):
            self.parear(2, CHAT_DOIS)
        self.assertNotIn(2, self.avisos())

    def test_resumo_traz_contagens_e_as_melhores_sem_olhar_os_avisos(self):
        self.servico.registrar_avisos(2, [URL_Y], "enviado")
        r = self.api.get("/interno/mensageiro/pessoas/2/resumo", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        corpo = r.json()
        self.assertEqual((corpo["nao_vistas"], corpo["avaliadas"], corpo["acima_do_corte"]), (3, 3, 2))
        self.assertEqual([v["url"] for v in corpo["vagas"]], [URL_Y, URL_X])

    def test_resumo_de_pessoa_sem_pareamento_e_404(self):
        self.servico.desparear_pessoa(2)
        self.assertEqual(self.api.get("/interno/mensageiro/pessoas/2/resumo", headers=AUTH).status_code, 404)
        self.assertEqual(self.api.get("/interno/mensageiro/pessoas/99/resumo", headers=AUTH).status_code, 404)


class ConversaTest(Base):
    def test_grava_e_le_a_conversa_so_da_pessoa(self):
        self.parear(1, CHAT_UM)
        self.parear(2, CHAT_DOIS)
        for direcao, texto in (("entrada", "resumo"), ("saida", "Duas vagas novas.")):
            r = self.api.post("/interno/mensageiro/pessoas/2/mensagens", headers=ESCRITA, json={"direcao": direcao, "texto": texto})
            self.assertEqual(r.status_code, 201, r.text)
        self.api.post("/interno/mensageiro/pessoas/1/mensagens", headers=ESCRITA, json={"direcao": "entrada", "texto": "oi"})

        r = self.api.get("/interno/mensageiro/pessoas/2/mensagens?limite=10", headers=AUTH)
        self.assertEqual([(m["direcao"], m["texto"]) for m in r.json()["mensagens"]], [("entrada", "resumo"), ("saida", "Duas vagas novas.")])

    def test_texto_vazio_com_nul_ou_direcao_estranha_e_422(self):
        self.parear(2, CHAT_DOIS)
        for corpo in ({"direcao": "entrada", "texto": "   "}, {"direcao": "entrada", "texto": "a\x00b"}, {"direcao": "lado", "texto": "x"}):
            r = self.api.post("/interno/mensageiro/pessoas/2/mensagens", headers=ESCRITA, json=corpo)
            self.assertEqual(r.status_code, 422, corpo)

    def test_guarda_so_as_ultimas(self):
        repo = MensageiroRepositoryMemoria()
        agora = datetime.now(timezone.utc)
        for i in range(MAX_MENSAGENS_POR_PESSOA + 5):
            repo.gravar_mensagem(1, "entrada", f"m{i}", agora)
        repo.gravar_mensagem(2, "entrada", "outra", agora)
        guardadas = repo.mensagens(1, 1000)
        self.assertEqual(len(guardadas), MAX_MENSAGENS_POR_PESSOA)
        self.assertEqual(guardadas[0].texto, "m5")
        self.assertEqual(len({m.id for m in repo._mensagens}), len(repo._mensagens))


class CodigoTest(unittest.TestCase):
    def test_normaliza_e_recusa(self):
        self.assertEqual(normalizar_codigo(" abcdefgh "), "ABCDEFGH")
        for torto in ("ABCDEFG", "ABCDEFGHJ", "ABCDEF0H", None, 12345678):
            self.assertIsNone(normalizar_codigo(torto), torto)

    def test_so_o_hash_vai_para_o_repositorio(self):
        repo = MensageiroRepositoryMemoria()
        with mock.patch.object(repo, "gravar_codigo") as gravar:
            from src.service.mensageiro_service import MensageiroService

            codigo, _ = MensageiroService(repo, mock.Mock(), mock.Mock()).novo_codigo(1)
        self.assertEqual(gravar.call_args.args[1], hash_do_codigo(codigo))
        self.assertNotIn(codigo, repr(gravar.call_args))


if __name__ == "__main__":
    unittest.main()
