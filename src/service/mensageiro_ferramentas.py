"""As ferramentas do bot do Telegram: o que a pessoa faz na tela, feito pelo chat (`/interno/mensageiro/pessoas/{id}/*`).

Nenhuma regra nova: cada ferramenta chama o mesmo serviço ou repositório que a rota da tela chama, com o
`ContextoPessoa` da pessoa pareada (`MensageiroService.contexto_da_pareada`). A lista é a da tela
(`HistoricoService.pagina`/`salvas`), a nota é a da tela (`PedidoIAService.notas_validas`), a candidatura é a da
tela (`CandidaturaService`). Vaga, pedido ou candidatura que não é da pessoa é `NaoEncontrado` (404), nunca a de outra.

O log não leva texto, URL de vaga, chat_id nem currículo: só o id da pessoa e contagens.
"""

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from src.model.candidatura import CandidaturaComVaga, StatusCandidatura
from src.model.curriculo import Curriculo
from src.model.detalhe_vaga import requisitos_para_json, salario_para_json
from src.model.erros import DadoInvalido
from src.model.mensageiro import TipoTimer
from src.model.pedido_ia import NotaIA, PedidoIA, TipoPedidoIA
from src.model.perfil import Perfil
from src.model.vaga import Modalidade, Nivel
from src.model.vaga_encontrada import VagaEncontrada
from src.repository.base import MAX_LIMITE_VAGAS, MAX_TAMANHO_BUSCA, validar_perfil
from src.repository.candidatura import id_possivel as candidatura_possivel
from src.repository.candidatura import validar_status
from src.repository.pedido_ia import id_possivel as pedido_possivel
from src.service.coleta_service import ColetaService, chave_do_termo
from src.service.historico_service import FaixaFiltro
from src.service.mensageiro_service import MensageiroService
from src.service.pedido_ia_service import MAX_URL

log = logging.getLogger(__name__)

# Uma mensagem do Telegram, não a lista inteira.
MAX_VAGAS_POR_LISTA = 20
# A descrição vai inteira para a tela; para o chat, até aqui.
MAX_DESCRICAO = 6000
# Quanto o POST /coletas espera a coleta pegar a trava (só para responder 409 se outra estiver rodando).
ESPERA_INICIO_COLETA_S = 10.0

# Candidatura parada: status em que a pessoa ainda espera resposta, e quantos dias sem mudança contam.
STATUS_QUE_PARAM = (
    StatusCandidatura.ENVIADA,
    StatusCandidatura.EM_ANALISE,
    StatusCandidatura.TESTE,
    StatusCandidatura.ENTREVISTA,
)
DIAS_PARADA_PADRAO = 7
MAX_DIAS_PARADA = 60

LISTAS_DO_PERFIL = ("termos", "excluir", "modalidades", "localidades", "plataformas", "niveis", "skills")
ESCALARES_DO_PERFIL = ("publicada_desde_dias", "ocultar_candidatadas", "salario_minimo", "salario_minimo_usd")
_ENUMS = {"modalidades": Modalidade, "niveis": Nivel}
_FAIXAS = {"alta": FaixaFiltro.ALTA, "média": FaixaFiltro.MEDIA, "media": FaixaFiltro.MEDIA, "baixa": FaixaFiltro.BAIXA}


class NaoEncontrado(Exception):
    """A vaga, o pedido ou a candidatura não é desta pessoa (ou não existe): 404 com esta mensagem."""


class JaExiste(Exception):
    """O recurso já existe (candidatura da vaga): 409 com esta mensagem."""


def _agora() -> datetime:
    return datetime.now(timezone.utc)


def _iso(valor) -> str | None:
    return valor.isoformat() if valor is not None else None


def validar_faixa_da_lista(faixa: str | None) -> FaixaFiltro | None:
    if faixa is None or not faixa.strip():
        return None
    try:
        return _FAIXAS[faixa.strip().lower()]
    except KeyError:
        raise DadoInvalido("faixa tem que ser alta, média ou baixa") from None


def _url(url: str | None) -> str:
    """URL de vaga de corpo ou query; vazia ou enorme não existe para ninguém (404, sem ir ao banco)."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL or "\x00" in url:
        raise NaoEncontrado("Vaga não encontrada")
    return url


def vaga_resumo(
    vaga: VagaEncontrada,
    notas: Mapping[str, NotaIA],
    candidaturas: Mapping[str, CandidaturaComVaga],
    agora: datetime,
    motivos: Mapping[str, str] | None = None,
) -> dict:
    nota = notas.get(vaga.url)
    candidatura = candidaturas.get(vaga.url)
    return {
        "url": vaga.url,
        "titulo": vaga.titulo,
        "empresa": vaga.empresa,
        "plataforma": vaga.plataforma,
        "local": vaga.local,
        "remoto": vaga.remoto,
        "publicada_em": _iso(vaga.publicada_em),
        "primeira_vez_em": _iso(vaga.primeira_vez_em),
        "vista": vaga.vista_em is not None,
        "salva": vaga.salva_em is not None,
        "expirada": vaga.expirada_em is not None and vaga.expirada_em <= agora,
        "nota": nota.nota if nota is not None else None,
        "faixa": nota.faixa.value if nota is not None else None,
        "candidatura": (
            {"id": candidatura.id, "status": candidatura.status.value} if candidatura is not None else None
        ),
        # O que o cartão do Telegram mostra: o salário que a vaga já tem (centavos) e o porquê da nota.
        "salario": salario_para_json(vaga.salario),
        "motivo": (motivos or {}).get(vaga.url) if nota is not None else None,
    }


def candidatura_json(c: CandidaturaComVaga) -> dict:
    """O formato de `GET /candidaturas` (o `CandidaturaJson` da API)."""
    return {
        "id": c.id,
        "vaga_url": c.vaga_url,
        "titulo": c.titulo,
        "empresa": c.empresa,
        "status": c.status.value,
        "status_rotulo": c.status.rotulo,
        "aplicada_em": _iso(c.aplicada_em),
        "atualizada_em": _iso(c.atualizada_em),
    }


def pedido_json(p: PedidoIA) -> dict:
    return {
        "id": p.id,
        "tipo": p.tipo.value,
        "estado": p.estado.value,
        "vaga_url": p.vaga_url,
        "nota": p.nota,
        "faixa": p.faixa.value if p.faixa is not None else None,
        "curriculo_id": p.curriculo_id,
        "erro": p.erro,
    }


# --- PATCH do perfil ---------------------------------------------------------------------------------------------


def _chave(valor: str, campo: str) -> str:
    """Chave de comparação por palavra (acento, caixa, hífen, gênero e plural não contam): `Java` ≠ `JavaScript`."""
    chave = chave_do_termo(valor)
    if not chave:
        raise DadoInvalido(f"{campo}: item vazio")
    return chave


def _do_enum(valor: str, campo: str):
    """`hibrido`, `Híbrido` e `HÍBRIDO` são `Modalidade.HIBRIDO`; fora do enum é DadoInvalido."""
    enum = _ENUMS[campo]
    chave = chave_do_termo(valor)
    for membro in enum:
        if chave and chave_do_termo(membro.value) == chave:
            return membro
    validos = ", ".join(m.value for m in enum)
    raise DadoInvalido(f"{campo}: {valor!r} não é um destes: {validos}")


def _campos(mudancas: Mapping, permitidos: tuple[str, ...], grupo: str) -> None:
    estranhos = sorted(set(mudancas) - set(permitidos))
    if estranhos:
        raise DadoInvalido(f"{grupo}: campo desconhecido: {', '.join(estranhos)} (use {', '.join(permitidos)})")


def aplicar_mudancas(
    perfil: Perfil | None,
    adicionar: Mapping[str, list[str]],
    remover: Mapping[str, list[str]],
    definir: Mapping[str, object],
) -> Perfil:
    """O perfil depois de remover, adicionar e definir (nessa ordem). Sem perfil salvo, parte do vazio.

    Listas: item igual por palavra a um que já está não entra de novo (fica a grafia que já estava);
    remover item que não está é DadoInvalido (o bot não confirma uma remoção que não aconteceu).
    A validação final (tetos, enums, repetidos) é a de sempre, `validar_perfil`, feita por quem grava."""
    _campos(adicionar, LISTAS_DO_PERFIL, "adicionar")
    _campos(remover, LISTAS_DO_PERFIL, "remover")
    _campos(definir, ESCALARES_DO_PERFIL, "definir")
    if not (any(adicionar.values()) or any(remover.values()) or definir):
        raise DadoInvalido("Nada para mudar: use adicionar, remover ou definir")
    novo = replace(perfil) if perfil is not None else Perfil()
    for campo in LISTAS_DO_PERFIL:
        atuais = list(getattr(novo, campo))
        if campo in _ENUMS:
            chave_de = lambda v, c=campo: _do_enum(v, c)  # noqa: E731
            atuais = [_do_enum(getattr(v, "value", v), campo) for v in atuais]
            chave_atual = lambda v: v  # noqa: E731
        else:
            chave_de = lambda v, c=campo: _chave(v, c)  # noqa: E731
            chave_atual = lambda v: chave_do_termo(v)  # noqa: E731
        for item in remover.get(campo, []):
            alvo = chave_de(item)
            if not any(chave_atual(v) == alvo for v in atuais):
                raise DadoInvalido(f"remover: {item!r} não está em {campo}")
            atuais = [v for v in atuais if chave_atual(v) != alvo]
        for item in adicionar.get(campo, []):
            chave = chave_de(item)
            if not any(chave_atual(v) == chave for v in atuais):
                atuais.append(chave if campo in _ENUMS else item.strip())
        setattr(novo, campo, atuais)
    for campo, valor in definir.items():
        setattr(novo, campo, valor)
    return novo


# --- Coleta em segundo plano -------------------------------------------------------------------------------------


class ColetaEmSegundoPlano:
    """Dispara a MESMA coleta do `POST /coletas` (todas as pessoas, trava de uma por vez, lote da IA no fim)
    numa thread: a coleta leva minutos e a rota do mensageiro não segura a requisição. O estado (rodando, última)
    é o do `ColetaService`, que também vê a coleta da tela e a agendada deste processo."""

    def __init__(self, coleta: ColetaService, espera_inicio_s: float = ESPERA_INICIO_COLETA_S):
        self.coleta = coleta
        self._espera_inicio_s = espera_inicio_s

    def iniciar(self, pessoa_id: int) -> None:
        """Volta quando a coleta pegou a trava. Outra coleta rodando: `ColetaEmAndamento` (409), nada começa."""
        comecou = threading.Event()
        antes_de_comecar: list[BaseException] = []

        def rodar() -> None:
            try:
                self.coleta.coletar(ao_comecar=comecou.set)
            except BaseException as e:  # noqa: BLE001 - a thread nunca derruba a app
                if not comecou.is_set():
                    antes_de_comecar.append(e)
                else:
                    # Só o tipo: a mensagem pode trazer termo ou dado do perfil.
                    log.warning("mensageiro: coleta em segundo plano falhou: %s", type(e).__name__)
            finally:
                comecou.set()

        threading.Thread(target=rodar, name="coleta-mensageiro", daemon=True).start()
        comecou.wait(self._espera_inicio_s)
        if antes_de_comecar:
            raise antes_de_comecar[0]
        log.info("mensageiro: coleta iniciada a pedido da pessoa=%s", pessoa_id)

    def estado(self, pessoa_id: int) -> dict:
        ultima = self.coleta.ultima
        if ultima is None:
            return {"rodando": self.coleta.rodando, "ultima": None}
        try:
            da_pessoa = ultima.resultado.da_pessoa(pessoa_id)
            novas = da_pessoa.novas
            com_erro = sum(1 for t in da_pessoa.termos if t.erros)
        except Exception:  # noqa: BLE001 - a coleta desta pessoa deu erro; as outras seguiram
            novas, com_erro = 0, 0
        return {
            "rodando": self.coleta.rodando,
            "ultima": {"terminada_em": _iso(ultima.terminada_em), "novas": novas, "termos_com_erro": com_erro},
        }


# --- O serviço --------------------------------------------------------------------------------------------------


class FerramentasMensageiro:
    def __init__(
        self,
        mensageiro: MensageiroService,
        coleta: ColetaEmSegundoPlano,
        relogio: Callable[[], datetime] = _agora,
    ):
        self.mensageiro = mensageiro
        self.coleta = coleta
        self._relogio = relogio

    def _ctx(self, pessoa_id: int):
        return self.mensageiro.contexto_da_pareada(pessoa_id)

    @staticmethod
    def _vaga_da_pessoa(ctx, url: str | None) -> VagaEncontrada:
        vaga = ctx.encontradas.obter(_url(url))
        if vaga is None:
            raise NaoEncontrado("Vaga não encontrada")
        return vaga

    @staticmethod
    def _candidaturas_por_url(ctx) -> dict[str, CandidaturaComVaga]:
        return {c.vaga_url: c for c in ctx.candidaturas.listar()}

    # --- Vagas ----------------------------------------------------------------------------------------------------

    def vagas(
        self,
        pessoa_id: int,
        busca: str | None,
        so_novas: bool,
        faixa: str | None,
        salvas: bool,
        limite: int,
        deslocamento: int,
    ) -> dict:
        """A lista da tela: `historico.pagina` (filtro do perfil, ordem da tela, faixa da IA) ou, com `salvas`, a
        aba "Salvas" (`historico.salvas`, que ignora novas e faixa, como a tela)."""
        ctx = self._ctx(pessoa_id)
        busca = (busca or "").strip() or None
        if busca is not None and len(busca) > MAX_TAMANHO_BUSCA:
            raise DadoInvalido(f"busca tem no máximo {MAX_TAMANHO_BUSCA} caracteres")
        if isinstance(limite, bool) or not 1 <= limite <= MAX_VAGAS_POR_LISTA:
            raise DadoInvalido(f"limite tem que estar entre 1 e {MAX_VAGAS_POR_LISTA}")
        faixa_ = validar_faixa_da_lista(faixa)
        notas = ctx.ia.notas_validas()
        if salvas:
            # A aba "Salvas" pagina por cursor na tela; aqui, por deslocamento dentro da primeira leitura.
            fim = deslocamento + limite
            if fim > MAX_LIMITE_VAGAS:
                raise DadoInvalido(f"nas salvas, deslocamento + limite vai até {MAX_LIMITE_VAGAS}")
            lida = ctx.historico.salvas(limite=fim, q=busca)
            vagas = lida.vagas[deslocamento:fim]
        else:
            lida = ctx.historico.pagina(
                somente_novas=so_novas, limite=limite, q=busca, deslocamento=deslocamento, notas=notas, faixa=faixa_
            )
            vagas = lida.vagas
        candidaturas = self._candidaturas_por_url(ctx)
        agora = self._relogio()
        motivos = ctx.ia.motivos(v.url for v in vagas if v.url in notas)
        return {
            "total": lida.total,
            "vagas": [vaga_resumo(v, notas, candidaturas, agora, motivos) for v in vagas],
        }

    def detalhe(self, pessoa_id: int, url: str | None) -> dict:
        """O detalhe como a tela abre: `DetalheService.carregar` (busca no provider o que ainda faltar)."""
        ctx = self._ctx(pessoa_id)
        aberta = ctx.detalhe.carregar(_url(url))
        if aberta is None:
            raise NaoEncontrado("Vaga não encontrada")
        vaga = aberta.vaga
        notas = ctx.ia.notas_validas()
        motivos = ctx.ia.motivos([vaga.url]) if vaga.url in notas else {}
        corpo = vaga_resumo(vaga, notas, self._candidaturas_por_url(ctx), self._relogio(), motivos)
        corpo["expirada"] = aberta.expirada
        corpo.update(
            descricao=vaga.descricao[:MAX_DESCRICAO] if vaga.descricao else None,
            requisitos=requisitos_para_json(vaga.requisitos),
            salario=salario_para_json(vaga.salario),
            beneficios=list(vaga.beneficios),
            subtitulo=vaga.subtitulo,
        )
        return corpo

    def ia_da_vaga(self, pessoa_id: int, url: str | None) -> dict:
        """O painel da IA da tela: o último pedido de cada tipo (`ia.ultimos`) e o rótulo da pessoa."""
        ctx = self._ctx(pessoa_id)
        vaga = self._vaga_da_pessoa(ctx, url)
        ultimos = ctx.ia.ultimos(vaga.url)
        compat, curriculo = ultimos[TipoPedidoIA.COMPATIBILIDADE.value], ultimos[TipoPedidoIA.CURRICULO.value]
        rotulo = ctx.ia.rotulo(vaga.url)
        return {
            "compatibilidade": None if compat is None else {
                "pedido_id": compat.id,
                "estado": compat.estado.value,
                "nota": compat.nota,
                "faixa": compat.faixa.value if compat.faixa is not None else None,
                "resultado": _resultado_compatibilidade(compat),
                "erro": compat.erro,
            },
            "curriculo": None if curriculo is None else {
                "pedido_id": curriculo.id,
                "estado": curriculo.estado.value,
                "curriculo_id": curriculo.curriculo_id,
                "erro": curriculo.erro,
            },
            "rotulo": rotulo.value if rotulo is not None else None,
        }

    def salvar(self, pessoa_id: int, url: str, salvar: bool) -> None:
        ctx = self._ctx(pessoa_id)
        if not ctx.encontradas.marcar_salva(_url(url), salvar):
            raise NaoEncontrado("Vaga não encontrada")

    def marcar_vistas(self, pessoa_id: int, urls: list[str]) -> int:
        """Como `POST /vagas/vistas`: URL que não é da pessoa não conta (nem muda a de outra)."""
        return self._ctx(pessoa_id).encontradas.marcar_vistas(urls)

    def encerrar(self, pessoa_id: int, url: str) -> None:
        """O botão "Encerrada" da tela (`marcar_expirada`): não tem volta."""
        ctx = self._ctx(pessoa_id)
        if not ctx.encontradas.marcar_expirada(_url(url)):
            raise NaoEncontrado("Vaga não encontrada")

    def rotular(self, pessoa_id: int, url: str, faixa: str | None) -> str | None:
        ctx = self._ctx(pessoa_id)
        vaga = self._vaga_da_pessoa(ctx, url)
        gravada = ctx.ia.rotular(vaga.url, faixa)
        return gravada.value if gravada is not None else None

    def pedir_ia(self, pessoa_id: int, url: str, tipo: str) -> dict:
        """`ia.pedir`, como o botão da tela: sem base, tipo estranho ou sem descrição é DadoInvalido (422)."""
        ctx = self._ctx(pessoa_id)
        vaga = self._vaga_da_pessoa(ctx, url)
        pedido, criado = ctx.ia.pedir(vaga.url, tipo)
        return {"pedido_id": pedido.id, "estado": pedido.estado.value, "criado": criado}

    def pedido(self, pessoa_id: int, id: int) -> dict:
        ctx = self._ctx(pessoa_id)
        pedido = ctx.ia.obter(id) if pedido_possivel(id) else None
        if pedido is None:
            raise NaoEncontrado("Pedido não encontrado")
        return pedido_json(pedido)

    def curriculo_do_pedido(self, pessoa_id: int, id: int) -> Curriculo:
        """O adaptado de um pedido de currículo pronto da pessoa (o mesmo do download da tela)."""
        _, adaptado = self._ctx(pessoa_id).ia.adaptado_do_pedido(id)
        if adaptado is None:
            raise NaoEncontrado("Currículo não encontrado")
        return adaptado

    # --- IA em lote -----------------------------------------------------------------------------------------------

    @staticmethod
    def _lote(ctx) -> dict:
        avaliadas, na_fila, sem_nota = ctx.ia.progresso_lote(ctx.historico.visiveis())
        return {
            "pausado": ctx.ia.lote_pausado(),
            "restante_hoje": ctx.ia.restante_lote(),
            "avaliadas": avaliadas,
            "na_fila": na_fila,
            "sem_nota": sem_nota,
        }

    def lote(self, pessoa_id: int) -> dict:
        return self._lote(self._ctx(pessoa_id))

    def pausar_lote(self, pessoa_id: int) -> dict:
        ctx = self._ctx(pessoa_id)
        removidos = ctx.ia.pausar_lote()
        log.info("mensageiro: pessoa=%s pausou o lote da IA (removidos=%s)", pessoa_id, removidos)
        return self._lote(ctx)

    def retomar_lote(self, pessoa_id: int) -> dict:
        ctx = self._ctx(pessoa_id)
        criados = ctx.ia.retomar_lote(ctx.historico.visiveis())
        log.info("mensageiro: pessoa=%s retomou o lote da IA (criados=%s)", pessoa_id, criados)
        return self._lote(ctx)

    # --- Coleta ---------------------------------------------------------------------------------------------------

    def coletar(self, pessoa_id: int) -> None:
        self._ctx(pessoa_id)
        self.coleta.iniciar(pessoa_id)

    def estado_da_coleta(self, pessoa_id: int) -> dict:
        self._ctx(pessoa_id)
        return self.coleta.estado(pessoa_id)

    # --- Candidaturas ---------------------------------------------------------------------------------------------

    def candidaturas(self, pessoa_id: int, status: str | None) -> list[dict]:
        ctx = self._ctx(pessoa_id)
        filtro = validar_status(status) if status else None
        return [candidatura_json(c) for c in ctx.candidaturas.listar() if filtro is None or c.status == filtro]

    def candidaturas_paradas(self, pessoa_id: int, dias: int = DIAS_PARADA_PADRAO) -> list[dict]:
        """Candidaturas ainda esperando resposta (`STATUS_QUE_PARAM`) sem mudança há `dias` ou mais, menos as que já
        têm um timer `candidatura_parada` ativo (o "não lembrar de novo antes de X" do bot). Da mais antiga
        (`atualizada_em`) para a mais nova."""
        if isinstance(dias, bool) or not isinstance(dias, int) or not 1 <= dias <= MAX_DIAS_PARADA:
            raise DadoInvalido(f"dias tem que estar entre 1 e {MAX_DIAS_PARADA}")
        ctx = self._ctx(pessoa_id)
        # Só id inteiro conta (`True` seria a candidatura 1): o vagas-svc guarda `dados` sem interpretar.
        adiadas = {
            id
            for t in self.mensageiro.timers(pessoa_id, TipoTimer.CANDIDATURA_PARADA)
            if isinstance(id := t.dados.get("candidatura_id"), int) and not isinstance(id, bool)
        }
        corte = self._relogio() - timedelta(days=dias)
        paradas = [
            c
            for c in ctx.candidaturas.listar()
            if c.status in STATUS_QUE_PARAM and c.atualizada_em <= corte and c.id not in adiadas
        ]
        return [candidatura_json(c) for c in sorted(paradas, key=lambda c: (c.atualizada_em, c.id))]

    def marcar_aplicada(self, pessoa_id: int, url: str) -> dict:
        ctx = self._ctx(pessoa_id)
        vaga = self._vaga_da_pessoa(ctx, url)
        if ctx.candidaturas.obter_por_url(vaga.url) is not None:
            raise JaExiste("Candidatura já existe")
        candidatura, criada = ctx.candidaturas.marcar_aplicada(vaga.url)
        if not criada:  # outra requisição criou entre a leitura e a gravação
            raise JaExiste("Candidatura já existe")
        return candidatura_json(candidatura)

    def mudar_status(self, pessoa_id: int, id: int, status: StatusCandidatura | str) -> dict:
        ctx = self._ctx(pessoa_id)
        candidatura = ctx.candidaturas.mudar_status(id, status) if candidatura_possivel(id) else None
        if candidatura is None:
            raise NaoEncontrado("Candidatura não encontrada")
        return candidatura_json(candidatura)

    def desfazer_candidatura(self, pessoa_id: int, id: int) -> None:
        ctx = self._ctx(pessoa_id)
        if not (candidatura_possivel(id) and ctx.candidaturas.desfazer(id)):
            raise NaoEncontrado("Candidatura não encontrada")

    # --- Perfil ---------------------------------------------------------------------------------------------------

    def perfil(self, pessoa_id: int) -> Perfil | None:
        return self._ctx(pessoa_id).perfis.obter()

    def mudar_perfil(
        self,
        pessoa_id: int,
        adicionar: Mapping[str, list[str]],
        remover: Mapping[str, list[str]],
        definir: Mapping[str, object],
        simular: bool,
    ) -> tuple[Perfil | None, Perfil, bool]:
        """Lê, aplica e valida (`validar_perfil`, a mesma do `PUT /perfil`). `simular` só mostra o antes e o
        depois (a prévia que o bot pede para a pessoa confirmar); sem ele grava sob a trava da pessoa
        (`PerfilBuscaRepository.atualizar`), relendo o perfil dentro dela: uma mudança feita na tela entre a
        prévia e a confirmação não se perde. Devolve (antes, depois, salvo)."""
        ctx = self._ctx(pessoa_id)

        def mudar(atual: Perfil | None) -> Perfil:
            return validar_perfil(aplicar_mudancas(atual, adicionar, remover, definir))

        if simular:
            antes = ctx.perfis.obter()
            depois = mudar(antes)
        else:
            antes, depois = ctx.perfis.atualizar(mudar)
            log.info("mensageiro: pessoa=%s mudou o perfil", pessoa_id)
        return antes, depois, not simular

    # --- Currículos -----------------------------------------------------------------------------------------------

    def curriculos(self, pessoa_id: int) -> dict:
        """Só os metadados (sem `conteudo_md`). `pedido_id` é o último pedido de currículo da vaga, se foi ele
        que gerou este adaptado."""
        ctx = self._ctx(pessoa_id)
        base = ctx.curriculos.obter_base()
        adaptados = ctx.curriculos.listar_adaptados()
        ultimo_pedido: dict[str, PedidoIA | None] = {}
        lista = []
        for c in adaptados:
            if c.vaga_url not in ultimo_pedido:
                ultimo_pedido[c.vaga_url] = ctx.pedidos_ia.ultimo(c.vaga_url, TipoPedidoIA.CURRICULO) if c.vaga_url else None
            pedido = ultimo_pedido[c.vaga_url]
            lista.append(
                {
                    "id": c.id,
                    "titulo": c.titulo,
                    "vaga_url": c.vaga_url,
                    "criado_em": _iso(c.criado_em),
                    "pedido_id": pedido.id if pedido is not None and pedido.curriculo_id == c.id else None,
                }
            )
        return {
            "base": None if base is None else {"id": base.id, "titulo": base.titulo, "criado_em": _iso(base.criado_em)},
            "adaptados": lista,
        }


def _resultado_compatibilidade(p: PedidoIA) -> dict | None:
    r = p.resultado
    if not isinstance(r, dict):
        return None
    return {chave: r.get(chave) for chave in ("atende", "falta", "eliminatorios", "resumo")}

