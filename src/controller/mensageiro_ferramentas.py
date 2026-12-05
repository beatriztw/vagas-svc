"""Rotas das ferramentas do bot do Telegram (`/interno/mensageiro/pessoas/{pessoa_id}/*`, Bearer do mensageiro).

A pessoa vem do caminho e só vale se tem chat pareado (senão 404, como `resumo` e `mensagens`): o mensageiro tira
o `pessoa_id` do pareamento do chat (`GET /interno/mensageiro/chats/{chat_id}`), nunca do texto da conversa.
Cada rota chama o serviço que a tela chama para a mesma ação (ver `src/service/mensageiro_ferramentas.py`).
Escritas exigem `Content-Type: application/json`. O servidor não loga texto, URL de vaga, chat_id nem currículo.
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from src.controller.candidaturas import exigir_json
from src.controller.mensageiro import (
    PREFIXO,
    SEM_CACHE,
    da_pareada,
    exigir_mensageiro,
    pareamento_json,
    timer_json,
)
from src.controller.perfil_json import PerfilJson
from src.model.candidatura import StatusCandidatura
from src.model.perfil import Perfil
from src.repository.base import MAX_DESLOCAMENTO_VAGAS, MAX_ITENS_POR_LISTA, MAX_SALARIO_MINIMO, MAX_TAMANHO_BUSCA
from src.service.curriculo_pdf import gerar_pdf
from src.service.mensageiro_ferramentas import (
    DIAS_PARADA_PADRAO,
    MAX_DIAS_PARADA,
    MAX_VAGAS_POR_LISTA,
    FerramentasMensageiro,
    JaExiste,
    NaoEncontrado,
)
from src.service.mensageiro_service import MensageiroService

# Teto de `POST /vagas/vistas`: uma lista do chat por vez.
MAX_URLS_VISTAS = 50


class _Corpo(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UrlJson(_Corpo):
    url: str = Field(min_length=1)


class SalvaJson(UrlJson):
    salvar: StrictBool


class VistasJson(_Corpo):
    urls: list[str] = Field(min_length=1, max_length=MAX_URLS_VISTAS)


class RotuloJson(UrlJson):
    # Sem padrão: `null` (apagar o rótulo) tem que vir escrito.
    faixa: str | None


class PedidoIAJson(UrlJson):
    tipo: str


class StatusJson(_Corpo):
    # Fora do enum: o Pydantic recusa com 422, como o `PATCH /candidaturas/{id}` da API.
    status: StatusCandidatura


class ListasDoPerfil(_Corpo):
    termos: list[str] = Field(default=[], max_length=MAX_ITENS_POR_LISTA)
    excluir: list[str] = Field(default=[], max_length=MAX_ITENS_POR_LISTA)
    modalidades: list[str] = Field(default=[], max_length=MAX_ITENS_POR_LISTA)
    localidades: list[str] = Field(default=[], max_length=MAX_ITENS_POR_LISTA)
    plataformas: list[str] = Field(default=[], max_length=MAX_ITENS_POR_LISTA)
    niveis: list[str] = Field(default=[], max_length=MAX_ITENS_POR_LISTA)
    skills: list[str] = Field(default=[], max_length=MAX_ITENS_POR_LISTA)


class EscalaresDoPerfil(_Corpo):
    # Só o que vier escrito muda (`exclude_unset`); `null` limpa os opcionais. Faixas: `validar_perfil`.
    publicada_desde_dias: StrictInt | None = None
    ocultar_candidatadas: StrictBool = True
    salario_minimo: StrictInt | None = Field(default=None, le=MAX_SALARIO_MINIMO)
    salario_minimo_usd: StrictInt | None = Field(default=None, le=MAX_SALARIO_MINIMO)


class MudancaDoPerfilJson(_Corpo):
    adicionar: ListasDoPerfil = ListasDoPerfil()
    remover: ListasDoPerfil = ListasDoPerfil()
    definir: EscalaresDoPerfil = EscalaresDoPerfil()
    simular: StrictBool = False


class NotaMinimaJson(_Corpo):
    nota_minima: StrictInt = Field(ge=0, le=100)


class EstadoJson(_Corpo):
    estado: dict[str, Any]


class NovoTimerJson(_Corpo):
    # tipo e vence_em (ISO 8601 com fuso) conferidos no serviço; `dados` é do bot (objeto JSON até 8 KB).
    tipo: str
    vence_em: str
    dados: dict[str, Any]


def _perfil(perfil: Perfil | None) -> dict | None:
    """O formato de `GET /perfil`."""
    return PerfilJson.de(perfil).model_dump(mode="json") if perfil is not None else None


def _sem_corpo(status_code: int = 204) -> Response:
    return Response(status_code=status_code, headers=SEM_CACHE)


def criar_router_mensageiro_ferramentas(servico: FerramentasMensageiro, mensageiro: MensageiroService) -> APIRouter:
    router = APIRouter(
        prefix=f"{PREFIXO}/pessoas/{{pessoa_id}}", include_in_schema=False, dependencies=[Depends(exigir_mensageiro)]
    )
    escrita = [Depends(exigir_json)]

    def executar(chamar):
        """404 para pessoa sem pareamento e para o que não é dela; 409 para o que já existe."""
        try:
            return da_pareada(chamar)
        except NaoEncontrado as e:
            raise HTTPException(404, str(e), headers=SEM_CACHE) from None
        except JaExiste as e:
            raise HTTPException(409, str(e), headers=SEM_CACHE) from None

    # --- Vagas --------------------------------------------------------------------------------------------------

    @router.get("/vagas")
    def vagas(
        pessoa_id: int,
        busca: str | None = Query(None, max_length=MAX_TAMANHO_BUSCA),
        so_novas: bool = False,
        faixa: str | None = None,
        salvas: bool = False,
        limite: int = Query(10, ge=1, le=MAX_VAGAS_POR_LISTA),
        deslocamento: int = Query(0, ge=0, le=MAX_DESLOCAMENTO_VAGAS),
    ) -> dict:
        return executar(lambda: servico.vagas(pessoa_id, busca, so_novas, faixa, salvas, limite, deslocamento))

    @router.get("/vagas/detalhe")
    def detalhe(pessoa_id: int, url: str | None = None) -> dict:
        return executar(lambda: servico.detalhe(pessoa_id, url))

    @router.get("/vagas/ia")
    def ia_da_vaga(pessoa_id: int, url: str | None = None) -> dict:
        return executar(lambda: servico.ia_da_vaga(pessoa_id, url))

    @router.post("/vagas/salva", status_code=204, dependencies=escrita)
    def salvar(pessoa_id: int, corpo: SalvaJson) -> Response:
        executar(lambda: servico.salvar(pessoa_id, corpo.url, corpo.salvar))
        return _sem_corpo()

    @router.post("/vagas/vistas", dependencies=escrita)
    def vistas(pessoa_id: int, corpo: VistasJson) -> dict:
        return {"marcadas": executar(lambda: servico.marcar_vistas(pessoa_id, corpo.urls))}

    @router.post("/vagas/encerrada", status_code=204, dependencies=escrita)
    def encerrar(pessoa_id: int, corpo: UrlJson) -> Response:
        executar(lambda: servico.encerrar(pessoa_id, corpo.url))
        return _sem_corpo()

    @router.put("/vagas/rotulo", dependencies=escrita)
    def rotular(pessoa_id: int, corpo: RotuloJson) -> dict:
        return {"faixa": executar(lambda: servico.rotular(pessoa_id, corpo.url, corpo.faixa))}

    # --- IA -----------------------------------------------------------------------------------------------------

    @router.post("/vagas/ia", status_code=202, dependencies=escrita)
    def pedir_ia(pessoa_id: int, corpo: PedidoIAJson) -> dict:
        return executar(lambda: servico.pedir_ia(pessoa_id, corpo.url, corpo.tipo))

    @router.get("/pedidos-ia/{id}")
    def pedido(pessoa_id: int, id: int) -> dict:
        return executar(lambda: servico.pedido(pessoa_id, id))

    @router.get("/pedidos-ia/{id}/curriculo.pdf")
    def curriculo_pdf(pessoa_id: int, id: int) -> Response:
        adaptado = executar(lambda: servico.curriculo_do_pedido(pessoa_id, id))
        return Response(
            gerar_pdf(adaptado.conteudo_md, adaptado.titulo),
            media_type="application/pdf",
            # Só o id do pedido no nome: o título do adaptado pode ter o nome da pessoa ou da empresa.
            headers={"Content-Disposition": f'attachment; filename="curriculo-{id}.pdf"', **SEM_CACHE},
        )

    @router.get("/ia/lote")
    def lote(pessoa_id: int) -> dict:
        return executar(lambda: servico.lote(pessoa_id))

    @router.post("/ia/lote/pausar", dependencies=escrita)
    def pausar_lote(pessoa_id: int) -> dict:
        return executar(lambda: servico.pausar_lote(pessoa_id))

    @router.post("/ia/lote/retomar", dependencies=escrita)
    def retomar_lote(pessoa_id: int) -> dict:
        return executar(lambda: servico.retomar_lote(pessoa_id))

    # --- Coleta -------------------------------------------------------------------------------------------------

    @router.post("/coletas", status_code=202, dependencies=escrita)
    def coletar(pessoa_id: int) -> dict:
        # Outra coleta rodando: ColetaEmAndamento, que o handler do app transforma em 409.
        executar(lambda: servico.coletar(pessoa_id))
        return {"iniciada": True}

    @router.get("/coletas/estado")
    def estado_da_coleta(pessoa_id: int) -> dict:
        return executar(lambda: servico.estado_da_coleta(pessoa_id))

    # --- Candidaturas -------------------------------------------------------------------------------------------

    @router.get("/candidaturas")
    def candidaturas(pessoa_id: int, status: str | None = None) -> dict:
        return {"candidaturas": executar(lambda: servico.candidaturas(pessoa_id, status))}

    @router.get("/candidaturas/paradas")
    def candidaturas_paradas(pessoa_id: int, dias: int = Query(DIAS_PARADA_PADRAO, ge=1, le=MAX_DIAS_PARADA)) -> dict:
        return {"candidaturas": executar(lambda: servico.candidaturas_paradas(pessoa_id, dias))}

    @router.post("/candidaturas", status_code=201, dependencies=escrita)
    def marcar_aplicada(pessoa_id: int, corpo: UrlJson) -> dict:
        return executar(lambda: servico.marcar_aplicada(pessoa_id, corpo.url))

    @router.patch("/candidaturas/{id}", dependencies=escrita)
    def mudar_status(pessoa_id: int, id: int, corpo: StatusJson) -> dict:
        return executar(lambda: servico.mudar_status(pessoa_id, id, corpo.status))

    @router.delete("/candidaturas/{id}", status_code=204, dependencies=escrita)
    def desfazer(pessoa_id: int, id: int) -> Response:
        executar(lambda: servico.desfazer_candidatura(pessoa_id, id))
        return _sem_corpo()

    # --- Perfil -------------------------------------------------------------------------------------------------

    @router.get("/perfil")
    def perfil(pessoa_id: int) -> dict:
        return {"perfil": _perfil(executar(lambda: servico.perfil(pessoa_id)))}

    @router.patch("/perfil", dependencies=escrita)
    def mudar_perfil(pessoa_id: int, corpo: MudancaDoPerfilJson) -> dict:
        antes, depois, salvo = executar(
            lambda: servico.mudar_perfil(
                pessoa_id,
                corpo.adicionar.model_dump(exclude_unset=True),
                corpo.remover.model_dump(exclude_unset=True),
                corpo.definir.model_dump(exclude_unset=True),
                corpo.simular,
            )
        )
        return {"antes": _perfil(antes), "depois": _perfil(depois), "salvo": salvo}

    # --- Currículos ---------------------------------------------------------------------------------------------

    @router.get("/curriculos")
    def curriculos(pessoa_id: int) -> dict:
        return executar(lambda: servico.curriculos(pessoa_id))

    # --- Aviso e memória do bot ---------------------------------------------------------------------------------

    @router.put("/aviso/nota-minima", dependencies=escrita)
    def nota_minima(pessoa_id: int, corpo: NotaMinimaJson) -> dict:
        return pareamento_json(executar(lambda: mensageiro.definir_nota_minima(pessoa_id, corpo.nota_minima)))

    @router.get("/timers")
    def timers(pessoa_id: int, tipo: str | None = None) -> dict:
        return {"timers": [timer_json(t) for t in executar(lambda: mensageiro.timers(pessoa_id, tipo))]}

    @router.post("/timers", status_code=201, dependencies=escrita)
    def criar_timer(pessoa_id: int, corpo: NovoTimerJson) -> dict:
        return timer_json(executar(lambda: mensageiro.criar_timer(pessoa_id, corpo.tipo, corpo.vence_em, corpo.dados)))

    @router.delete("/timers/{timer_id}", status_code=204, dependencies=escrita)
    def cancelar_timer(pessoa_id: int, timer_id: int) -> Response:
        if not executar(lambda: mensageiro.cancelar_timer(pessoa_id, timer_id)):
            raise HTTPException(404, "Timer não encontrado", headers=SEM_CACHE)
        return _sem_corpo()

    @router.get("/estado")
    def estado(pessoa_id: int) -> dict:
        return {"estado": executar(lambda: mensageiro.estado(pessoa_id))}

    @router.put("/estado", dependencies=escrita)
    def gravar_estado(pessoa_id: int, corpo: EstadoJson) -> dict:
        return {"estado": executar(lambda: mensageiro.gravar_estado(pessoa_id, corpo.estado))}

    return router
