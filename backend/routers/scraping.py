"""
Rotas da API REST para consulta e gerenciamento das disciplinas,
professores e turmas do SIGAA UnB.
"""

import math
import logging
import re
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.database.database import get_db, SessionLocal
from backend.database.models import Departamento, Disciplina, Professor, Turma, ScrapingLog
from backend.schemas.scraping import (
    DepartamentoResponse,
    DisciplinaResponse,
    DisciplinaEquivalente,
    DisciplinaComDepartamento,
    ProfessorResponse,
    ProfessorComDisciplinas,
    TurmaResponse,
    ScrapingRequest,
    ScrapingLogResponse,
    ScrapingStatusResponse,
    EstatisticasResponse,
)
from backend.scraping.sigaa import DEPARTAMENTOS, SigaaScraper
from backend.services.scraping_service import (
    executar_scraping,
    is_scraping_em_andamento,
    sincronizar_departamentos,
)

logger = logging.getLogger(__name__)

router = APIRouter()


# =============================================================================
# BACKGROUND TASK HELPER
# =============================================================================

async def _executar_scraping_background(
    log_id: int,
    nivel: str,
    tipo: int,
    departamento_sigaa_id: Optional[int],
    buscar_professores: bool,
    ano: Optional[str],
    periodo: Optional[str],
):
    """Executa a rotina de scraping em background usando sessão exclusiva no consumidor."""
    try:
        await executar_scraping(
            log_id=log_id,
            nivel=nivel,
            tipo=tipo,
            departamento_sigaa_id=departamento_sigaa_id,
            buscar_professores=buscar_professores,
            ano=ano,
            periodo=periodo,
            session_factory=SessionLocal,
        )
    except Exception as e:
        logger.error(f"Erro na execução da background task de scraping: {e}")


# =============================================================================
# DISCIPLINAS
# =============================================================================

@router.get("/disciplinas", response_model=dict, tags=["Disciplinas"])
def listar_disciplinas(
    page: int = Query(1, ge=1, description="Número da página"),
    per_page: int = Query(50, ge=1, le=200, description="Itens por página"),
    codigo: Optional[str] = Query(None, description="Filtrar por código (busca parcial)"),
    nome: Optional[str] = Query(None, description="Filtrar por nome (busca parcial)"),
    nivel: Optional[str] = Query(None, description="Filtrar por nível de ensino"),
    tipo: Optional[str] = Query(None, description="Filtrar por tipo"),
    departamento_id: Optional[int] = Query(None, description="Filtrar por ID do departamento"),
    professor_nome: Optional[str] = Query(None, description="Filtrar por nome de docente ministrante"),
    db: Session = Depends(get_db),
):
    """
    Lista disciplinas com paginação, filtros e seus respectivos professores associados.
    """
    query = db.query(Disciplina)

    if codigo:
        query = query.filter(Disciplina.codigo.ilike(f"%{codigo}%"))
    if nome:
        query = query.filter(Disciplina.nome.ilike(f"%{nome}%"))
    if nivel:
        query = query.filter(Disciplina.nivel.ilike(f"%{nivel}%"))
    if tipo:
        query = query.filter(Disciplina.tipo.ilike(f"%{tipo}%"))
    if departamento_id:
        query = query.filter(Disciplina.departamento_id == departamento_id)
    if professor_nome:
        query = query.join(Disciplina.professores).filter(Professor.nome.ilike(f"%{professor_nome}%"))

    total = query.distinct().count()
    pages = math.ceil(total / per_page) if total > 0 else 1

    disciplinas = (
        query.distinct()
        .order_by(Disciplina.codigo)
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "items": [DisciplinaResponse.model_validate(d) for d in disciplinas],
    }


async def _enriquecer_disciplina(
    disc: Disciplina,
    buscar_detalhes: bool,
    db: Session,
    scraper: Optional[SigaaScraper],
) -> tuple[DisciplinaComDepartamento, Optional[SigaaScraper]]:
    """Busca detalhes sob demanda no SIGAA (se ainda não consultados) e monta o schema."""
    precisa_detalhes = (
        buscar_detalhes
        and disc.detalhes_consultados_em is None
        and disc.equivalencias is None
        and disc.ementa is None
    )
    if precisa_detalhes:
        if scraper is None:
            scraper = SigaaScraper()
        try:
            detalhes = await scraper.buscar_detalhes_disciplina(
                codigo=disc.codigo,
                nivel=disc.nivel or "G",
            )
            if detalhes:
                disc.pre_requisitos = detalhes.get("pre_requisitos")
                disc.co_requisitos = detalhes.get("co_requisitos")
                disc.equivalencias = detalhes.get("equivalencias")
                disc.ementa = detalhes.get("ementa")

                eq_itens = [
                    eq
                    for eq in detalhes.get("disciplinas_equivalentes", [])
                    if eq.get("nome") and eq.get("codigo")
                ]
                if eq_itens:
                    eq_codigos = [eq["codigo"] for eq in eq_itens]
                    existentes = {
                        d.codigo
                        for d in db.query(Disciplina.codigo)
                        .filter(Disciplina.codigo.in_(eq_codigos))
                        .all()
                    }
                    for eq_item in eq_itens:
                        if eq_item["codigo"] not in existentes:
                            db.add(
                                Disciplina(
                                    codigo=eq_item["codigo"],
                                    nome=eq_item["nome"],
                                    nivel=disc.nivel,
                                )
                            )
                            existentes.add(eq_item["codigo"])

            # Registra a consulta mesmo quando os campos legitimamente não existem
            disc.detalhes_consultados_em = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()
            db.refresh(disc)
        except Exception as e:
            db.rollback()
            logger.warning(f"Não foi possível obter detalhes de {disc.codigo} no SIGAA: {e}")

    item_resp = DisciplinaComDepartamento.model_validate(disc)
    eq_list = []
    if disc.equivalencias:
        codigos_eq = list(
            dict.fromkeys(
                c
                for c in re.findall(r"\b[A-Z]{2,6}\d{3,6}\b", disc.equivalencias)
                if c != disc.codigo
            )
        )
        if codigos_eq:
            nomes_por_cod = {
                row.codigo: row.nome
                for row in db.query(Disciplina.codigo, Disciplina.nome)
                .filter(Disciplina.codigo.in_(codigos_eq))
                .all()
            }
            for cod_eq in codigos_eq:
                eq_list.append(
                    DisciplinaEquivalente(
                        codigo=cod_eq,
                        nome=nomes_por_cod.get(cod_eq),
                    )
                )

    item_resp.disciplinas_equivalentes = eq_list
    return item_resp, scraper


@router.get("/disciplinas/codigo/{codigo}", response_model=list[DisciplinaComDepartamento], tags=["Disciplinas"])
async def buscar_por_codigo(
    codigo: str,
    buscar_detalhes: bool = Query(
        True,
        description="Se True, busca equivalências e ementa no SIGAA caso ainda não estejam no banco",
    ),
    db: Session = Depends(get_db),
):
    """
    Busca disciplinas pelo código (exato ou parcial) trazendo:
    - Departamento
    - Turmas (com horários, vagas e locais)
    - Professores
    - Ementa
    - Pré-requisitos e Co-requisitos
    - Expressão de equivalências e lista das disciplinas equivalentes
    """
    disciplinas = (
        db.query(Disciplina)
        .filter(Disciplina.codigo.ilike(f"%{codigo}%"))
        .order_by(Disciplina.codigo)
        .all()
    )
    if not disciplinas:
        raise HTTPException(status_code=404, detail="Nenhuma disciplina encontrada com esse código")

    scraper = None
    respostas = []

    try:
        for disc in disciplinas:
            item_resp, scraper = await _enriquecer_disciplina(
                disc, buscar_detalhes, db, scraper
            )
            respostas.append(item_resp)
    finally:
        if scraper:
            await scraper.close()

    return respostas


@router.get("/disciplinas/{disciplina_id}", response_model=DisciplinaComDepartamento, tags=["Disciplinas"])
async def obter_disciplina_por_id(
    disciplina_id: int,
    buscar_detalhes: bool = Query(
        True,
        description="Se True, busca equivalências e ementa no SIGAA caso ainda não estejam no banco",
    ),
    db: Session = Depends(get_db),
):
    """Busca detalhes de uma disciplina pelo seu ID interno, incluindo equivalências e ementa."""
    disciplina = db.query(Disciplina).filter_by(id=disciplina_id).first()
    if not disciplina:
        raise HTTPException(status_code=404, detail="Disciplina não encontrada")

    scraper = None
    try:
        item_resp, scraper = await _enriquecer_disciplina(
            disciplina, buscar_detalhes, db, scraper
        )
    finally:
        if scraper:
            await scraper.close()

    return item_resp


# =============================================================================
# PROFESSORES
# =============================================================================

@router.get("/professores", response_model=dict, tags=["Professores"])
def listar_professores(
    page: int = Query(1, ge=1, description="Número da página"),
    per_page: int = Query(50, ge=1, le=200, description="Itens por página"),
    nome: Optional[str] = Query(None, description="Filtrar por nome do docente (busca parcial)"),
    departamento_id: Optional[int] = Query(None, description="Filtrar por ID do departamento"),
    db: Session = Depends(get_db),
):
    """
    Lista professores cadastrados com paginação e filtros.
    """
    query = db.query(Professor)

    if nome:
        query = query.filter(Professor.nome.ilike(f"%{nome}%"))
    if departamento_id:
        query = query.filter(Professor.departamento_id == departamento_id)

    total = query.count()
    pages = math.ceil(total / per_page) if total > 0 else 1

    professores = (
        query.order_by(Professor.nome)
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "items": [ProfessorResponse.model_validate(p) for p in professores],
    }


@router.get("/professores/{professor_id}", response_model=ProfessorComDisciplinas, tags=["Professores"])
def obter_professor_por_id(professor_id: int, db: Session = Depends(get_db)):
    """Retorna detalhes do professor e a lista de disciplinas que ele ministra."""
    professor = db.query(Professor).filter_by(id=professor_id).first()
    if not professor:
        raise HTTPException(status_code=404, detail="Professor não encontrado")
    return professor


@router.get("/professores/{professor_id}/disciplinas", response_model=list[DisciplinaResponse], tags=["Professores"])
def listar_disciplinas_do_professor(professor_id: int, db: Session = Depends(get_db)):
    """Retorna todas as disciplinas ministradas por um professor específico."""
    professor = db.query(Professor).filter_by(id=professor_id).first()
    if not professor:
        raise HTTPException(status_code=404, detail="Professor não encontrado")
    return [DisciplinaResponse.model_validate(d) for d in professor.disciplinas]


# =============================================================================
# DEPARTAMENTOS
# =============================================================================

@router.get("/departamentos", response_model=list[DepartamentoResponse], tags=["Departamentos"])
def listar_departamentos(db: Session = Depends(get_db)):
    """Lista todos os departamentos/unidades acadêmicas cadastrados."""
    return db.query(Departamento).order_by(Departamento.nome).all()


@router.get("/departamentos/{depto_id}/disciplinas", response_model=dict, tags=["Departamentos"])
def disciplinas_por_departamento(
    depto_id: int,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Lista todas as disciplinas de um departamento específico com seus professores."""
    departamento = db.query(Departamento).filter_by(id=depto_id).first()
    if not departamento:
        raise HTTPException(status_code=404, detail="Departamento não encontrado")

    query = db.query(Disciplina).filter_by(departamento_id=depto_id)
    total = query.count()
    pages = math.ceil(total / per_page) if total > 0 else 1

    disciplinas = (
        query.order_by(Disciplina.codigo)
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return {
        "departamento": DepartamentoResponse.model_validate(departamento),
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "items": [DisciplinaResponse.model_validate(d) for d in disciplinas],
    }


@router.get("/departamentos/{depto_id}/professores", response_model=dict, tags=["Departamentos"])
def professores_por_departamento(
    depto_id: int,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Lista todos os professores de um departamento específico."""
    departamento = db.query(Departamento).filter_by(id=depto_id).first()
    if not departamento:
        raise HTTPException(status_code=404, detail="Departamento não encontrado")

    query = db.query(Professor).filter_by(departamento_id=depto_id)
    total = query.count()
    pages = math.ceil(total / per_page) if total > 0 else 1

    professores = (
        query.order_by(Professor.nome)
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return {
        "departamento": DepartamentoResponse.model_validate(departamento),
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "items": [ProfessorResponse.model_validate(p) for p in professores],
    }


@router.post("/departamentos/sincronizar", tags=["Departamentos"])
def sync_departamentos(db: Session = Depends(get_db)):
    """Sincroniza a lista de departamentos do SIGAA no banco de dados."""
    count = sincronizar_departamentos(db)
    return {"message": f"{count} departamentos sincronizados", "total": count}


# =============================================================================
# SCRAPING & ESTATÍSTICAS
# =============================================================================

@router.post("/scraping/iniciar", response_model=ScrapingStatusResponse, tags=["Scraping"])
async def iniciar_scraping(
    background_tasks: BackgroundTasks,
    request: ScrapingRequest = ScrapingRequest(),
    db: Session = Depends(get_db),
):
    """
    Inicia o processo de scraping no SIGAA em segundo plano (Background Task).

    Parâmetros:
    - **nivel**: G (Graduação), S (Stricto Sensu), L (Lato Sensu), etc.
    - **departamento_sigaa_id**: ID SIGAA do departamento (ex: 673 para FGA, 508 para CIC, ou null para todos)
    - **tipo**: 2 para Disciplina
    - **buscar_professores**: Se True, também extrai turmas e professores
    - **ano**: Ano letivo (ex: '2026')
    - **periodo**: Período letivo (ex: '2')
    """
    if is_scraping_em_andamento(db):
        raise HTTPException(
            status_code=409,
            detail="Já existe uma sincronização de scraping em andamento.",
        )

    total_deptos = (
        1 if request.departamento_sigaa_id is not None else len(DEPARTAMENTOS)
    )
    log = ScrapingLog(
        departamento_sigaa_id=request.departamento_sigaa_id,
        nivel=request.nivel,
        status="RUNNING",
        departamentos_esperados=total_deptos,
        mensagem="Scraping enfileirado para execução em segundo plano",
    )
    db.add(log)
    db.commit()
    db.refresh(log)

    background_tasks.add_task(
        _executar_scraping_background,
        log_id=log.id,
        nivel=request.nivel,
        tipo=request.tipo or 2,
        departamento_sigaa_id=request.departamento_sigaa_id,
        buscar_professores=request.buscar_professores,
        ano=request.ano,
        periodo=request.periodo,
    )

    return {
        "status": "RUNNING",
        "message": "Scraping iniciado em segundo plano com sucesso",
        "log": ScrapingLogResponse.model_validate(log),
    }


@router.get("/scraping/logs", response_model=list[ScrapingLogResponse], tags=["Scraping"])
def listar_logs_scraping(
    limit: int = Query(20, ge=1, le=100, description="Quantidade de logs"),
    db: Session = Depends(get_db),
):
    """Lista o histórico das execuções de scraping."""
    return (
        db.query(ScrapingLog)
        .order_by(ScrapingLog.id.desc())
        .limit(limit)
        .all()
    )


@router.get("/scraping/status/{log_id}", response_model=ScrapingLogResponse, tags=["Scraping"])
def obter_status_log(log_id: int, db: Session = Depends(get_db)):
    """Obtém o status de uma execução específica de scraping pelo ID do log."""
    log = db.query(ScrapingLog).filter_by(id=log_id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Log de scraping não encontrado")
    return log


@router.get("/estatisticas", response_model=EstatisticasResponse, tags=["Estatísticas"])
def obter_estatisticas(db: Session = Depends(get_db)):
    """Retorna estatísticas gerais do banco de dados (disciplinas, departamentos, professores, turmas)."""
    total_disciplinas = db.query(func.count(Disciplina.id)).scalar() or 0
    total_departamentos = db.query(func.count(Departamento.id)).scalar() or 0
    total_professores = db.query(func.count(Professor.id)).scalar() or 0
    total_turmas = db.query(func.count(Turma.id)).scalar() or 0

    niveis_query = (
        db.query(Disciplina.nivel, func.count(Disciplina.id))
        .group_by(Disciplina.nivel)
        .all()
    )
    disciplinas_por_nivel = {nivel: count for nivel, count in niveis_query if nivel}

    ultimo_log = (
        db.query(ScrapingLog)
        .order_by(ScrapingLog.id.desc())
        .first()
    )

    return {
        "total_disciplinas": total_disciplinas,
        "total_departamentos": total_departamentos,
        "total_professores": total_professores,
        "total_turmas": total_turmas,
        "disciplinas_por_nivel": disciplinas_por_nivel,
        "ultimo_scraping": ScrapingLogResponse.model_validate(ultimo_log) if ultimo_log else None,
    }
