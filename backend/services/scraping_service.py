"""
Organiza o scraping do SIGAA e armazena  no banco.
"""

import asyncio
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from backend.config import get_settings
from backend.database.database import SessionLocal
from backend.database.models import (
    Departamento,
    Disciplina,
    Professor,
    ScrapingLog,
    Turma,
)
from backend.scraping.sigaa import (
    DEPARTAMENTOS,
    NIVEIS,
    AsyncRateLimiter,
    SigaaRateLimitError,
    SigaaScraper,
)

logger = logging.getLogger(__name__)
settings = get_settings()

# Identificadores para advisory lock exclusivo no PostgreSQL (2 int32)
_PG_SCRAPING_LOCK_CLASS_ID = 2026
_PG_SCRAPING_LOCK_OBJ_ID = 201

_local_lock_mutex = threading.Lock()
_local_scraping_active = False


class ScrapingEmAndamentoError(RuntimeError):
    """Já existe uma execução de scraping ativa sobre o banco de dados."""


@dataclass
class DepartamentoColetaResult:
    """Resultado puro (sem objetos ORM) da coleta HTTP de um departamento."""

    depto_id: int
    disciplinas: Optional[list[dict[str, Any]]] = None
    disc_turmas: Optional[list[dict[str, Any]]] = None
    componentes_erro: Optional[str] = None
    turmas_erro: Optional[str] = None
    fatal_rate_limit: bool = False
    http_time_s: float = 0.0
    parse_time_s: float = 0.0
    duracao_coleta_s: float = 0.0
    requests_count: int = 0
    retries_count: int = 0
    etapas_erros: list[str] = field(default_factory=list)


def _utc_now() -> datetime:
    """Retorna timestamp UTC naive compatível com as colunas DateTime do banco."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _chunked(items: list[Any], size: int = 500):
    """Divide uma lista em blocos de tamanho limitado para cláusulas IN."""
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def is_scraping_em_andamento(db: Session) -> bool:
    """Verifica se há sincronização de scraping ativa neste processo ou no PostgreSQL."""
    with _local_lock_mutex:
        if _local_scraping_active:
            return True

    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        try:
            row = db.execute(
                text(
                    "SELECT EXISTS ("
                    "  SELECT 1 FROM pg_locks "
                    "  WHERE locktype = 'advisory' "
                    "    AND classid = :cid "
                    "    AND objid = :oid "
                    "    AND granted = true"
                    ")"
                ),
                {"cid": _PG_SCRAPING_LOCK_CLASS_ID, "oid": _PG_SCRAPING_LOCK_OBJ_ID},
            ).scalar()
            return bool(row)
        except SQLAlchemyError:
            return False
    return False


def _adquirir_lock_scraping(bind: Any) -> Optional[Any]:
    """
    Adquire exclusão mútua global para scraping.
    No PostgreSQL usa uma conexão dedicada com pg_try_advisory_lock para
    que commits da Session não devolvam o backend ao pool prematuramente.
    """
    global _local_scraping_active

    with _local_lock_mutex:
        if _local_scraping_active:
            raise ScrapingEmAndamentoError(
                "Já existe uma sincronização de scraping em andamento."
            )
        _local_scraping_active = True

    lock_conn = None
    try:
        if bind is not None and bind.dialect.name == "postgresql":
            lock_conn = bind.connect()
            acquired = lock_conn.execute(
                text("SELECT pg_try_advisory_lock(:cid, :oid)"),
                {"cid": _PG_SCRAPING_LOCK_CLASS_ID, "oid": _PG_SCRAPING_LOCK_OBJ_ID},
            ).scalar()
            if not acquired:
                lock_conn.close()
                raise ScrapingEmAndamentoError(
                    "Já existe outra sincronização de scraping em andamento no PostgreSQL."
                )
        return lock_conn
    except Exception:
        with _local_lock_mutex:
            _local_scraping_active = False
        raise


def _liberar_lock_scraping(lock_conn: Optional[Any]) -> None:
    """Libera o lock global de scraping no PostgreSQL e no processo atual."""
    global _local_scraping_active

    try:
        if lock_conn is not None:
            try:
                lock_conn.execute(
                    text("SELECT pg_advisory_unlock(:cid, :oid)"),
                    {"cid": _PG_SCRAPING_LOCK_CLASS_ID, "oid": _PG_SCRAPING_LOCK_OBJ_ID},
                )
                lock_conn.commit()
            except Exception as exc:
                logger.warning(f"Falha ao liberar advisory lock do PostgreSQL: {exc}")
            finally:
                try:
                    lock_conn.close()
                except Exception:
                    pass
    finally:
        with _local_lock_mutex:
            _local_scraping_active = False


def sincronizar_departamentos(db: Session) -> int:
    """Sincroniza a lista de departamentos do SIGAA no banco de dados em lote."""
    existentes = {
        dep.sigaa_id: dep
        for dep in db.query(Departamento)
        .filter(Departamento.sigaa_id.in_(list(DEPARTAMENTOS.keys())))
        .all()
    }
    count = 0
    for sigaa_id, nome in DEPARTAMENTOS.items():
        existing = existentes.get(sigaa_id)
        if existing:
            if existing.nome != nome:
                existing.nome = nome
                count += 1
        else:
            db.add(Departamento(sigaa_id=sigaa_id, nome=nome))
            count += 1

    db.commit()
    logger.info(f"Departamentos sincronizados: {count} novos/atualizados")
    return count


def _salvar_disciplinas_lote(
    db: Session,
    disciplinas: list[dict],
    departamento: Optional[Departamento],
) -> tuple[int, int]:
    """
    Salva ou atualiza disciplinas de um lote usando pré-carregamento em memória (O(1)).
    Retorna (total_novas, total_atualizadas).
    """
    if not disciplinas:
        return (0, 0)

    codigos = list(dict.fromkeys(d["codigo"] for d in disciplinas))
    por_codigo: dict[str, Disciplina] = {}
    for chunk in _chunked(codigos):
        for existing in db.query(Disciplina).filter(Disciplina.codigo.in_(chunk)).all():
            por_codigo[existing.codigo] = existing

    codigos_novos: set[str] = set()
    codigos_atualizados: set[str] = set()
    depto_id = departamento.id if departamento else None

    for disc_data in disciplinas:
        codigo = disc_data["codigo"]
        existing = por_codigo.get(codigo)
        if existing is not None:
            changed = False
            if existing.nome != disc_data["nome"]:
                existing.nome = disc_data["nome"]
                changed = True
            if disc_data.get("tipo") and existing.tipo != disc_data["tipo"]:
                existing.tipo = disc_data["tipo"]
                changed = True
            if (
                disc_data.get("carga_horaria") is not None
                and existing.carga_horaria != disc_data["carga_horaria"]
            ):
                existing.carga_horaria = disc_data["carga_horaria"]
                changed = True
            if depto_id is not None and existing.departamento_id != depto_id:
                existing.departamento_id = depto_id
                changed = True
            if changed and codigo not in codigos_novos:
                codigos_atualizados.add(codigo)
        else:
            nova = Disciplina(
                codigo=codigo,
                nome=disc_data["nome"],
                tipo=disc_data.get("tipo"),
                nivel=disc_data.get("nivel"),
                carga_horaria=disc_data.get("carga_horaria"),
                departamento_id=depto_id,
            )
            db.add(nova)
            por_codigo[codigo] = nova
            codigos_novos.add(codigo)

    db.flush()
    return (len(codigos_novos), len(codigos_atualizados))


def _salvar_disciplina(
    db: Session, disc_data: dict, departamento: Optional[Departamento]
) -> tuple[int, int]:
    """Compatibilidade para inserção/atualização individual via rotina em lote."""
    return _salvar_disciplinas_lote(db, [disc_data], departamento)


def _salvar_professores_e_turmas_lote(
    db: Session,
    disc_turmas: list[dict],
    departamento: Optional[Departamento],
    nivel: str,
) -> tuple[int, int]:
    """
    Salva ou atualiza professores, turmas e seus relacionamentos em lote.
    Usa pré-carregamento e selectinload para evitar consultas N+1.
    Retorna (total_professores_novos, total_turmas_novas).
    """
    if not disc_turmas:
        return (0, 0)

    nivel_str = NIVEIS.get(nivel, nivel)
    depto_id = departamento.id if departamento else None

    codigos_disc = list(dict.fromkeys(item["codigo"] for item in disc_turmas))
    nomes_prof = list(
        dict.fromkeys(
            [p for item in disc_turmas for p in item.get("professores", [])]
            + [
                d
                for item in disc_turmas
                for t in item.get("turmas", [])
                for d in t.get("docentes", [])
            ]
        )
    )

    disc_por_codigo: dict[str, Disciplina] = {}
    disc_profs_map: dict[str, set[Professor]] = {}
    for chunk in _chunked(codigos_disc):
        for disc in (
            db.query(Disciplina)
            .options(selectinload(Disciplina.professores))
            .filter(Disciplina.codigo.in_(chunk))
            .all()
        ):
            disc_por_codigo[disc.codigo] = disc
            disc_profs_map[disc.codigo] = set(disc.professores)

    prof_por_nome: dict[str, Professor] = {}
    for chunk in _chunked(nomes_prof):
        for prof in db.query(Professor).filter(Professor.nome.in_(chunk)).all():
            prof_por_nome[prof.nome] = prof

    # Criar disciplinas e professores ausentes em um único flush
    for item in disc_turmas:
        cod = item["codigo"]
        disc = disc_por_codigo.get(cod)
        if disc is None:
            disc = Disciplina(
                codigo=cod,
                nome=item["nome"],
                tipo="DISCIPLINA",
                nivel=nivel_str,
                departamento_id=depto_id,
            )
            db.add(disc)
            disc_por_codigo[cod] = disc
            disc_profs_map[cod] = set()
        elif depto_id is not None and not disc.departamento_id:
            disc.departamento_id = depto_id

    professores_novos = 0
    for prof_nome in nomes_prof:
        prof = prof_por_nome.get(prof_nome)
        if prof is None:
            prof = Professor(
                nome=prof_nome,
                departamento_id=depto_id,
            )
            db.add(prof)
            prof_por_nome[prof_nome] = prof
            professores_novos += 1
        elif depto_id is not None and not prof.departamento_id:
            prof.departamento_id = depto_id

    db.flush()

    # Pré-carregar turmas existentes para todas as disciplinas do lote
    disc_ids = [d.id for d in disc_por_codigo.values() if d.id is not None]
    anos_periodos = list(
        {
            t["ano_periodo"]
            for item in disc_turmas
            for t in item.get("turmas", [])
        }
    )

    turmas_por_chave: dict[tuple[int, str, str], Turma] = {}
    turma_profs_map: dict[tuple[int, str, str], set[Professor]] = {}
    if disc_ids and anos_periodos:
        for chunk in _chunked(disc_ids):
            for turma in (
                db.query(Turma)
                .options(selectinload(Turma.professores))
                .filter(
                    Turma.disciplina_id.in_(chunk),
                    Turma.ano_periodo.in_(anos_periodos),
                )
                .all()
            ):
                chave = (turma.disciplina_id, turma.codigo, turma.ano_periodo)
                turmas_por_chave[chave] = turma
                turma_profs_map[chave] = set(turma.professores)

    turmas_novas = 0
    for item in disc_turmas:
        cod = item["codigo"]
        disciplina = disc_por_codigo[cod]
        d_profs_set = disc_profs_map[cod]

        for prof_nome in item.get("professores", []):
            prof = prof_por_nome[prof_nome]
            if prof not in d_profs_set:
                disciplina.professores.append(prof)
                d_profs_set.add(prof)

        for t_data in item.get("turmas", []):
            chave = (disciplina.id, t_data["codigo"], t_data["ano_periodo"])
            turma = turmas_por_chave.get(chave)
            if turma is None:
                turma = Turma(
                    disciplina_id=disciplina.id,
                    codigo=t_data["codigo"],
                    ano_periodo=t_data["ano_periodo"],
                    horario=t_data["horario"],
                    local=t_data["local"],
                    vagas_ofertadas=t_data["vagas_ofertadas"],
                    vagas_ocupadas=t_data["vagas_ocupadas"],
                )
                db.add(turma)
                turmas_por_chave[chave] = turma
                turma_profs_map[chave] = set()
                turmas_novas += 1
            else:
                turma.horario = t_data["horario"]
                turma.local = t_data["local"]
                turma.vagas_ofertadas = t_data["vagas_ofertadas"]
                turma.vagas_ocupadas = t_data["vagas_ocupadas"]

            t_profs_set = turma_profs_map[chave]
            for doc_nome in t_data.get("docentes", []):
                doc_obj = prof_por_nome.get(doc_nome)
                if doc_obj is not None and doc_obj not in t_profs_set:
                    turma.professores.append(doc_obj)
                    t_profs_set.add(doc_obj)

    db.flush()
    return (professores_novos, turmas_novas)


def _salvar_professores_e_turmas(
    db: Session,
    disc_turmas: list[dict],
    departamento: Optional[Departamento],
    nivel: str,
) -> tuple[int, int]:
    """Compatibilidade com chamadas diretas usando persistência em lote."""
    return _salvar_professores_e_turmas_lote(db, disc_turmas, departamento, nivel)


async def _coletar_departamento(
    scraper: SigaaScraper,
    depto_id: int,
    nivel: str,
    tipo: int,
    buscar_professores: bool,
    ano: Optional[str],
    periodo: Optional[str],
    delay: float,
) -> DepartamentoColetaResult:
    """Coleta catálogo de componentes e turmas de um departamento usando sessão própria."""
    res = DepartamentoColetaResult(depto_id=depto_id)
    t_inicio = time.perf_counter()
    metrics_inicio = scraper.stats.copy()

    logger.info(
        f"Scraping departamento {depto_id}: {DEPARTAMENTOS.get(depto_id, 'Desconhecido')}"
    )

    try:
        res.disciplinas = await scraper.buscar_componentes(
            nivel=nivel,
            tipo=tipo,
            unidade_id=depto_id,
        )
    except SigaaRateLimitError as exc:
        res.componentes_erro = str(exc)
        res.etapas_erros.append(f"componentes: {exc}")
        if exc.fatal:
            res.fatal_rate_limit = True
        logger.error(f"Rate limit em componentes do departamento {depto_id}: {exc}")
    except Exception as exc:
        res.componentes_erro = str(exc)
        res.etapas_erros.append(f"componentes: {exc}")
        logger.error(f"Erro em componentes do departamento {depto_id}: {exc}")

    if buscar_professores and not res.fatal_rate_limit:
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            res.disc_turmas = await scraper.buscar_turmas(
                nivel=nivel,
                unidade_id=depto_id,
                ano=ano,
                periodo=periodo,
            )
        except SigaaRateLimitError as exc:
            res.turmas_erro = str(exc)
            res.etapas_erros.append(f"turmas: {exc}")
            if exc.fatal:
                res.fatal_rate_limit = True
            logger.error(f"Rate limit em turmas do departamento {depto_id}: {exc}")
        except Exception as exc:
            res.turmas_erro = str(exc)
            res.etapas_erros.append(f"turmas: {exc}")
            logger.error(f"Erro em turmas do departamento {depto_id}: {exc}")

    delta = scraper.stats.delta_since(metrics_inicio)
    res.http_time_s = delta.http_time_s
    res.parse_time_s = delta.parse_time_s
    res.requests_count = delta.requests_count
    res.retries_count = delta.retries_count
    res.duracao_coleta_s = time.perf_counter() - t_inicio
    return res


def _obter_ou_criar_log(
    db: Session,
    log_id: Optional[int],
    departamento_sigaa_id: Optional[int],
    nivel: str,
    total_deptos: int,
) -> ScrapingLog:
    """Carrega ou cria o registro de ScrapingLog em andamento."""
    log = db.query(ScrapingLog).filter_by(id=log_id).first() if log_id else None
    if log is None:
        log = ScrapingLog(
            departamento_sigaa_id=departamento_sigaa_id,
            nivel=NIVEIS.get(nivel, nivel),
            status="RUNNING",
        )
        db.add(log)
    else:
        log.status = "RUNNING"
        log.nivel = NIVEIS.get(nivel, nivel)

    log.departamentos_esperados = total_deptos
    log.departamentos_concluidos = 0
    log.departamentos_com_erro = 0
    log.disciplinas_encontradas = 0
    log.disciplinas_novas = 0
    log.disciplinas_atualizadas = 0
    log.professores_encontrados = 0
    log.turmas_encontradas = 0
    log.requisicoes_http = 0
    log.tentativas_retry = 0
    db.commit()
    db.refresh(log)
    return log


def _persistir_departamento_sync(
    db: Session,
    log_id: int,
    res: DepartamentoColetaResult,
    depto_id_map: dict[int, int],
    nivel: str,
    totais: dict[str, Any],
    telemetria_deptos: list[dict[str, Any]],
) -> None:
    """
    Persiste o resultado de um departamento em uma sessão exclusiva.
    Atualiza os contadores somente após o commit de cada etapa.
    """
    t_db = time.perf_counter()
    depto_pk = depto_id_map.get(res.depto_id)
    depto_ref = (
        Departamento(id=depto_pk, sigaa_id=res.depto_id, nome="")
        if depto_pk is not None
        else None
    )
    erros_depto = list(res.etapas_erros)

    enc_depto = 0
    novas_depto = 0
    at_depto = 0
    profs_depto = 0
    turmas_depto = 0

    if res.disciplinas is not None:
        try:
            novas, atualizadas = _salvar_disciplinas_lote(
                db, res.disciplinas, depto_ref
            )
            db.commit()
            enc_depto = len(res.disciplinas)
            novas_depto = novas
            at_depto = atualizadas
            totais["encontradas"] += enc_depto
            totais["novas"] += novas_depto
            totais["atualizadas"] += at_depto
        except SQLAlchemyError as exc:
            db.rollback()
            erros_depto.append(f"persistencia_componentes: {exc}")
            logger.error(
                f"Erro SQL ao persistir componentes do departamento {res.depto_id}: {exc}"
            )

    if res.disc_turmas is not None:
        try:
            novos_profs, novas_turmas = _salvar_professores_e_turmas_lote(
                db, res.disc_turmas, depto_ref, nivel
            )
            db.commit()
            profs_depto = novos_profs
            turmas_depto = novas_turmas
            totais["professores"] += profs_depto
            totais["turmas"] += turmas_depto
        except SQLAlchemyError as exc:
            db.rollback()
            erros_depto.append(f"persistencia_turmas: {exc}")
            logger.error(
                f"Erro SQL ao persistir turmas do departamento {res.depto_id}: {exc}"
            )

    persist_time_s = time.perf_counter() - t_db
    totais["http_time_s"] += res.http_time_s
    totais["parse_time_s"] += res.parse_time_s
    totais["persist_time_s"] += persist_time_s
    totais["requests"] += res.requests_count
    totais["retries"] += res.retries_count

    if erros_depto:
        totais["deptos_erro"] += 1
        totais["falhas"].append({"departamento_id": res.depto_id, "erros": erros_depto})
    else:
        totais["deptos_ok"] += 1

    telemetria_deptos.append(
        {
            "depto_id": res.depto_id,
            "ok": not bool(erros_depto),
            "disciplinas": enc_depto,
            "turmas_novas": turmas_depto,
            "duracao_coleta_s": round(res.duracao_coleta_s, 3),
            "http_s": round(res.http_time_s, 3),
            "parse_s": round(res.parse_time_s, 3),
            "db_s": round(persist_time_s, 3),
            "requests": res.requests_count,
            "retries": res.retries_count,
            "erros": erros_depto or None,
        }
    )

    log = db.query(ScrapingLog).filter_by(id=log_id).first()
    if log is not None:
        log.disciplinas_encontradas = totais["encontradas"]
        log.disciplinas_novas = totais["novas"]
        log.disciplinas_atualizadas = totais["atualizadas"]
        log.professores_encontrados = totais["professores"]
        log.turmas_encontradas = totais["turmas"]
        log.departamentos_concluidos = totais["deptos_ok"]
        log.departamentos_com_erro = totais["deptos_erro"]
        log.requisicoes_http = totais["requests"]
        log.tentativas_retry = totais["retries"]
        log.tempo_http_s = round(totais["http_time_s"], 3)
        log.tempo_parsing_s = round(totais["parse_time_s"], 3)
        log.tempo_persistencia_s = round(totais["persist_time_s"], 3)
        log.mensagem = (
            f"Em andamento: {totais['deptos_ok'] + totais['deptos_erro']}/"
            f"{log.departamentos_esperados} departamentos processados."
        )
        db.commit()


async def executar_scraping(
    db: Optional[Session] = None,
    log_id: Optional[int] = None,
    nivel: str = "G",
    tipo: int = 2,
    departamento_sigaa_id: Optional[int] = None,
    buscar_professores: bool = True,
    ano: Optional[str] = None,
    periodo: Optional[str] = None,
    *,
    session_factory: Optional[Callable[[], Session]] = None,
    scraper_factory: Optional[Callable[[AsyncRateLimiter], SigaaScraper]] = None,
    concurrency: Optional[int] = None,
    delay: Optional[float] = None,
    max_rps: Optional[float] = None,
) -> ScrapingLog:
    """
    Executa o scraping concorrente por departamentos e persiste em um único consumidor.
    """
    t_global_start = time.perf_counter()

    if session_factory is None and db is None:
        session_factory = SessionLocal

    # Determina bind para o advisory lock distribuído
    lock_bind = db.get_bind() if db is not None else None
    executor: Optional[ThreadPoolExecutor] = None
    persist_session: Optional[Session] = None

    if session_factory is not None:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scraping-persist")

        def _init_persist_session() -> tuple[Session, Any]:
            sess = session_factory()
            return sess, sess.get_bind()

        loop = asyncio.get_running_loop()
        persist_session, lock_bind = await loop.run_in_executor(
            executor, _init_persist_session
        )

    async def _run_db(fn: Callable[[Session], Any]) -> Any:
        if executor is not None and persist_session is not None:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(executor, fn, persist_session)
        assert db is not None
        return fn(db)

    deptos = (
        [departamento_sigaa_id]
        if departamento_sigaa_id is not None
        else list(DEPARTAMENTOS.keys())
    )

    lock_conn = None
    try:
        try:
            lock_conn = _adquirir_lock_scraping(lock_bind)
        except ScrapingEmAndamentoError as exc:
            def _marcar_conflito(sess: Session) -> ScrapingLog:
                log = _obter_ou_criar_log(
                    sess, log_id, departamento_sigaa_id, nivel, len(deptos)
                )
                log.status = "ERROR"
                log.mensagem = str(exc)
                log.finished_at = _utc_now()
                sess.commit()
                sess.refresh(log)
                if executor is not None:
                    sess.expunge(log)
                return log

            return await _run_db(_marcar_conflito)

        # Inicializa log e departamentos no consumidor exclusivo
        def _preparar_inicio(sess: Session) -> tuple[int, dict[int, int]]:
            sincronizar_departamentos(sess)
            log_obj = _obter_ou_criar_log(
                sess, log_id, departamento_sigaa_id, nivel, len(deptos)
            )
            depto_id_map = {
                row.sigaa_id: row.id
                for row in sess.query(Departamento.sigaa_id, Departamento.id)
                .filter(Departamento.sigaa_id.in_(deptos))
                .all()
            }
            return log_obj.id, depto_id_map

        active_log_id, depto_id_map = await _run_db(_preparar_inicio)

        eff_concurrency = max(
            1,
            settings.SCRAPER_CONCURRENCY if concurrency is None else concurrency,
        )
        eff_delay = max(
            0.0,
            settings.SCRAPER_DELAY if delay is None else delay,
        )
        eff_max_rps = (
            settings.SCRAPER_MAX_REQUESTS_PER_SECOND if max_rps is None else max_rps
        )
        rate_limiter = AsyncRateLimiter(requests_per_second=eff_max_rps)

        def _make_scraper() -> SigaaScraper:
            if scraper_factory is not None:
                return scraper_factory(rate_limiter)
            return SigaaScraper(rate_limiter=rate_limiter)

        totais: dict[str, Any] = {
            "encontradas": 0,
            "novas": 0,
            "atualizadas": 0,
            "professores": 0,
            "turmas": 0,
            "deptos_ok": 0,
            "deptos_erro": 0,
            "requests": 0,
            "retries": 0,
            "http_time_s": 0.0,
            "parse_time_s": 0.0,
            "persist_time_s": 0.0,
            "falhas": [],
        }
        telemetria_deptos: list[dict[str, Any]] = []
        abort_event = asyncio.Event()
        abort_reason: Optional[str] = None
        worker_tasks: list[asyncio.Task] = []
        preflight_scraper: Optional[SigaaScraper] = None

        try:
            # Resolve ano/período uma única vez para garantir consistência entre todos os workers
            if buscar_professores and ano is None and periodo is None:
                preflight_scraper = _make_scraper()
                try:
                    t_pre = time.perf_counter()
                    pre_metrics = preflight_scraper.stats.copy()
                    ano, periodo = await preflight_scraper.resolver_semestre_proximo()
                    delta_pre = preflight_scraper.stats.delta_since(pre_metrics)
                    totais["http_time_s"] += delta_pre.http_time_s
                    totais["parse_time_s"] += delta_pre.parse_time_s
                    totais["requests"] += delta_pre.requests_count
                    totais["retries"] += delta_pre.retries_count
                    logger.info(
                        f"Semestre fixado para a execução: {ano}.{periodo} "
                        f"(em {time.perf_counter() - t_pre:.2f}s)"
                    )
                except Exception as exc:
                    await preflight_scraper.close()
                    preflight_scraper = None
                    raise RuntimeError(
                        f"Falha ao identificar semestre de referência no SIGAA: {exc}"
                    ) from exc

            depto_queue: asyncio.Queue[int] = asyncio.Queue()
            for d_id in deptos:
                depto_queue.put_nowait(d_id)

            num_workers = min(eff_concurrency, max(1, len(deptos)))
            result_queue: asyncio.Queue[Optional[DepartamentoColetaResult]] = (
                asyncio.Queue(maxsize=max(4, num_workers * 2))
            )

            async def _worker(
                worker_idx: int, initial_scraper: Optional[SigaaScraper] = None
            ) -> None:
                nonlocal abort_reason
                scraper = initial_scraper if initial_scraper is not None else _make_scraper()
                try:
                    while not abort_event.is_set():
                        try:
                            d_id = depto_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break

                        res = await _coletar_departamento(
                            scraper=scraper,
                            depto_id=d_id,
                            nivel=nivel,
                            tipo=tipo,
                            buscar_professores=buscar_professores,
                            ano=ano,
                            periodo=periodo,
                            delay=eff_delay,
                        )
                        if res.fatal_rate_limit:
                            abort_reason = (
                                "Execução interrompida por limite de requisições (HTTP 429) no SIGAA."
                            )
                            abort_event.set()
                        await result_queue.put(res)
                        if (
                            eff_delay > 0
                            and not abort_event.is_set()
                            and not depto_queue.empty()
                        ):
                            await asyncio.sleep(eff_delay)
                finally:
                    await scraper.close()
                    await result_queue.put(None)

            for idx in range(num_workers):
                initial = preflight_scraper if idx == 0 else None
                if idx == 0:
                    preflight_scraper = None
                worker_tasks.append(asyncio.create_task(_worker(idx, initial)))

            workers_ativos = num_workers
            while workers_ativos > 0:
                item = await result_queue.get()
                if item is None:
                    workers_ativos -= 1
                    continue
                await _run_db(
                    lambda sess, r=item: _persistir_departamento_sync(
                        sess,
                        active_log_id,
                        r,
                        depto_id_map,
                        nivel,
                        totais,
                        telemetria_deptos,
                    )
                )

            await asyncio.gather(*worker_tasks)

            # Contabiliza eventuais departamentos não processados em caso de abort (429)
            nao_processados = depto_queue.qsize()
            if nao_processados > 0:
                totais["deptos_erro"] += nao_processados
                while not depto_queue.empty():
                    pendente_id = depto_queue.get_nowait()
                    totais["falhas"].append(
                        {
                            "departamento_id": pendente_id,
                            "erros": [abort_reason or "Departamento não coletado após interrupção."],
                        }
                    )

            duracao_total_s = time.perf_counter() - t_global_start

            def _finalizar_log(sess: Session) -> ScrapingLog:
                log_obj = sess.query(ScrapingLog).filter_by(id=active_log_id).first()
                assert log_obj is not None

                tem_sucesso_parcial = (
                    totais["deptos_ok"] > 0
                    or totais["encontradas"] > 0
                    or totais["turmas"] > 0
                )
                if totais["deptos_erro"] == 0 and abort_reason is None:
                    status_final = "SUCCESS"
                elif tem_sucesso_parcial:
                    status_final = "PARTIAL"
                else:
                    status_final = "ERROR"

                resumo_erros = ""
                if totais["falhas"]:
                    deptos_str = ", ".join(
                        str(f["departamento_id"]) for f in totais["falhas"][:10]
                    )
                    if len(totais["falhas"]) > 10:
                        deptos_str += f" (+{len(totais['falhas']) - 10})"
                    resumo_erros = f" Falhas nos departamentos: [{deptos_str}]."

                prefixo_abort = f"{abort_reason} " if abort_reason else ""
                log_obj.status = status_final
                log_obj.disciplinas_encontradas = totais["encontradas"]
                log_obj.disciplinas_novas = totais["novas"]
                log_obj.disciplinas_atualizadas = totais["atualizadas"]
                log_obj.professores_encontrados = totais["professores"]
                log_obj.turmas_encontradas = totais["turmas"]
                log_obj.departamentos_concluidos = totais["deptos_ok"]
                log_obj.departamentos_com_erro = totais["deptos_erro"]
                log_obj.requisicoes_http = totais["requests"]
                log_obj.tentativas_retry = totais["retries"]
                log_obj.duracao_total_s = round(duracao_total_s, 3)
                log_obj.tempo_http_s = round(totais["http_time_s"], 3)
                log_obj.tempo_parsing_s = round(totais["parse_time_s"], 3)
                log_obj.tempo_persistencia_s = round(totais["persist_time_s"], 3)
                log_obj.detalhes_execucao = json.dumps(
                    {
                        "concorrencia": eff_concurrency,
                        "delay_s": eff_delay,
                        "max_rps": eff_max_rps,
                        "ano": ano,
                        "periodo": periodo,
                        "departamentos": telemetria_deptos,
                        "falhas": totais["falhas"],
                    },
                    ensure_ascii=False,
                )
                log_obj.mensagem = (
                    f"{prefixo_abort}"
                    f"Scraping ({status_final}): {totais['encontradas']} disciplinas catalogadas "
                    f"({totais['novas']} novas, {totais['atualizadas']} atualizadas), "
                    f"{totais['professores']} novos professores, {totais['turmas']} novas turmas, "
                    f"{totais['deptos_ok']}/{len(deptos)} departamentos concluídos em "
                    f"{duracao_total_s:.2f}s.{resumo_erros}"
                )
                log_obj.finished_at = _utc_now()
                sess.commit()
                sess.refresh(log_obj)
                if executor is not None:
                    sess.expunge(log_obj)
                return log_obj

            return await _run_db(_finalizar_log)

        except asyncio.CancelledError:
            for t in worker_tasks:
                t.cancel()
            if worker_tasks:
                await asyncio.gather(*worker_tasks, return_exceptions=True)
            duracao_total_s = time.perf_counter() - t_global_start

            def _marcar_cancelado(sess: Session) -> None:
                log_obj = sess.query(ScrapingLog).filter_by(id=active_log_id).first()
                if log_obj is not None:
                    log_obj.status = "PARTIAL" if totais["deptos_ok"] > 0 else "ERROR"
                    log_obj.duracao_total_s = round(duracao_total_s, 3)
                    log_obj.mensagem = "Execução de scraping cancelada antes da conclusão."
                    log_obj.finished_at = _utc_now()
                    sess.commit()

            try:
                await _run_db(_marcar_cancelado)
            except Exception:
                pass
            raise

        except Exception as exc:
            for t in worker_tasks:
                t.cancel()
            if worker_tasks:
                await asyncio.gather(*worker_tasks, return_exceptions=True)
            duracao_total_s = time.perf_counter() - t_global_start
            logger.error(f"Erro durante o scraping: {exc}")

            def _marcar_erro(sess: Session) -> ScrapingLog:
                log_obj = sess.query(ScrapingLog).filter_by(id=active_log_id).first()
                if log_obj is None:
                    log_obj = ScrapingLog(
                        departamento_sigaa_id=departamento_sigaa_id,
                        nivel=NIVEIS.get(nivel, nivel),
                        status="ERROR",
                    )
                    sess.add(log_obj)
                log_obj.status = "PARTIAL" if totais["deptos_ok"] > 0 else "ERROR"
                log_obj.duracao_total_s = round(duracao_total_s, 3)
                log_obj.mensagem = str(exc)[:500]
                log_obj.finished_at = _utc_now()
                sess.commit()
                sess.refresh(log_obj)
                if executor is not None:
                    sess.expunge(log_obj)
                return log_obj

            return await _run_db(_marcar_erro)

    finally:
        _liberar_lock_scraping(lock_conn)
        if executor is not None:
            if persist_session is not None:
                loop = asyncio.get_running_loop()
                try:
                    await loop.run_in_executor(executor, persist_session.close)
                except Exception:
                    pass
            executor.shutdown(wait=True)
