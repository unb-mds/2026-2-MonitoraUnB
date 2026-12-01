"""
Schemas da API de consulta e sincronização dos dados do SIGAA.
"""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator


def _none_to_zero(value: int | None) -> int:
    return 0 if value is None else value


ZeroInt = Annotated[int, BeforeValidator(_none_to_zero)]


class SchemaORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class DepartamentoResponse(SchemaORM):
    id: int
    sigaa_id: int
    nome: str
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ProfessorResponse(SchemaORM):
    id: int
    nome: str
    departamento_id: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class TurmaResponse(SchemaORM):
    id: int
    codigo: str
    ano_periodo: str
    horario: str | None = None
    local: str | None = None
    vagas_ofertadas: int | None = None
    vagas_ocupadas: int | None = None
    disciplina_id: int
    professores: list[ProfessorResponse] = Field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None


class DisciplinaEquivalente(BaseModel):
    codigo: str
    nome: str | None = None


class DisciplinaResumo(BaseModel):
    codigo: str
    nome: str
    tipo: str | None = None
    nivel: str | None = None
    carga_horaria: int | None = None


class DisciplinaResponse(SchemaORM):
    id: int
    codigo: str
    nome: str
    tipo: str | None = None
    nivel: str | None = None
    carga_horaria: int | None = None
    departamento_id: int | None = None
    pre_requisitos: str | None = None
    co_requisitos: str | None = None
    equivalencias: str | None = None
    ementa: str | None = None
    detalhes_consultados_em: datetime | None = None
    professores: list[ProfessorResponse] = Field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None


class DisciplinaComDepartamento(DisciplinaResponse):
    departamento: DepartamentoResponse | None = None
    turmas: list[TurmaResponse] = Field(default_factory=list)
    disciplinas_equivalentes: list[DisciplinaEquivalente] = Field(
        default_factory=list,
    )


class ProfessorComDisciplinas(ProfessorResponse):
    departamento: DepartamentoResponse | None = None
    disciplinas: list[DisciplinaResumo] = Field(default_factory=list)


class ScrapingRequest(BaseModel):
    nivel: str = Field(
        default="G",
        description="G=Graduação, S=Stricto Sensu, L=Lato Sensu, F=Formação Complementar",
    )
    departamento_sigaa_id: int | None = Field(
        default=None,
        description="ID SIGAA do departamento; null solicita todos.",
    )
    tipo: int | None = Field(
        default=2,
        description="2=DISCIPLINA, 1=ATIVIDADE, 4=BLOCO, 3=MÓDULO",
    )
    buscar_professores: bool = True
    ano: str | None = Field(default=None, pattern=r"^\d{4}$")
    periodo: str | None = Field(default=None, pattern=r"^[12]$")

    @model_validator(mode="after")
    def validar_ano_e_periodo_em_conjunto(self):
        if (self.ano is None) != (self.periodo is None):
            raise ValueError(
                "Informe ano e período juntos ou deixe ambos vazios "
                "para buscar o próximo semestre."
            )
        return self


class ScrapingLogResponse(SchemaORM):
    id: int
    departamento_sigaa_id: int | None = None
    nivel: str | None = None
    status: str
    disciplinas_encontradas: ZeroInt = 0
    disciplinas_novas: ZeroInt = 0
    disciplinas_atualizadas: ZeroInt = 0
    professores_encontrados: ZeroInt = 0
    turmas_encontradas: ZeroInt = 0
    departamentos_esperados: ZeroInt = 0
    departamentos_concluidos: ZeroInt = 0
    departamentos_com_erro: ZeroInt = 0
    requisicoes_http: ZeroInt = 0
    tentativas_retry: ZeroInt = 0
    duracao_total_s: float | None = None
    tempo_http_s: float | None = None
    tempo_parsing_s: float | None = None
    tempo_persistencia_s: float | None = None
    detalhes_execucao: str | None = None
    mensagem: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class ScrapingStatusResponse(BaseModel):
    status: str
    message: str
    log: ScrapingLogResponse | None = None


class EstatisticasResponse(BaseModel):
    total_disciplinas: int
    total_departamentos: int
    total_professores: int
    total_turmas: int
    disciplinas_por_nivel: dict[str, int]
    ultimo_scraping: ScrapingLogResponse | None = None
