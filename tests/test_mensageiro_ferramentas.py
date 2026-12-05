"""Ferramentas do bot do Telegram (`/interno/mensageiro/pessoas/{pessoa_id}/*`): o que a tela faz, pelo chat.

Tudo escrito à mão: pessoas, vagas, termos, chats e currículos inventados (nada aqui é resposta gravada nem dado real).
Duas pessoas pareadas têm a MESMA URL (`URL_X`) com títulos diferentes; `URL_Y` é só da pessoa 2. Cada rota confere
que uma pessoa não enxerga nem altera a vaga, o pedido ou a candidatura da outra.
"""

import json
import threading
import time
import unittest

from src.model.curriculo import Curriculo
from src.model.detalhe_vaga import DetalheVaga, Requisito
from src.model.perfil import Perfil
from src.model.vaga import Modalidade
from src.repository.base import PerfilBuscaRepositoryMemoria
from src.service.mensageiro_service import MAX_ESTADO_BYTES
from src.service.mensageiro_ferramentas import aplicar_mudancas
from tests.test_busca_service import ClientFixo
from tests.test_mensageiro import AUTH, CHAT_DOIS, CHAT_UM, ESCRITA, URL_X, URL_Y, Base
from tests.test_seletor_pessoa import Mundo, _base, vaga

P = "/interno/mensageiro/pessoas"

# Uma chamada válida de cada rota nova (método, caminho depois de /pessoas/{id}, corpo JSON ou None).
ROTAS = [
    ("GET", "/vagas", None),
    ("GET", f"/vagas/detalhe?url={URL_X}", None),
    ("GET", f"/vagas/ia?url={URL_X}", None),
    ("POST", "/vagas/salva", {"url": URL_X, "salvar": True}),
    ("POST", "/vagas/vistas", {"urls": [URL_X]}),
    ("POST", "/vagas/encerrada", {"url": URL_X}),
    ("PUT", "/vagas/rotulo", {"url": URL_X, "faixa": "alta"}),
    ("POST", "/vagas/ia", {"url": URL_X, "tipo": "compatibilidade"}),
    ("GET", "/pedidos-ia/1", None),
    ("GET", "/pedidos-ia/1/curriculo.pdf", None),
    ("GET", "/ia/lote", None),
    ("POST", "/ia/lote/pausar", {}),
    ("POST", "/ia/lote/retomar", {}),
    ("POST", "/coletas", {}),
    ("GET", "/coletas/estado", None),
    ("GET", "/candidaturas", None),
    ("POST", "/candidaturas", {"url": URL_X}),
    ("PATCH", "/candidaturas/1", {"status": "entrevista"}),
    ("DELETE", "/candidaturas/1", {}),
    ("GET", "/perfil", None),
    ("PATCH", "/perfil", {"adicionar": {"termos": ["dados"]}}),
    ("GET", "/curriculos", None),
    ("PUT", "/aviso/nota-minima", {"nota_minima": 80}),
    ("GET", "/estado", None),
    ("PUT", "/estado", {"estado": {"lista": [1]}}),
]


class FerramentasBase(Base):
    """As duas pessoas pareadas, com currículo base; `URL_X` nas duas e `URL_Y` só na 2."""

    def setUp(self):
        super().setUp()
        self.preparar()

    def preparar(self):
        self.parear(1, CHAT_UM)
        self.parear(2, CHAT_DOIS)
        self.m.vagas[1].registrar([vaga(URL_X, "Analista Um")], "termo")
        self.m.vagas[2].registrar([vaga(URL_X, "Analista Dois"), vaga(URL_Y, "Engenheira Dois")], "termo")

    def chamar(self, pessoa_id, metodo, caminho, corpo=None, headers=None):
        cabecalhos = headers if headers is not None else (ESCRITA if metodo != "GET" else AUTH)
        if corpo is None:
            return self.api.request(metodo, f"{P}/{pessoa_id}{caminho}", headers=cabecalhos)
        return self.api.request(metodo, f"{P}/{pessoa_id}{caminho}", headers=cabecalhos, json=corpo)

    def ok(self, resposta, status=200):
        self.assertEqual(resposta.status_code, status, resposta.text)
        return resposta.json() if resposta.content else None

    def vagas(self, pessoa_id, query=""):
        return self.ok(self.chamar(pessoa_id, "GET", f"/vagas{query}"))


class RegrasComunsTest(FerramentasBase):
    def test_toda_rota_sem_token_e_401(self):
        for metodo, caminho, corpo in ROTAS:
            with self.subTest(rota=(metodo, caminho)):
                r = self.chamar(2, metodo, caminho, corpo, headers={"Content-Type": "application/json"})
                self.assertEqual(r.status_code, 401)

    def test_toda_rota_de_pessoa_sem_pareamento_e_404_sem_mexer_em_nada(self):
        self.servico.desparear_pessoa(1)
        for metodo, caminho, corpo in ROTAS:
            with self.subTest(rota=(metodo, caminho)):
                r = self.chamar(1, metodo, caminho, corpo)
                self.assertEqual(r.status_code, 404, r.text)
                self.assertEqual(r.json(), {"detail": "Pessoa sem chat pareado"})
        self.assertEqual(self.chamar(99, "GET", "/vagas").status_code, 404)  # pessoa que não existe
        vaga_um = self.m.vagas[1].obter(URL_X)
        self.assertIsNone(vaga_um.salva_em)
        self.assertIsNone(vaga_um.vista_em)
        self.assertIsNone(vaga_um.expirada_em)
        self.assertIsNone(self.m.perfis[1].obter())
        self.assertEqual(self.m.candidaturas[1].listar(), [])

    def test_toda_escrita_sem_content_type_json_e_415(self):
        for metodo, caminho, corpo in ROTAS:
            if metodo == "GET":
                continue
            with self.subTest(rota=(metodo, caminho)):
                r = self.api.request(metodo, f"{P}/2{caminho}", headers=AUTH, content=json.dumps(corpo))
                self.assertEqual(r.status_code, 415)

    def test_respostas_nao_vao_para_cache(self):
        for caminho in ("/vagas", "/estado"):
            self.assertEqual(self.chamar(2, "GET", caminho).headers["cache-control"], "no-store")


class ListaDeVagasTest(FerramentasBase):
    def test_lista_da_pessoa_com_nota_faixa_e_candidatura_dela(self):
        self.dar_notas(2, {URL_X: 75, URL_Y: 45})
        self.dar_notas(1, {URL_X: 20})
        self.m.candidaturas[2].criar(URL_Y)

        dois = self.vagas(2)
        um = self.vagas(1)

        self.assertEqual(dois["total"], 2)
        por_url = {v["url"]: v for v in dois["vagas"]}
        self.assertEqual(por_url[URL_X]["titulo"], "Analista Dois")
        self.assertEqual((por_url[URL_X]["nota"], por_url[URL_X]["faixa"]), (75, "alta"))
        self.assertEqual(por_url[URL_Y]["candidatura"]["status"], "enviada")
        self.assertEqual(
            set(por_url[URL_X]),
            {"url", "titulo", "empresa", "plataforma", "local", "remoto", "publicada_em", "primeira_vez_em", "vista",
             "salva", "expirada", "nota", "faixa", "candidatura", "salario", "motivo"},
        )
        self.assertEqual([(v["titulo"], v["nota"], v["candidatura"]) for v in um["vagas"]], [("Analista Um", 20, None)])

    def test_filtros_da_tela_faixa_novas_salvas_busca_e_paginacao(self):
        self.dar_notas(2, {URL_X: 75, URL_Y: 45})
        self.assertEqual([v["url"] for v in self.vagas(2, "?faixa=média")["vagas"]], [URL_Y])
        self.assertEqual([v["url"] for v in self.vagas(2, "?faixa=alta")["vagas"]], [URL_X])
        self.m.vagas[2].marcar_vistas([URL_X])
        self.assertEqual([v["url"] for v in self.vagas(2, "?so_novas=true")["vagas"]], [URL_Y])
        self.m.vagas[2].marcar_salva(URL_X, True)
        salvas = self.vagas(2, "?salvas=true")
        self.assertEqual((salvas["total"], [v["url"] for v in salvas["vagas"]]), (1, [URL_X]))
        self.assertTrue(salvas["vagas"][0]["salva"])
        self.assertEqual(self.vagas(1, "?salvas=true")["total"], 0)  # a salva é da pessoa 2
        self.assertEqual([v["url"] for v in self.vagas(2, "?busca=engenheira")["vagas"]], [URL_Y])
        pagina = self.vagas(2, "?limite=1&deslocamento=1")
        self.assertEqual((pagina["total"], len(pagina["vagas"])), (2, 1))

    def test_parametros_invalidos_sao_422(self):
        for query in ("?limite=21", "?limite=0", "?deslocamento=-1", "?faixa=altissima", "?busca=" + "x" * 201):
            with self.subTest(query=query):
                self.assertEqual(self.chamar(2, "GET", f"/vagas{query}").status_code, 422)


class DetalheEIaDaVagaTest(FerramentasBase):
    def test_detalhe_corta_a_descricao_e_e_da_pessoa(self):
        self.m.vagas[2].gravar_detalhe(
            URL_X, DetalheVaga(descricao="a" * 7000, requisitos=[Requisito("SQL", True)], beneficios=["Plano"])
        )
        corpo = self.ok(self.chamar(2, "GET", f"/vagas/detalhe?url={URL_X}"))
        self.assertEqual(len(corpo["descricao"]), 6000)
        self.assertEqual(corpo["requisitos"], [{"texto": "SQL", "obrigatorio": True}])
        self.assertEqual((corpo["beneficios"], corpo["salario"], corpo["titulo"]), (["Plano"], None, "Analista Dois"))

        um = self.ok(self.chamar(1, "GET", f"/vagas/detalhe?url={URL_X}"))
        self.assertEqual((um["descricao"], um["titulo"]), (None, "Analista Um"))

    def test_vaga_de_outra_pessoa_ou_sem_url_e_404(self):
        for caminho in (f"/vagas/detalhe?url={URL_Y}", "/vagas/detalhe", f"/vagas/ia?url={URL_Y}", "/vagas/ia"):
            with self.subTest(caminho=caminho):
                r = self.chamar(1, "GET", caminho)
                self.assertEqual((r.status_code, r.json()), (404, {"detail": "Vaga não encontrada"}))

    def test_ia_da_vaga_mostra_o_ultimo_pedido_e_o_rotulo_so_da_pessoa(self):
        self.ok(self.chamar(2, "POST", "/vagas/ia", {"url": URL_X, "tipo": "compatibilidade"}), 202)
        self.ok(self.chamar(2, "PUT", "/vagas/rotulo", {"url": URL_X, "faixa": "média"}))

        dois = self.ok(self.chamar(2, "GET", f"/vagas/ia?url={URL_X}"))
        self.assertEqual((dois["compatibilidade"]["estado"], dois["compatibilidade"]["resultado"]), ("pendente", None))
        self.assertIsNone(dois["curriculo"])
        self.assertEqual(dois["rotulo"], "média")

        um = self.ok(self.chamar(1, "GET", f"/vagas/ia?url={URL_X}"))
        self.assertEqual(um, {"compatibilidade": None, "curriculo": None, "rotulo": None})

    def test_ia_da_vaga_com_resultado_pronto(self):
        pedido, _ = self.m.pedidos[2].criar(URL_X, "compatibilidade")
        self.m.pedidos[2].proximo()
        resultado = {"nota": 80, "faixa": "alta", "atende": ["SQL"], "falta": [], "eliminatorios": [], "resumo": "Boa."}
        self.m.pedidos[2].concluir(pedido.id, 1, resultado, "compatibilidade-v1", "m", 80, "alta", None)
        corpo = self.ok(self.chamar(2, "GET", f"/vagas/ia?url={URL_X}"))["compatibilidade"]
        self.assertEqual((corpo["nota"], corpo["faixa"], corpo["estado"]), (80, "alta", "pronto"))
        self.assertEqual(corpo["resultado"], {"atende": ["SQL"], "falta": [], "eliminatorios": [], "resumo": "Boa."})


class AcoesNaVagaTest(FerramentasBase):
    def test_salvar_e_tirar_so_na_pessoa(self):
        self.assertEqual(self.chamar(2, "POST", "/vagas/salva", {"url": URL_X, "salvar": True}).status_code, 204)
        self.assertIsNotNone(self.m.vagas[2].obter(URL_X).salva_em)
        self.assertIsNone(self.m.vagas[1].obter(URL_X).salva_em)
        self.assertEqual(self.chamar(2, "POST", "/vagas/salva", {"url": URL_X, "salvar": False}).status_code, 204)
        self.assertIsNone(self.m.vagas[2].obter(URL_X).salva_em)

        r = self.chamar(1, "POST", "/vagas/salva", {"url": URL_Y, "salvar": True})
        self.assertEqual((r.status_code, r.json()), (404, {"detail": "Vaga não encontrada"}))
        self.assertIsNone(self.m.vagas[2].obter(URL_Y).salva_em)
        self.assertEqual(self.chamar(2, "POST", "/vagas/salva", {"url": URL_X, "salvar": "sim"}).status_code, 422)

    def test_marcar_vistas_conta_so_as_da_pessoa(self):
        r = self.ok(self.chamar(1, "POST", "/vagas/vistas", {"urls": [URL_X, URL_Y]}))
        self.assertEqual(r, {"marcadas": 1})
        self.assertIsNotNone(self.m.vagas[1].obter(URL_X).vista_em)
        self.assertIsNone(self.m.vagas[2].obter(URL_X).vista_em)
        self.assertIsNone(self.m.vagas[2].obter(URL_Y).vista_em)
        for urls in ([], [f"https://exemplo.test/{i}" for i in range(51)]):
            self.assertEqual(self.chamar(1, "POST", "/vagas/vistas", {"urls": urls}).status_code, 422)

    def test_encerrar_so_a_da_pessoa(self):
        self.assertEqual(self.chamar(2, "POST", "/vagas/encerrada", {"url": URL_X}).status_code, 204)
        self.assertIsNotNone(self.m.vagas[2].obter(URL_X).expirada_em)
        self.assertIsNone(self.m.vagas[1].obter(URL_X).expirada_em)
        self.assertEqual([v["url"] for v in self.vagas(2)["vagas"]], [URL_Y])  # sai da lista, como na tela
        self.assertEqual(self.chamar(1, "POST", "/vagas/encerrada", {"url": URL_Y}).status_code, 404)
        self.assertIsNone(self.m.vagas[2].obter(URL_Y).expirada_em)

    def test_rotular_grava_apaga_e_valida(self):
        self.assertEqual(self.ok(self.chamar(2, "PUT", "/vagas/rotulo", {"url": URL_X, "faixa": "alta"})), {"faixa": "alta"})
        self.assertIsNone(self.m.pedidos[1].obter_rotulo(URL_X))
        self.assertEqual(self.ok(self.chamar(2, "PUT", "/vagas/rotulo", {"url": URL_X, "faixa": None})), {"faixa": None})
        self.assertIsNone(self.m.pedidos[2].obter_rotulo(URL_X))
        self.assertEqual(self.chamar(2, "PUT", "/vagas/rotulo", {"url": URL_X, "faixa": "ótima"}).status_code, 422)
        self.assertEqual(self.chamar(2, "PUT", "/vagas/rotulo", {"url": URL_X}).status_code, 422)  # faixa obrigatória
        self.assertEqual(self.chamar(1, "PUT", "/vagas/rotulo", {"url": URL_Y, "faixa": "alta"}).status_code, 404)


class PedidosIATest(FerramentasBase):
    def test_pedir_cria_uma_vez_e_so_para_a_pessoa(self):
        primeiro = self.ok(self.chamar(2, "POST", "/vagas/ia", {"url": URL_X, "tipo": "compatibilidade"}), 202)
        self.assertEqual((primeiro["estado"], primeiro["criado"]), ("pendente", True))
        de_novo = self.ok(self.chamar(2, "POST", "/vagas/ia", {"url": URL_X, "tipo": "compatibilidade"}), 202)
        self.assertEqual((de_novo["pedido_id"], de_novo["criado"]), (primeiro["pedido_id"], False))
        self.assertIsNone(self.m.pedidos[1].ultimo(URL_X, "compatibilidade"))

        pedido = self.ok(self.chamar(2, "GET", f"/pedidos-ia/{primeiro['pedido_id']}"))
        self.assertEqual(
            pedido,
            {"id": primeiro["pedido_id"], "tipo": "compatibilidade", "estado": "pendente", "vaga_url": URL_X, "nota": None,
             "faixa": None, "curriculo_id": None, "erro": None},
        )
        r = self.chamar(1, "GET", f"/pedidos-ia/{primeiro['pedido_id']}")
        self.assertEqual((r.status_code, r.json()), (404, {"detail": "Pedido não encontrado"}))
        self.assertEqual(self.chamar(2, "GET", f"/pedidos-ia/{2**63}").status_code, 404)

    def test_pedir_invalido(self):
        self.assertEqual(self.chamar(1, "POST", "/vagas/ia", {"url": URL_Y, "tipo": "compatibilidade"}).status_code, 404)
        self.assertEqual(self.chamar(2, "POST", "/vagas/ia", {"url": URL_X, "tipo": "outro"}).status_code, 422)
        sem_base = Mundo()
        self.m.curriculos = sem_base.curriculos  # ninguém aqui tem base: a pessoa 2 sem base
        self.m.app = self.m.criar_app()
        self.api = self.m.cliente()
        self.servico = self.m.app.state.mensageiro
        self.preparar()
        r = self.chamar(2, "POST", "/vagas/ia", {"url": URL_X, "tipo": "compatibilidade"})
        self.assertEqual(r.status_code, 422)
        self.assertIn("currículo base", r.json()["detail"])

    def pronto(self, pessoa_id, titulo="Adaptado de teste"):
        """Um pedido de currículo pronto da pessoa, como o worker deixaria."""
        repo = self.m.pedidos[pessoa_id]
        pedido, _ = repo.criar(URL_X, "curriculo")
        repo.proximo()
        base = self.m.curriculos[pessoa_id].obter_base()
        adaptado = self.m.curriculos[pessoa_id].salvar(
            Curriculo(tipo="adaptado", titulo=titulo, conteudo_md="# Adaptado\nTexto", base_id=base.id, vaga_url=URL_X)
        )
        repo.concluir(pedido.id, 1, {"curriculo_id": adaptado.id}, "curriculo-v1", "m", None, None, adaptado.id)
        return pedido.id, adaptado.id

    def test_pdf_do_curriculo_pronto_so_da_pessoa_e_sem_titulo_no_nome(self):
        id, _ = self.pronto(2, titulo="Nome Inventado - Empresa")
        r = self.chamar(2, "GET", f"/pedidos-ia/{id}/curriculo.pdf")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "application/pdf")
        self.assertTrue(r.content.startswith(b"%PDF"))
        self.assertEqual(r.headers["content-disposition"], f'attachment; filename="curriculo-{id}.pdf"')
        self.assertEqual(r.headers["cache-control"], "no-store")

        r = self.chamar(1, "GET", f"/pedidos-ia/{id}/curriculo.pdf")
        self.assertEqual((r.status_code, r.json()), (404, {"detail": "Currículo não encontrado"}))
        pendente = self.ok(self.chamar(2, "POST", "/vagas/ia", {"url": URL_Y, "tipo": "curriculo"}), 202)
        self.assertEqual(self.chamar(2, "GET", f"/pedidos-ia/{pendente['pedido_id']}/curriculo.pdf").status_code, 404)

    def test_curriculos_sem_conteudo_com_pedido_e_so_da_pessoa(self):
        id_pedido, id_adaptado = self.pronto(2)
        corpo = self.ok(self.chamar(2, "GET", "/curriculos"))
        base = self.m.curriculos[2].obter_base()
        self.assertEqual((corpo["base"]["id"], corpo["base"]["titulo"]), (base.id, "Base de teste 2"))
        self.assertEqual(
            [(a["id"], a["vaga_url"], a["pedido_id"]) for a in corpo["adaptados"]], [(id_adaptado, URL_X, id_pedido)]
        )
        self.assertNotIn("conteudo_md", json.dumps(corpo))
        self.assertEqual(self.ok(self.chamar(1, "GET", "/curriculos"))["adaptados"], [])


class LoteTest(FerramentasBase):
    def test_estado_pausar_e_retomar_so_da_pessoa(self):
        self.dar_notas(2, {URL_X: 75})
        estado = self.ok(self.chamar(2, "GET", "/ia/lote"))
        self.assertEqual(estado, {"pausado": False, "restante_hoje": None, "avaliadas": 1, "na_fila": 0, "sem_nota": 1})

        pausado = self.ok(self.chamar(2, "POST", "/ia/lote/pausar", {}))
        self.assertTrue(pausado["pausado"])
        self.assertFalse(self.ok(self.chamar(1, "GET", "/ia/lote"))["pausado"])

        retomado = self.ok(self.chamar(2, "POST", "/ia/lote/retomar", {}))
        self.assertEqual((retomado["pausado"], retomado["na_fila"], retomado["sem_nota"]), (False, 1, 0))
        self.assertEqual(self.m.pedidos[1].urls_ativas("compatibilidade"), set())


class ClienteLento(ClientFixo):
    """Segura a busca até o teste soltar: a coleta fica "rodando" o tempo que o teste quiser."""

    def __init__(self, por_termo):
        super().__init__("Lento", [])
        self.por_termo = por_termo
        self.entrou = threading.Event()
        self.soltar = threading.Event()

    def buscar(self, termo):
        self.entrou.set()
        self.soltar.wait(10)
        return self.por_termo.get(termo, [])


class ColetaTest(FerramentasBase):
    def preparar(self):
        self.cliente = ClienteLento(
            {
                "termo um": [vaga("https://exemplo.test/c1", "Coletada Um")],
                "termo dois": [vaga("https://exemplo.test/c2", "Coletada Dois"), vaga(URL_X, "Coletada X")],
            }
        )
        self.m = Mundo(providers=(self.cliente,))
        for i in self.m.ids:
            self.m.curriculos[i].salvar(_base(f"Base de teste {i}"))
        self.m.perfis[1].salvar(Perfil(termos=["termo um"]))
        self.m.perfis[2].salvar(Perfil(termos=["termo dois"]))
        self.api = self.m.cliente()
        self.servico = self.m.app.state.mensageiro
        self.addCleanup(self.cliente.soltar.set)
        super().preparar()

    def esperar_fim(self):
        coleta = self.m.app.state.ferramentas_mensageiro.coleta.coleta
        limite = time.monotonic() + 10
        while coleta.rodando or coleta.ultima is None:
            self.assertLess(time.monotonic(), limite, "a coleta não terminou")
            time.sleep(0.01)

    def test_coleta_em_segundo_plano_responde_na_hora_e_o_estado_e_da_pessoa(self):
        self.assertEqual(self.ok(self.chamar(2, "GET", "/coletas/estado")), {"rodando": False, "ultima": None})
        self.assertEqual(self.ok(self.chamar(2, "POST", "/coletas", {}), 202), {"iniciada": True})
        self.assertTrue(self.cliente.entrou.wait(5))
        self.assertTrue(self.ok(self.chamar(2, "GET", "/coletas/estado"))["rodando"])

        segunda = self.chamar(1, "POST", "/coletas", {})
        self.assertEqual(segunda.status_code, 409)
        self.assertEqual(self.api.post("/coletas", headers={"Content-Type": "application/json"}).status_code, 409)

        self.cliente.soltar.set()
        self.esperar_fim()
        dois = self.ok(self.chamar(2, "GET", "/coletas/estado"))
        um = self.ok(self.chamar(1, "GET", "/coletas/estado"))
        self.assertFalse(dois["rodando"])
        self.assertEqual((dois["ultima"]["novas"], dois["ultima"]["termos_com_erro"]), (1, 0))  # a X já era dela
        self.assertEqual(um["ultima"]["novas"], 1)
        self.assertIsNotNone(dois["ultima"]["terminada_em"])
        self.assertIsNotNone(self.m.vagas[2].obter("https://exemplo.test/c2"))
        self.assertIsNone(self.m.vagas[1].obter("https://exemplo.test/c2"))

    def test_segue_rodando_ate_gravar_a_ultima_depois_do_lote_da_ia(self):
        """O pós-coleta (lote da IA de cada pessoa) faz parte da coleta: quem pergunta no meio dele vê `rodando`,
        nunca "parou" com a `ultima` velha."""
        coleta = self.m.app.state.ferramentas_mensageiro.coleta.coleta
        vistos = []
        original = coleta.ao_terminar

        def ao_terminar(da_pessoa):
            vistos.append((coleta.rodando, coleta.ultima))
            return original(da_pessoa)

        coleta.ao_terminar = ao_terminar
        self.cliente.soltar.set()
        coleta.coletar()
        self.assertEqual(vistos, [(True, None), (True, None)])
        self.assertFalse(coleta.rodando)
        self.assertIsNotNone(coleta.ultima)

    def test_estado_ve_a_coleta_da_tela(self):
        self.cliente.soltar.set()
        self.assertEqual(self.api.post("/coletas", headers={"Content-Type": "application/json", "X-Person-Id": "2"}).status_code, 200)
        self.assertEqual(self.ok(self.chamar(2, "GET", "/coletas/estado"))["ultima"]["novas"], 1)


class CandidaturasTest(FerramentasBase):
    def test_marcar_listar_mudar_e_desfazer_so_na_pessoa(self):
        criada = self.ok(self.chamar(2, "POST", "/candidaturas", {"url": URL_X}), 201)
        self.assertEqual(
            set(criada), {"id", "vaga_url", "titulo", "empresa", "status", "status_rotulo", "aplicada_em", "atualizada_em"}
        )
        self.assertEqual((criada["titulo"], criada["status"], criada["status_rotulo"]), ("Analista Dois", "enviada", "Enviada"))
        r = self.chamar(2, "POST", "/candidaturas", {"url": URL_X})
        self.assertEqual((r.status_code, r.json()), (409, {"detail": "Candidatura já existe"}))
        self.assertEqual(self.m.candidaturas[1].listar(), [])

        mudada = self.ok(self.chamar(2, "PATCH", f"/candidaturas/{criada['id']}", {"status": "entrevista"}))
        self.assertEqual(mudada["status"], "entrevista")
        self.assertEqual([c["id"] for c in self.ok(self.chamar(2, "GET", "/candidaturas?status=entrevista"))["candidaturas"]], [criada["id"]])
        self.assertEqual(self.ok(self.chamar(2, "GET", "/candidaturas?status=enviada"))["candidaturas"], [])
        self.assertEqual(self.ok(self.chamar(1, "GET", "/candidaturas"))["candidaturas"], [])

        # A pessoa 1 não muda nem apaga a candidatura da 2, mesmo sabendo o id.
        r = self.chamar(1, "PATCH", f"/candidaturas/{criada['id']}", {"status": "recusada"})
        self.assertEqual((r.status_code, r.json()), (404, {"detail": "Candidatura não encontrada"}))
        self.assertEqual(self.chamar(1, "DELETE", f"/candidaturas/{criada['id']}", {}).status_code, 404)
        self.assertEqual(self.m.candidaturas[2].obter(criada["id"]).status.value, "entrevista")

        self.assertEqual(self.chamar(2, "DELETE", f"/candidaturas/{criada['id']}", {}).status_code, 204)
        self.assertEqual(self.m.candidaturas[2].listar(), [])
        self.assertEqual(self.chamar(2, "DELETE", f"/candidaturas/{criada['id']}", {}).status_code, 404)

    def test_invalidos(self):
        self.assertEqual(self.chamar(1, "POST", "/candidaturas", {"url": URL_Y}).status_code, 404)
        self.assertEqual(self.chamar(2, "GET", "/candidaturas?status=talvez").status_code, 422)
        criada = self.ok(self.chamar(2, "POST", "/candidaturas", {"url": URL_X}), 201)
        self.assertEqual(self.chamar(2, "PATCH", f"/candidaturas/{criada['id']}", {"status": "talvez"}).status_code, 422)
        self.assertEqual(self.chamar(2, "PATCH", f"/candidaturas/{2**63}", {"status": "teste"}).status_code, 404)


class PerfilTest(FerramentasBase):
    def patch(self, pessoa_id, corpo):
        return self.chamar(pessoa_id, "PATCH", "/perfil", corpo)

    def test_get_do_perfil_no_formato_da_api(self):
        self.assertEqual(self.ok(self.chamar(2, "GET", "/perfil")), {"perfil": None})
        self.m.perfis[2].salvar(Perfil(termos=["dados"], modalidades=[Modalidade.REMOTO]))
        perfil = self.ok(self.chamar(2, "GET", "/perfil"))["perfil"]
        self.assertEqual(perfil, self.api.get("/perfil", headers={"X-Person-Id": "2"}).json())
        self.assertEqual(self.ok(self.chamar(1, "GET", "/perfil")), {"perfil": None})

    def test_simular_mostra_o_depois_sem_gravar(self):
        self.m.perfis[2].salvar(Perfil(termos=["Python"]))
        corpo = self.ok(self.patch(2, {"adicionar": {"termos": ["dados"]}, "simular": True}))
        self.assertEqual((corpo["antes"]["termos"], corpo["depois"]["termos"], corpo["salvo"]), (["Python"], ["Python", "dados"], False))
        self.assertEqual(self.m.perfis[2].obter().termos, ["Python"])

    def test_adicionar_remover_e_definir_gravam_so_na_pessoa(self):
        self.m.perfis[1].salvar(Perfil(termos=["da pessoa um"]))
        self.m.perfis[2].salvar(Perfil(termos=["Python", "Front-end"], skills=["SQL"]))
        corpo = self.ok(
            self.patch(
                2,
                {
                    "adicionar": {"termos": ["python", "dados"], "modalidades": ["hibrido"]},
                    "remover": {"termos": ["frontend"]},
                    "definir": {"publicada_desde_dias": 7, "ocultar_candidatadas": False, "salario_minimo": None},
                },
            )
        )
        self.assertTrue(corpo["salvo"])
        gravado = self.m.perfis[2].obter()
        self.assertEqual(gravado.termos, ["Python", "dados"])  # "python" já estava (por palavra); front-end saiu
        self.assertEqual(gravado.modalidades, [Modalidade.HIBRIDO])
        self.assertEqual((gravado.publicada_desde_dias, gravado.ocultar_candidatadas, gravado.skills), (7, False, ["SQL"]))
        self.assertEqual(corpo["depois"]["modalidades"], ["Híbrido"])
        self.assertEqual(self.m.perfis[1].obter().termos, ["da pessoa um"])

    def test_sem_perfil_parte_do_vazio(self):
        corpo = self.ok(self.patch(1, {"adicionar": {"termos": ["dados"]}}))
        self.assertIsNone(corpo["antes"])
        self.assertEqual(self.m.perfis[1].obter().termos, ["dados"])
        self.assertIsNone(self.m.perfis[2].obter())

    def test_invalidos_sao_422_e_nao_gravam(self):
        self.m.perfis[2].salvar(Perfil(termos=["Python"]))
        corpos = [
            {},
            {"remover": {"skills": ["Java"]}},  # não está lá
            {"remover": {"termos": ["Py"]}},  # por palavra: Py não é Python
            {"adicionar": {"cor": ["azul"]}},
            {"adicionar": {"niveis": ["estagiario"]}},
            {"adicionar": {"termos": ["—"]}},
            {"definir": {"termos": ["x"]}},
            {"definir": {"publicada_desde_dias": 0}},
            {"definir": {"salario_minimo": True}},
            {"definir": {"ocultar_candidatadas": None}},
            {"adicionar": {"termos": ["x" * 201]}},
            {"adicionar": {"termos": "dados"}},
            {"adicionar": {"termos": ["dados"]}, "simular": "sim"},
        ]
        for corpo in corpos:
            with self.subTest(corpo=corpo):
                self.assertEqual(self.patch(2, corpo).status_code, 422)
        self.assertEqual(self.m.perfis[2].obter().termos, ["Python"])

    def test_aplicar_mudancas_nao_mexe_no_perfil_de_origem(self):
        original = Perfil(termos=["Python"])
        aplicar_mudancas(original, {"termos": ["dados"]}, {}, {})
        self.assertEqual(original.termos, ["Python"])

    def test_atualizar_da_memoria_nao_grava_se_a_mudanca_falha(self):
        repo = PerfilBuscaRepositoryMemoria(1)
        repo.salvar(Perfil(termos=["a"]))

        def quebra(_):
            raise ValueError("x")

        with self.assertRaises(ValueError):
            repo.atualizar(quebra)
        antes, depois = repo.atualizar(lambda p: Perfil(termos=[*p.termos, "b"]))
        self.assertEqual((antes.termos, depois.termos, repo.obter().termos), (["a"], ["a", "b"], ["a", "b"]))


class NotaMinimaEEstadoTest(FerramentasBase):
    def test_nota_minima_so_da_pessoa_e_vale_para_os_avisos(self):
        self.dar_notas(2, {URL_X: 75, URL_Y: 92})
        corpo = self.ok(self.chamar(2, "PUT", "/aviso/nota-minima", {"nota_minima": 80}))
        self.assertEqual(set(corpo), {"pessoa_id", "chat_id", "pareado_em", "aviso_ativo", "nota_minima"})
        self.assertEqual((corpo["pessoa_id"], corpo["nota_minima"]), (2, 80))
        self.assertEqual(self.servico.da_pessoa(1).nota_minima, 70)
        self.assertEqual([v["url"] for v in self.avisos()[2]["vagas"]], [URL_Y])
        for nota in (101, -1, "80", True, 50.5):
            with self.subTest(nota=nota):
                self.assertEqual(self.chamar(2, "PUT", "/aviso/nota-minima", {"nota_minima": nota}).status_code, 422)

    def test_estado_grava_le_e_e_da_pessoa(self):
        self.assertEqual(self.ok(self.chamar(2, "GET", "/estado")), {"estado": {}})
        estado = {"lista": [URL_X, URL_Y], "esperando": {"acao": "salvar", "url": URL_Y}}
        self.assertEqual(self.ok(self.chamar(2, "PUT", "/estado", {"estado": estado})), {"estado": estado})
        self.assertEqual(self.ok(self.chamar(2, "GET", "/estado")), {"estado": estado})
        self.assertEqual(self.ok(self.chamar(1, "GET", "/estado")), {"estado": {}})

        self.servico.desparear_pessoa(2)
        self.parear(2, CHAT_DOIS)
        self.assertEqual(self.ok(self.chamar(2, "GET", "/estado")), {"estado": {}})  # conversa nova, memória nova

    def test_estado_invalido_e_422(self):
        grande = {"x": "a" * MAX_ESTADO_BYTES}
        for corpo in ({"estado": [1]}, {"estado": "x"}, {"estado": grande}, {"estado": {"t": "a\x00b"}}, {}):
            with self.subTest(corpo=str(corpo)[:40]):
                self.assertEqual(self.chamar(2, "PUT", "/estado", corpo).status_code, 422)
        for bruto in (b'{"estado": {"n": NaN}}', b'{"estado": {"t": "\\ud83d"}}'):  # NaN; surrogate solto
            with self.subTest(bruto=bruto):
                r = self.api.put(f"{P}/2/estado", headers=ESCRITA, content=bruto)
                self.assertEqual(r.status_code, 422)
        self.assertEqual(self.ok(self.chamar(2, "GET", "/estado")), {"estado": {}})


if __name__ == "__main__":
    unittest.main()
