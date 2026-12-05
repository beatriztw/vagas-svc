"""Cartões e timers do bot do Telegram: vaga mais rica (aviso, resumo e lista), timers e candidaturas paradas.

Tudo escrito à mão: pessoas, vagas, chats, resumos da IA e datas inventados (nada aqui é resposta gravada nem dado
real). Duas pessoas pareadas têm a MESMA URL (`URL_X`) com títulos e resumos diferentes; `URL_Y` é só da pessoa 2.
"""

import json
from datetime import datetime, timedelta, timezone

from src.model.detalhe_vaga import DetalheVaga, Salario
from src.model.mensageiro import MAX_DADOS_TIMER_BYTES, MAX_TIMERS_ATIVOS
from src.model.pedido_ia import MAX_MOTIVO, motivo_do_resumo
from src.model.vaga_externa import VagaExterna
from tests.test_mensageiro import AUTH, CHAT_DOIS, CHAT_UM, ESCRITA, URL_X, URL_Y
from tests.test_mensageiro_ferramentas import P, FerramentasBase
from tests.test_seletor_pessoa import vaga

T = "/interno/mensageiro/timers"
AGORA = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

# Uma chamada válida de cada rota nova de pessoa (método, caminho depois de /pessoas/{id}, corpo JSON ou None).
ROTAS_DA_PESSOA = [
    ("GET", "/timers", None),
    ("POST", "/timers", {"tipo": "lembrete", "vence_em": "2026-12-06T10:00:00-03:00", "dados": {"texto": "x"}}),
    ("DELETE", "/timers/1", {}),
    ("GET", "/candidaturas/paradas", None),
]


def iso(instante: datetime) -> str:
    return instante.isoformat()


class TimersBase(FerramentasBase):
    """As duas pessoas pareadas; o relógio do mensageiro e das ferramentas parado em `self.agora`."""

    def setUp(self):
        super().setUp()
        self.agora = AGORA
        self.servico._relogio = lambda: self.agora
        self.ferramentas = self.m.app.state.ferramentas_mensageiro
        self.ferramentas._relogio = lambda: self.agora

    def criar_timer(self, pessoa_id, tipo="lembrete", vence_em=None, dados=None, status=201):
        corpo = {
            "tipo": tipo,
            "vence_em": iso(vence_em or self.agora + timedelta(hours=1)),
            "dados": {"texto": "Olhar a vaga"} if dados is None else dados,
        }
        return self.ok(self.chamar(pessoa_id, "POST", "/timers", corpo), status)

    def timers(self, pessoa_id, query=""):
        return self.ok(self.chamar(pessoa_id, "GET", f"/timers{query}"))["timers"]

    def vencidos(self, query=""):
        r = self.api.get(f"{T}/vencidos{query}", headers=AUTH)
        return self.ok(r)["timers"]

    def disparar(self, timer_id, corpo=None):
        return self.api.post(f"{T}/{timer_id}/disparado", headers=ESCRITA, json=corpo or {})


# --- A. Vaga mais rica ------------------------------------------------------------------------------------------


class VagaMaisRicaTest(TimersBase):
    def setUp(self):
        super().setUp()
        self.servico._relogio = lambda: datetime.now(timezone.utc)  # aviso compara com o pareamento real
        self.ferramentas._relogio = lambda: datetime.now(timezone.utc)

    def pronto(self, pessoa_id, url, n, resumo, base_id=None, versao="compatibilidade-v1"):
        """Um pedido de compatibilidade pronto, como o worker grava (o `resumo` é o que vira o motivo)."""
        repo = self.m.pedidos[pessoa_id]
        base = base_id if base_id is not None else self.m.curriculos[pessoa_id].obter_base().id
        faixa = "alta" if n >= 70 else "média" if n >= 40 else "baixa"
        pedido, _ = repo.criar(url, "compatibilidade", curriculo_base_id=base)
        self.assertEqual(repo.proximo().id, pedido.id)
        resultado = {"nota": n, "faixa": faixa, "atende": [], "falta": [], "eliminatorios": [], "resumo": resumo}
        repo.concluir(pedido.id, 1, resultado, versao, "modelo-teste", n, faixa)

    def test_aviso_traz_salario_motivo_e_o_resto_do_cartao_de_cada_pessoa(self):
        self.m.vagas[2].registrar(
            [VagaExterna(titulo="Analista Dois", empresa="Empresa Teste", plataforma="Teste", url=URL_X,
                         local="Cidade Teste", remoto=True)],
            "termo",
        )
        self.m.vagas[2].gravar_detalhe(URL_X, DetalheVaga(salario=Salario(800000, 1000000, "BRL", "monthly")))
        self.pronto(2, URL_X, 86, "Pede SQL e Power BI, que você usa há 3 anos. Falta inglês avançado.")
        self.pronto(1, URL_X, 75, "Bate com a experiência em dados. O resto é secundário.")

        pessoas = self.avisos()
        dois = pessoas[2]["vagas"][0]
        self.assertEqual(
            dois,
            {
                "url": URL_X, "titulo": "Analista Dois", "empresa": "Empresa Teste", "nota": 86, "plataforma": "Teste",
                "local": "Cidade Teste", "remoto": True, "faixa": "alta",
                "salario": {"minimo": 800000, "maximo": 1000000, "moeda": "BRL", "periodo": "monthly"},
                "motivo": "Pede SQL e Power BI, que você usa há 3 anos.",
            },
        )
        um = pessoas[1]["vagas"][0]
        self.assertEqual((um["titulo"], um["motivo"], um["salario"]), ("Analista Um", "Bate com a experiência em dados.", None))

    def test_resumo_traz_os_campos_novos(self):
        self.pronto(2, URL_Y, 90, "Vaga de engenharia com Python! Paga bem.")
        vagas = self.ok(self.api.get("/interno/mensageiro/pessoas/2/resumo", headers=AUTH))["vagas"]
        self.assertEqual([(v["url"], v["faixa"], v["motivo"], v["plataforma"]) for v in vagas],
                         [(URL_Y, "alta", "Vaga de engenharia com Python!", "Teste")])
        self.assertIn("salario", vagas[0])
        self.assertIn("remoto", vagas[0])
        self.assertIn("local", vagas[0])

    def test_lista_de_vagas_traz_salario_e_motivo_so_da_pessoa(self):
        self.m.vagas[2].gravar_detalhe(URL_Y, DetalheVaga(salario=Salario(None, 500000, "BRL", "monthly")))
        self.pronto(2, URL_X, 50, "Metade dos requisitos. Talvez.")
        por_url = {v["url"]: v for v in self.vagas(2)["vagas"]}
        self.assertEqual(por_url[URL_X]["motivo"], "Metade dos requisitos.")
        self.assertIsNone(por_url[URL_X]["salario"])
        self.assertEqual(por_url[URL_Y]["salario"], {"minimo": None, "maximo": 500000, "moeda": "BRL", "periodo": "monthly"})
        self.assertIsNone(por_url[URL_Y]["motivo"])  # sem nota, sem motivo
        self.assertEqual([v["motivo"] for v in self.vagas(1)["vagas"]], [None])  # o resumo é da pessoa 2

    def test_motivo_e_do_pedido_que_deu_a_nota(self):
        base = self.m.curriculos[2].obter_base().id
        self.pronto(2, URL_X, 80, "Do pedido antigo.")
        self.pronto(2, URL_X, 72, "Do pedido novo.")
        self.pronto(2, URL_X, 30, "De outra base.", base_id=base + 1000)  # não vale para a base vigente
        self.pronto(2, URL_Y, 60, "Da versão velha do prompt.", versao="compatibilidade-v0")
        self.pronto(2, URL_Y, 65, "Da versão nova do prompt.", versao="compatibilidade-v2")
        self.pronto(2, URL_X, 99, "Da versão velha também.", versao="compatibilidade-v1")  # v2 é a que vale

        por_url = {v["url"]: v for v in self.vagas(2)["vagas"]}
        self.assertEqual((por_url[URL_Y]["nota"], por_url[URL_Y]["motivo"]), (65, "Da versão nova do prompt."))
        self.assertEqual((por_url[URL_X]["nota"], por_url[URL_X]["motivo"]), (None, None))

    def test_motivo_le_uma_vez_so_para_a_lista(self):
        self.pronto(2, URL_X, 80, "Um.")
        self.pronto(2, URL_Y, 81, "Dois.")
        repo = self.m.pedidos[2]
        chamadas = []
        original = repo.resumos_compatibilidade
        repo.resumos_compatibilidade = lambda *a: chamadas.append(a) or original(*a)
        self.vagas(2)
        self.avisos()
        self.assertEqual(len(chamadas), 2)  # uma na lista, uma no aviso (não uma por vaga)
        self.assertEqual(set(chamadas[0][2]), {URL_X, URL_Y})

    def test_resumo_estranho_vira_motivo_nulo(self):
        for resumo in (None, 42, ["lista"], "   "):
            with self.subTest(resumo=resumo):
                self.m.pedidos[2]._armazem.linhas.clear()
                self.pronto(2, URL_X, 80, resumo)
                self.assertIsNone({v["url"]: v for v in self.vagas(2)["vagas"]}[URL_X]["motivo"])

    def test_aviso_vai_ate_30_vagas_por_pessoa(self):
        urls = [f"https://exemplo.test/vaga/muitas-{i}" for i in range(35)]
        self.m.vagas[2].registrar([vaga(u, f"Vaga {i}") for i, u in enumerate(urls)], "termo")
        self.dar_notas(2, {u: 90 for u in urls})
        self.assertEqual(len(self.avisos()[2]["vagas"]), 30)

    def test_primeira_frase_ate_200_caracteres(self):
        self.assertEqual(motivo_do_resumo("Usa Python 3.12 há anos. Falta Go."), "Usa Python 3.12 há anos.")
        self.assertEqual(motivo_do_resumo("  Quebra\nde   linha?  Sim."), "Quebra de linha?")
        self.assertEqual(motivo_do_resumo("Sem ponto final"), "Sem ponto final")
        longa = "palavra " * 60 + "."
        motivo = motivo_do_resumo(longa)
        self.assertLessEqual(len(motivo), MAX_MOTIVO)
        self.assertTrue(motivo.endswith("palavra…"))
        self.assertIsNone(motivo_do_resumo(""))


# --- B. Timers --------------------------------------------------------------------------------------------------


class TimersRegrasComunsTest(TimersBase):
    def test_sem_token_e_401(self):
        rotas = [*ROTAS_DA_PESSOA]
        for metodo, caminho, corpo in rotas:
            with self.subTest(rota=(metodo, caminho)):
                r = self.chamar(2, metodo, caminho, corpo, headers={"Content-Type": "application/json"})
                self.assertEqual(r.status_code, 401)
        self.assertEqual(self.api.get(f"{T}/vencidos").status_code, 401)
        self.assertEqual(self.api.post(f"{T}/1/disparado", json={}).status_code, 401)

    def test_pessoa_sem_pareamento_e_404_e_nada_e_criado(self):
        self.servico.desparear_pessoa(1)
        for metodo, caminho, corpo in ROTAS_DA_PESSOA:
            with self.subTest(rota=(metodo, caminho)):
                r = self.chamar(1, metodo, caminho, corpo)
                self.assertEqual((r.status_code, r.json()), (404, {"detail": "Pessoa sem chat pareado"}))
        self.assertEqual(self.chamar(99, "GET", "/timers").status_code, 404)
        self.assertEqual(self.servico.repositorio._timers, {})

    def test_escrita_sem_content_type_json_e_415(self):
        corpo = json.dumps(ROTAS_DA_PESSOA[1][2])
        self.assertEqual(self.api.post(f"{P}/2/timers", headers=AUTH, content=corpo).status_code, 415)
        self.assertEqual(self.api.post(f"{T}/1/disparado", headers=AUTH, content="{}").status_code, 415)

    def test_respostas_nao_vao_para_cache(self):
        for r in (self.chamar(2, "GET", "/timers"), self.api.get(f"{T}/vencidos", headers=AUTH)):
            self.assertEqual(r.headers["cache-control"], "no-store")


class CriarEListarTimersTest(TimersBase):
    def test_cria_no_formato_do_contrato_e_lista_so_os_ativos_por_vence_em(self):
        depois = self.criar_timer(2, "lembrete", self.agora + timedelta(days=2), {"texto": "Ligar", "vaga_url": URL_X})
        antes = self.criar_timer(2, "acompanhar", self.agora + timedelta(minutes=1),
                                 {"tipo_pedido": "curriculo", "pedido_id": 7, "rotulo": "Currículo", "desde": iso(self.agora)})
        self.assertEqual(
            depois,
            {"id": depois["id"], "pessoa_id": 2, "tipo": "lembrete", "vence_em": iso(self.agora + timedelta(days=2)),
             "dados": {"texto": "Ligar", "vaga_url": URL_X}, "estado": "ativo", "criado_em": iso(self.agora)},
        )
        self.assertEqual([t["id"] for t in self.timers(2)], [antes["id"], depois["id"]])
        self.assertEqual([t["id"] for t in self.timers(2, "?tipo=lembrete")], [depois["id"]])
        self.assertEqual(self.ok(self.chamar(2, "DELETE", f"/timers/{antes['id']}", {}), 204), None)
        self.assertEqual([t["id"] for t in self.timers(2)], [depois["id"]])

    def test_vence_em_com_outro_fuso_e_o_mesmo_instante(self):
        criado = self.criar_timer(2, vence_em=datetime(2026, 12, 6, 7, 0, tzinfo=timezone(timedelta(hours=-3))))
        self.assertEqual(datetime.fromisoformat(criado["vence_em"]), datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc))

    def test_isolamento_entre_as_duas_pessoas(self):
        dela = self.criar_timer(2, dados={"texto": "Da pessoa 2"})
        self.assertEqual(self.timers(1), [])
        r = self.chamar(1, "DELETE", f"/timers/{dela['id']}", {})
        self.assertEqual((r.status_code, r.json()), (404, {"detail": "Timer não encontrado"}))
        self.assertEqual([t["id"] for t in self.timers(2)], [dela["id"]])

    def test_cancelar_o_que_nao_esta_ativo_ou_nao_existe_e_404(self):
        criado = self.criar_timer(2)
        self.assertEqual(self.chamar(2, "DELETE", f"/timers/{criado['id']}", {}).status_code, 204)
        for tid in (criado["id"], 999, 2**70):
            with self.subTest(tid=tid):
                self.assertEqual(self.chamar(2, "DELETE", f"/timers/{tid}", {}).status_code, 404)

    def test_validacoes_sao_422_e_nao_gravam(self):
        base = {"tipo": "lembrete", "vence_em": iso(self.agora + timedelta(hours=1)), "dados": {"texto": "x"}}
        invalidos = {
            "passado mais de 1 min": {"vence_em": iso(self.agora - timedelta(minutes=2))},
            "mais de 90 dias": {"vence_em": iso(self.agora + timedelta(days=90, minutes=1))},
            "sem fuso": {"vence_em": "2026-12-06T10:00:00"},
            "não é data": {"vence_em": "sexta às 10h"},
            "número": {"vence_em": 1765000000},
            "tipo estranho": {"tipo": "alarme"},
            "dados lista": {"dados": [1, 2]},
            "dados texto": {"dados": "x"},
            "dados grande": {"dados": {"texto": "a" * MAX_DADOS_TIMER_BYTES}},
            "dados com NUL": {"dados": {"texto": "a\x00b"}},
            "campo a mais": {"pessoa_id": 1},
        }
        for nome, mudanca in invalidos.items():
            with self.subTest(nome):
                r = self.chamar(2, "POST", "/timers", {**base, **mudanca})
                self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(self.timers(2), [])
        self.assertEqual(self.chamar(2, "GET", "/timers?tipo=alarme").status_code, 422)

    def test_limites_que_valem(self):
        self.criar_timer(2, vence_em=self.agora - timedelta(seconds=50))  # relógio do bot um pouco atrás
        self.criar_timer(2, vence_em=self.agora + timedelta(days=90))
        dados = {"texto": "a" * (MAX_DADOS_TIMER_BYTES - len('{"texto": ""}'))}
        self.criar_timer(2, dados=dados)
        self.assertEqual(len(self.timers(2)), 3)

    def test_teto_de_50_ativos_por_pessoa(self):
        ids = [self.criar_timer(2)["id"] for _ in range(MAX_TIMERS_ATIVOS)]
        r = self.chamar(2, "POST", "/timers", {"tipo": "vigia", "vence_em": iso(self.agora + timedelta(hours=1)), "dados": {}})
        self.assertEqual(r.status_code, 422, r.text)
        self.criar_timer(1)  # o teto é por pessoa
        self.chamar(2, "DELETE", f"/timers/{ids[0]}", {})
        self.criar_timer(2)  # cancelado não conta
        self.assertEqual(len(self.timers(2)), MAX_TIMERS_ATIVOS)


class VencidosEDisparadoTest(TimersBase):
    def test_vencidos_so_os_ativos_ja_vencidos_de_pessoas_pareadas_do_mais_antigo(self):
        um = self.criar_timer(1, vence_em=self.agora + timedelta(minutes=30))
        dois_cedo = self.criar_timer(2, vence_em=self.agora + timedelta(minutes=10))
        dois_tarde = self.criar_timer(2, vence_em=self.agora + timedelta(hours=5))
        cancelado = self.criar_timer(2, vence_em=self.agora + timedelta(minutes=5))
        self.chamar(2, "DELETE", f"/timers/{cancelado['id']}", {})
        self.assertEqual(self.vencidos(), [])

        self.agora += timedelta(hours=1)
        vencidos = self.vencidos()
        self.assertEqual([(t["id"], t["chat_id"]) for t in vencidos], [(dois_cedo["id"], CHAT_DOIS), (um["id"], CHAT_UM)])
        self.assertEqual(set(vencidos[0]), {"id", "pessoa_id", "tipo", "vence_em", "dados", "estado", "criado_em", "chat_id"})
        self.assertNotIn(dois_tarde["id"], [t["id"] for t in vencidos])
        self.assertEqual([t["id"] for t in self.vencidos("?limite=1")], [dois_cedo["id"]])

        # Pareamento sumido sem passar pelo desparear (o timer ficou ativo): não vai para chat nenhum.
        del self.servico.repositorio._pareamentos[1]
        self.assertEqual([t["id"] for t in self.vencidos()], [dois_cedo["id"]])

    def test_limite_invalido_e_422(self):
        for query in ("?limite=0", "?limite=101", "?limite=x"):
            with self.subTest(query=query):
                self.assertEqual(self.api.get(f"{T}/vencidos{query}", headers=AUTH).status_code, 422)

    def test_disparado_sem_reagendar_sai_dos_vencidos_e_nao_dispara_de_novo(self):
        criado = self.criar_timer(2, vence_em=self.agora + timedelta(minutes=1))
        self.agora += timedelta(minutes=2)
        r = self.disparar(criado["id"], {"reagendar_para": None, "dados": None})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["id"], r.json()["estado"]), (criado["id"], "disparado"))
        self.assertEqual(self.vencidos(), [])
        self.assertEqual(self.timers(2), [])
        de_novo = self.disparar(criado["id"])
        self.assertEqual((de_novo.status_code, de_novo.json()), (409, {"detail": "Timer não está ativo"}))

    def test_disparado_com_reagendar_continua_ativo_com_vence_em_e_dados_novos(self):
        criado = self.criar_timer(2, "acompanhar", self.agora + timedelta(minutes=1), {"rotulo": "Coleta", "pedido_id": None})
        self.agora += timedelta(minutes=2)
        novo_vence = self.agora + timedelta(minutes=1)
        r = self.disparar(criado["id"], {"reagendar_para": iso(novo_vence), "dados": {"rotulo": "Coleta", "tentativas": 2}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            (r.json()["estado"], r.json()["vence_em"], r.json()["dados"]),
            ("ativo", iso(novo_vence), {"rotulo": "Coleta", "tentativas": 2}),
        )
        self.assertEqual(self.vencidos(), [])
        # Sem dados novos, ficam os que estavam.
        self.agora += timedelta(minutes=2)
        r = self.disparar(criado["id"], {"reagendar_para": iso(self.agora + timedelta(minutes=5))})
        self.assertEqual(r.json()["dados"], {"rotulo": "Coleta", "tentativas": 2})

    def test_disparado_invalido(self):
        criado = self.criar_timer(2)
        for corpo in (
            {"reagendar_para": iso(self.agora - timedelta(minutes=5))},
            {"reagendar_para": iso(self.agora + timedelta(days=91))},
            {"reagendar_para": "amanhã"},
            {"reagendar_para": iso(self.agora + timedelta(hours=1)), "dados": [1]},
            {"reagendar_para": iso(self.agora + timedelta(hours=1)), "dados": {"x": "a" * MAX_DADOS_TIMER_BYTES}},
            {"outro": 1},
        ):
            with self.subTest(corpo=corpo):
                self.assertEqual(self.disparar(criado["id"], corpo).status_code, 422)
        self.assertEqual(self.timers(2)[0]["estado"], "ativo")
        for tid in (999, 2**70):
            with self.subTest(tid=tid):
                r = self.disparar(tid)
                self.assertEqual((r.status_code, r.json()), (404, {"detail": "Timer não encontrado"}))

    def test_cancelado_nao_dispara(self):
        criado = self.criar_timer(2)
        self.chamar(2, "DELETE", f"/timers/{criado['id']}", {})
        self.assertEqual(self.disparar(criado["id"]).status_code, 409)


class DespareamentoCancelaTimersTest(TimersBase):
    def test_desparear_cancela_so_os_da_pessoa(self):
        do_um = self.criar_timer(1)
        do_dois = self.criar_timer(2)
        self.assertEqual(self.api.delete(f"/interno/mensageiro/chats/{CHAT_UM}", headers=ESCRITA).status_code, 204)
        self.assertEqual(self.servico.repositorio._timers[do_um["id"]].estado.value, "cancelado")
        self.parear(1, CHAT_UM)
        self.assertEqual(self.timers(1), [])  # parear de novo não ressuscita
        self.assertEqual([t["id"] for t in self.timers(2)], [do_dois["id"]])
        self.assertEqual(self.disparar(do_um["id"]).status_code, 409)

    def test_chat_que_muda_de_pessoa_cancela_os_timers_de_quem_perdeu(self):
        do_um = self.criar_timer(1)
        do_dois = self.criar_timer(2)
        self.parear(2, CHAT_UM)  # o chat da pessoa 1 passa para a 2 (e a 2 deixa o chat dela)
        self.assertEqual(self.servico.repositorio._timers[do_um["id"]].estado.value, "cancelado")
        self.assertEqual(self.servico.repositorio._timers[do_dois["id"]].estado.value, "cancelado")

    def test_parear_de_novo_o_mesmo_chat_mantem_os_timers(self):
        criado = self.criar_timer(2)
        self.parear(2, CHAT_DOIS)
        self.assertEqual([t["id"] for t in self.timers(2)], [criado["id"]])


# --- C. Candidaturas paradas ------------------------------------------------------------------------------------


class CandidaturasParadasTest(TimersBase):
    def setUp(self):
        super().setUp()
        self.agora = datetime.now(timezone.utc)  # a candidatura em memória grava o relógio de verdade

    def paradas(self, pessoa_id, query=""):
        return self.ok(self.chamar(pessoa_id, "GET", f"/candidaturas/paradas{query}"))["candidaturas"]

    def candidatar(self, pessoa_id, url, status=None):
        c = self.ok(self.chamar(pessoa_id, "POST", "/candidaturas", {"url": url}), 201)
        if status:
            self.ok(self.chamar(pessoa_id, "PATCH", f"/candidaturas/{c['id']}", {"status": status}))
        return c

    def test_paradas_por_status_e_dias_no_formato_de_candidaturas(self):
        enviada = self.candidatar(2, URL_X)
        recusada = self.candidatar(2, URL_Y, "recusada")
        self.assertEqual(self.paradas(2), [])  # acabou de mudar

        self.agora += timedelta(days=7, minutes=1)
        paradas = self.paradas(2)
        self.assertEqual([c["id"] for c in paradas], [enviada["id"]])
        self.assertNotIn(recusada["id"], [c["id"] for c in paradas])
        self.assertEqual(
            set(paradas[0]),
            {"id", "vaga_url", "titulo", "empresa", "status", "status_rotulo", "aplicada_em", "atualizada_em"},
        )
        self.assertEqual((paradas[0]["titulo"], paradas[0]["status"]), ("Analista Dois", "enviada"))
        self.assertEqual(self.paradas(2, "?dias=8"), [])
        self.assertEqual(self.paradas(1), [])  # a candidatura é da pessoa 2

    def test_todos_os_status_que_esperam_resposta(self):
        self.m.vagas[2].registrar([vaga(f"https://exemplo.test/vaga/s{i}", f"S{i}") for i in range(9)], "termo")
        esperando = {"enviada", "em_analise", "teste", "entrevista"}
        status = ["enviada", "em_analise", "teste", "entrevista", "oferta", "vaga_encerrada", "recusada",
                  "sem_resposta", "proposta_aceita"]
        for i, s in enumerate(status):
            self.candidatar(2, f"https://exemplo.test/vaga/s{i}", None if s == "enviada" else s)
        self.agora += timedelta(days=8)
        self.assertEqual({c["status"] for c in self.paradas(2)}, esperando)

    def test_timer_candidatura_parada_ativo_tira_da_lista(self):
        x = self.candidatar(2, URL_X)
        y = self.candidatar(2, URL_Y, "entrevista")
        timer = self.criar_timer(2, "candidatura_parada", self.agora + timedelta(days=7), {"candidatura_id": x["id"]})
        self.criar_timer(2, "lembrete", self.agora + timedelta(days=7), {"candidatura_id": y["id"]})  # outro tipo
        self.criar_timer(2, "candidatura_parada", self.agora + timedelta(days=7), {"candidatura_id": True})
        self.agora += timedelta(days=8)
        self.assertEqual([c["id"] for c in self.paradas(2)], [y["id"]])
        # O timer de outra pessoa com o mesmo id não conta.
        um = self.candidatar(1, URL_X)
        self.criar_timer(1, "candidatura_parada", self.agora + timedelta(days=1), {"candidatura_id": y["id"]})
        self.assertEqual([c["id"] for c in self.paradas(2)], [y["id"]])
        self.assertEqual([c["id"] for c in self.paradas(1)], [um["id"]])
        # Disparado: volta para a lista.
        self.assertEqual(self.disparar(timer["id"]).status_code, 200)
        self.assertEqual({c["id"] for c in self.paradas(2)}, {x["id"], y["id"]})

    def test_dias_invalido_e_422(self):
        for query in ("?dias=0", "?dias=61", "?dias=x"):
            with self.subTest(query=query):
                self.assertEqual(self.chamar(2, "GET", f"/candidaturas/paradas{query}").status_code, 422)
