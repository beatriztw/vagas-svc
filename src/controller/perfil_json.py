"""O perfil como sai e entra pela API JSON (`GET/PUT /perfil` e o mensageiro do Telegram)."""

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from src.model.perfil import Perfil
from src.model.vaga import Modalidade, Nivel
from src.repository.base import MAX_PUBLICADA_DESDE_DIAS, MAX_SALARIO_MINIMO


class PerfilJson(BaseModel):
    model_config = ConfigDict(extra="forbid")

    termos: list[str] = []
    excluir: list[str] = []
    modalidades: list[Modalidade] = []
    localidades: list[str] = []
    plataformas: list[str] = []
    niveis: list[Nivel] = []
    skills: list[str] = []
    publicada_desde_dias: int | None = Field(default=None, gt=0, le=MAX_PUBLICADA_DESDE_DIAS)
    ocultar_candidatadas: bool = True
    salario_minimo: int | None = Field(default=None, gt=0, le=MAX_SALARIO_MINIMO)
    salario_minimo_usd: StrictInt | None = Field(default=None, gt=0, le=MAX_SALARIO_MINIMO)

    @classmethod
    def de(cls, perfil: Perfil) -> "PerfilJson":
        return cls(**vars(perfil))

    def para_perfil(self) -> Perfil:
        return Perfil(**self.model_dump())
