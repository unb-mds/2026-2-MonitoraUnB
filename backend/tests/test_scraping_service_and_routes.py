import asyncio
from datetime import datetime
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import backend.routers.scraping as scraping_router
import backend.services.scraping_service as scraping_service
from backend.database.database import Base, get_db
from backend.database.models import (
    Departamento,
    Disciplina,
    Professor,
    ScrapingLog,
    Turma,
    disciplina_professores,
    turma_professores,
)
from backend.scraping.sigaa import DEPARTAMENTOS, SigaaScraper
from backend.services.scraping_service import (
    _salvar_disciplinas_lote,
    _salvar_professores_e_turmas_lote,
    executar_scraping,
    is_scraping_em_andamento,
)


def _make_test_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        bind=engine,
        tables=[
            Departamento.__table__,
            Disciplina.__table__,
            Professor.__table__,
            Turma.__table__,
            disciplina_professores,
            turma_professores,
            ScrapingLog.__table__,
        ],
    )
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, TestingSession


def _make_html_form_busca(vs: str) -> bytes:
    return (
        '<html><body><form id="form">'
        '<input id="form:checkCodigo" type="checkbox" />'
        '<input name="form:inputCod" type="text" />'
        f'<input type="hidden" name="javax.faces.ViewState" value="{vs}" />'
        "</form></body></html>"
    ).encode("iso-8859-1")


def _make_html_form_turmas(vs: str) -> bytes:
    return (
        '<html><body><form id="formTurma">'
        '<input id="formTurma:inputAno" value="2026" />'
        '<select id="formTurma:inputPeriodo">'
        '<option value="1" selected>1</option><option value="2">2</option>'
        "</select>"
        '<input type="submit" name="formTurma:btnBuscar" value="Buscar" />'
        f'<input type="hidden" name="javax.faces.ViewState" value="{vs}" />'
        "</form></body></html>"
    ).encode("iso-8859-1")


def _depto_prefix(depto_id: str) -> str:
    return f"D{chr(65 + (int(depto_id) % 26))}"


def _make_componentes_html(depto_id: str) -> bytes:
    prefix = _depto_prefix(depto_id)
    rows = []
    for i in range(1, 16):
        rows.append(
            f"<tr><td>{prefix}{i:04d}</td>"
            f"<td>DISCIPLINA {depto_id} #{i}</td>"
            "<td>DISCIPLINA</td><td>60h</td></tr>"
        )
    return (
        f'<html><body><table class="listagem"><thead><tr><th>Cod</th><th>Nome</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></body></html>'
    ).encode("iso-8859-1")


def _make_turmas_html(depto_id: str) -> bytes:
    prefix = _depto_prefix(depto_id)
    rows = []
    for i in range(1, 6):
        cod = f"{prefix}{i:04d}"
        rows.append(
            f'<tr class="agrupador"><td colspan="8">{cod} - DISCIPLINA {depto_id} #{i}</td></tr>'
            f'<tr class="linhaPar"><td>01</td><td>2026.2</td>'
            f'<td>PROFESSOR {depto_id}_{i} (60h)<br/>PROFESSOR COMUM (30h)</td>'
            f'<td>24M12</td><td></td><td>40</td><td>30</td><td>SALA {i}</td></tr>'
        )
    return (
        f'<html><body><table class="listagem"><tbody>{"".join(rows)}</tbody></table></body></html>'
    ).encode("iso-8859-1")


def test_persistencia_em_lote_evita_n_plus_1_e_nao_duplica():
    engine, TestingSession = _make_test_db()
    db = TestingSession()
    try:
        dep = Departamento(sigaa_id=673, nome="FGA")
        db.add(dep)
        db.commit()
        db.refresh(dep)

        disciplinas = [
            {
                "codigo": f"FGA{i:04d}",
                "nome": f"MATERIA {i}",
                "tipo": "DISCIPLINA",
                "nivel": "GRADUAÇÃO",
                "carga_horaria": 60,
            }
            for i in range(1, 51)
        ]
        disc_turmas = [
            {
                "codigo": f"FGA{i:04d}",
                "nome": f"MATERIA {i}",
                "nivel": "GRADUAÇÃO",
                "professores": [f"DOCENTE {i}", "DOCENTE COMPARTILHADO"],
                "turmas": [
                    {
                        "codigo": "01",
                        "ano_periodo": "2026.2",
                        "horario": "24M12",
                        "local": "UAC",
                        "vagas_ofertadas": 40,
                        "vagas_ocupadas": 20,
                        "docentes": [f"DOCENTE {i}", "DOCENTE COMPARTILHADO"],
                    }
                ],
            }
            for i in range(1, 51)
        ]

        select_count = {"n": 0}
        total_sql = {"n": 0}

        @event.listens_for(engine, "before_cursor_execute")
        def _count_sql(conn, cursor, statement, parameters, context, executemany):
            total_sql["n"] += 1
            if statement.lstrip().upper().startswith("SELECT"):
                select_count["n"] += 1

        novas, atualizadas = _salvar_disciplinas_lote(db, disciplinas, dep)
        db.commit()
        profs_n, turmas_n = _salvar_professores_e_turmas_lote(db, disc_turmas, dep, "G")
        db.commit()

        assert (novas, atualizadas) == (50, 0)
        assert profs_n == 51  # 50 distintos + 1 compartilhado
        assert turmas_n == 50
        # Elimina padrão N+1: apenas consultas em lote (<= 8 SELECTs para 50 disciplinas/turmas)
        assert select_count["n"] <= 8

        # Reexecução idempotente: sem duplicatas, sem contagens falsas e sem N+1
        select_count["n"] = 0
        total_sql["n"] = 0
        novas2, atualizadas2 = _salvar_disciplinas_lote(db, disciplinas, dep)
        db.commit()
        profs_n2, turmas_n2 = _salvar_professores_e_turmas_lote(db, disc_turmas, dep, "G")
        db.commit()
        assert (novas2, atualizadas2) == (0, 0)
        assert (profs_n2, turmas_n2) == (0, 0)
        assert select_count["n"] <= 8
        assert total_sql["n"] <= 10
        assert db.query(Disciplina).count() == 50
        assert db.query(Professor).count() == 51
        assert db.query(Turma).count() == 50
    finally:
        db.close()


def test_execucao_concorrente_controlada_com_workers_independentes(monkeypatch):
    _, TestingSession = _make_test_db()
    test_deptos = {
        673: "CAMPUS UNB GAMA",
        508: "DEPTO CIÊNCIAS DA COMPUTAÇÃO",
        518: "DEPARTAMENTO DE MATEMÁTICA",
        514: "DEPTO ESTATÍSTICA",
        443: "DEPTO ENGENHARIA ELETRICA",
        449: "DEPARTAMENTO DE ENGENHARIA MECANICA",
    }
    monkeypatch.setattr(scraping_service, "DEPARTAMENTOS", test_deptos)

    in_flight = {"cur": 0, "max": 0}
    session_counter = {"n": 0}
    cookie_to_vs = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        cookie = request.headers.get("cookie", "")
        if path.endswith("/public/home.jsf"):
            session_counter["n"] += 1
            sid = f"SID_{session_counter['n']}"
            return httpx.Response(
                200,
                content=b"<html>home</html>",
                headers={"Set-Cookie": f"JSESSIONID={sid}; Path=/"},
            )
        if path.endswith("/busca_componentes.jsf") and request.method == "GET":
            vs = f"vs_c_{cookie}"
            cookie_to_vs[cookie] = vs
            return httpx.Response(200, content=_make_html_form_busca(vs))
        if path.endswith("/turmas/listar.jsf") and request.method == "GET":
            vs = f"vs_t_{cookie}"
            cookie_to_vs[cookie] = vs
            return httpx.Response(200, content=_make_html_form_turmas(vs))
        if request.method == "POST":
            body = parse_qs(request.content.decode("utf-8"))
            # Valida que cada worker enviou exatamente o ViewState da sua própria sessão!
            assert body["javax.faces.ViewState"][0] == cookie_to_vs[cookie]
            if path.endswith("/busca_componentes.jsf"):
                depto_id = body["form:unidades"][0]
                return httpx.Response(200, content=_make_componentes_html(depto_id))
            if path.endswith("/turmas/listar.jsf"):
                depto_id = body["formTurma:inputDepto"][0]
                return httpx.Response(200, content=_make_turmas_html(depto_id))
        return httpx.Response(404)

    class InstrumentedTransport(httpx.AsyncBaseTransport):
        def __init__(self):
            self._inner = httpx.MockTransport(handler)

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            in_flight["cur"] += 1
            in_flight["max"] = max(in_flight["max"], in_flight["cur"])
            try:
                await asyncio.sleep(0.02)
                return await self._inner.handle_async_request(request)
            finally:
                in_flight["cur"] -= 1

    transport = InstrumentedTransport()

    async def run():
        return await executar_scraping(
            nivel="G",
            tipo=2,
            departamento_sigaa_id=None,
            buscar_professores=True,
            ano=None,
            periodo=None,
            session_factory=TestingSession,
            scraper_factory=lambda rl: SigaaScraper(
                rate_limiter=rl, transport=transport, retry_backoff=0.0
            ),
            concurrency=3,
            delay=0.0,
            max_rps=0.0,
        )

    log = asyncio.run(run())

    assert log.status == "SUCCESS"
    assert log.departamentos_esperados == 6
    assert log.departamentos_concluidos == 6
    assert log.departamentos_com_erro == 0
    assert log.disciplinas_encontradas == 6 * 15
    assert log.disciplinas_novas == 6 * 15
    assert log.turmas_encontradas == 6 * 5
    # 3 workers concorrentes, mas nunca excede concurrency=3
    assert 2 <= in_flight["max"] <= 3
    # Cada worker reutilizou 1 única sessão JSF (total <= 3 chamadas home.jsf)
    assert session_counter["n"] <= 3

    # Verifica que dados e associações foram persistidos corretamente
    db = TestingSession()
    try:
        assert db.query(Disciplina).count() == 6 * 15
        assert db.query(Turma).count() == 6 * 5
        # 5 profs distintos por depto + 1 PROFESSOR COMUM compartilhado
        assert db.query(Professor).count() == 6 * 5 + 1
        assert is_scraping_em_andamento(db) is False
    finally:
        db.close()


def test_falha_em_turmas_preserva_catalogo_e_marca_status_partial(monkeypatch):
    _, TestingSession = _make_test_db()
    test_deptos = {673: "FGA", 508: "CIC"}
    monkeypatch.setattr(scraping_service, "DEPARTAMENTOS", test_deptos)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/public/home.jsf"):
            return httpx.Response(200, content=b"<html>home</html>")
        if path.endswith("/busca_componentes.jsf") and request.method == "GET":
            return httpx.Response(200, content=_make_html_form_busca("vs_c"))
        if path.endswith("/turmas/listar.jsf") and request.method == "GET":
            return httpx.Response(200, content=_make_html_form_turmas("vs_t"))
        if path.endswith("/busca_componentes.jsf") and request.method == "POST":
            depto_id = parse_qs(request.content.decode("utf-8"))["form:unidades"][0]
            return httpx.Response(200, content=_make_componentes_html(depto_id))
        if path.endswith("/turmas/listar.jsf") and request.method == "POST":
            depto_id = parse_qs(request.content.decode("utf-8"))["formTurma:inputDepto"][0]
            if depto_id == "508":
                return httpx.Response(503)
            return httpx.Response(200, content=_make_turmas_html(depto_id))
        return httpx.Response(404)

    async def run():
        return await executar_scraping(
            nivel="G",
            tipo=2,
            buscar_professores=True,
            ano="2026",
            periodo="2",
            session_factory=TestingSession,
            scraper_factory=lambda rl: SigaaScraper(
                rate_limiter=rl,
                transport=httpx.MockTransport(handler),
                max_retries=1,
                retry_backoff=0.0,
            ),
            concurrency=2,
            delay=0.0,
            max_rps=0.0,
        )

    log = asyncio.run(run())
    assert log.status == "PARTIAL"
    assert log.departamentos_concluidos == 1
    assert log.departamentos_com_erro == 1
    # Catálogo de CIC (508) foi preservado apesar da falha em turmas!
    assert log.disciplinas_encontradas == 30
    assert log.turmas_encontradas == 5

    db = TestingSession()
    try:
        assert db.query(Disciplina).count() == 30
        assert db.query(Turma).count() == 5
    finally:
        db.close()


def test_falha_total_marca_status_error(monkeypatch):
    _, TestingSession = _make_test_db()
    monkeypatch.setattr(scraping_service, "DEPARTAMENTOS", {673: "FGA"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/public/home.jsf"):
            return httpx.Response(200, content=b"<html>home</html>")
        if request.method == "GET":
            return httpx.Response(200, content=_make_html_form_busca("vs_e"))
        return httpx.Response(500)

    async def run():
        return await executar_scraping(
            nivel="G",
            tipo=2,
            departamento_sigaa_id=673,
            buscar_professores=False,
            session_factory=TestingSession,
            scraper_factory=lambda rl: SigaaScraper(
                rate_limiter=rl,
                transport=httpx.MockTransport(handler),
                max_retries=0,
                retry_backoff=0.0,
            ),
            concurrency=1,
            delay=0.0,
            max_rps=0.0,
        )

    log = asyncio.run(run())
    assert log.status == "ERROR"
    assert log.departamentos_concluidos == 0
    assert log.departamentos_com_erro == 1


def test_lock_impede_duas_execucoes_concorrentes():
    _, TestingSession = _make_test_db()
    db = TestingSession()
    try:
        scraping_service._local_scraping_active = True
        log = asyncio.run(
            executar_scraping(
                db=db,
                nivel="G",
                departamento_sigaa_id=673,
                buscar_professores=False,
            )
        )
        assert log.status == "ERROR"
        assert "andamento" in (log.mensagem or "").lower()
    finally:
        scraping_service._local_scraping_active = False
        db.close()


def test_rotas_api_disciplinas_detalhes_e_lock_409(monkeypatch):
    _, TestingSession = _make_test_db()
    db = TestingSession()
    dep = Departamento(sigaa_id=508, nome="CIC")
    db.add(dep)
    db.commit()
    db.refresh(dep)
    dep_id = dep.id

    disc = Disciplina(
        codigo="CIC0004",
        nome="APC",
        nivel="GRADUAÇÃO",
        departamento_id=dep.id,
    )
    disc_sem_ementa = Disciplina(
        codigo="CIC0099",
        nome="TOPICOS",
        nivel="GRADUAÇÃO",
        departamento_id=dep.id,
    )
    db.add_all([disc, disc_sem_ementa])
    db.commit()
    db.close()

    app = FastAPI()
    app.include_router(scraping_router.router, prefix="/api/v1")

    def override_get_db():
        s = TestingSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db

    sigaa_calls = {"count": 0}

    class FakeScraper:
        async def buscar_detalhes_disciplina(self, codigo: str, nivel: str = "G"):
            sigaa_calls["count"] += 1
            if codigo == "CIC0004":
                return {
                    "codigo": "CIC0004",
                    "pre_requisitos": None,
                    "co_requisitos": None,
                    "equivalencias": "( ( CIC0088 ) )",
                    "disciplinas_equivalentes": [
                        {"codigo": "CIC0088", "nome": "INTRO COMPUTACAO"}
                    ],
                    "ementa": "Algoritmos básicos.",
                }
            return {
                "codigo": codigo,
                "pre_requisitos": None,
                "co_requisitos": None,
                "equivalencias": None,
                "disciplinas_equivalentes": [],
                "ementa": None,
            }

        async def close(self):
            pass

    monkeypatch.setattr(scraping_router, "SigaaScraper", FakeScraper)
    client = TestClient(app)

    # 1. Consulta CIC0004: busca detalhes no SIGAA e cadastra equivalente
    r1 = client.get("/api/v1/disciplinas/codigo/CIC0004")
    assert r1.status_code == 200
    body1 = r1.json()
    assert len(body1) == 1
    assert body1[0]["equivalencias"] == "( ( CIC0088 ) )"
    assert body1[0]["disciplinas_equivalentes"] == [
        {"codigo": "CIC0088", "nome": "INTRO COMPUTACAO"}
    ]
    assert body1[0]["detalhes_consultados_em"] is not None
    assert sigaa_calls["count"] == 1

    # 2. Segunda consulta de CIC0004 não deve chamar o SIGAA novamente
    r2 = client.get("/api/v1/disciplinas/codigo/CIC0004")
    assert r2.status_code == 200
    assert sigaa_calls["count"] == 1

    # 3. Consulta CIC0099 (sem ementa e sem equivalências): 1ª chamada consulta, 2ª usa cache!
    r3 = client.get("/api/v1/disciplinas/codigo/CIC0099")
    assert r3.status_code == 200
    assert r3.json()[0]["detalhes_consultados_em"] is not None
    assert sigaa_calls["count"] == 2

    r4 = client.get("/api/v1/disciplinas/codigo/CIC0099")
    assert r4.status_code == 200
    assert sigaa_calls["count"] == 2  # Não consultou SIGAA de novo!

    # 4. Estatísticas e listagens funcionam
    r_est = client.get("/api/v1/estatisticas")
    assert r_est.status_code == 200
    assert r_est.json()["total_disciplinas"] == 3  # CIC0004, CIC0099, CIC0088

    # 5. Rotas de listagem e consulta de professores, departamentos e logs
    r_list = client.get("/api/v1/disciplinas?page=1&per_page=10&codigo=cic")
    assert r_list.status_code == 200
    assert r_list.json()["total"] == 3

    r_deptos = client.get("/api/v1/departamentos")
    assert r_deptos.status_code == 200
    assert len(r_deptos.json()) == 1

    r_depto_discs = client.get(f"/api/v1/departamentos/{dep_id}/disciplinas")
    assert r_depto_discs.status_code == 200
    assert r_depto_discs.json()["total"] == 2

    r_logs = client.get("/api/v1/scraping/logs")
    assert r_logs.status_code == 200

    # 6. Bloqueio 409 se já houver scraping em andamento
    monkeypatch.setattr(scraping_router, "is_scraping_em_andamento", lambda _db: True)
    r_conflict = client.post("/api/v1/scraping/iniciar", json={})
    assert r_conflict.status_code == 409


def test_abort_fatal_429_registra_partial_e_nao_descarta_progresso(monkeypatch):
    _, TestingSession = _make_test_db()
    test_deptos = {673: "FGA", 508: "CIC", 518: "MAT"}
    monkeypatch.setattr(scraping_service, "DEPARTAMENTOS", test_deptos)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/public/home.jsf"):
            return httpx.Response(200, content=b"<html>home</html>")
        if path.endswith("/busca_componentes.jsf") and request.method == "GET":
            return httpx.Response(200, content=_make_html_form_busca("vs_429"))
        if path.endswith("/busca_componentes.jsf") and request.method == "POST":
            depto_id = parse_qs(request.content.decode("utf-8"))["form:unidades"][0]
            if depto_id == "673":
                return httpx.Response(200, content=_make_componentes_html(depto_id))
            return httpx.Response(429, headers={"Retry-After": "120"})
        return httpx.Response(404)

    async def run():
        return await executar_scraping(
            nivel="G",
            tipo=2,
            buscar_professores=False,
            session_factory=TestingSession,
            scraper_factory=lambda rl: SigaaScraper(
                rate_limiter=rl,
                transport=httpx.MockTransport(handler),
                max_retries=2,
                max_retry_after=10.0,
                retry_backoff=0.0,
            ),
            concurrency=1,
            delay=0.0,
            max_rps=0.0,
        )

    log = asyncio.run(run())
    assert log.status == "PARTIAL"
    assert log.departamentos_concluidos == 1
    assert log.departamentos_com_erro == 2
    assert log.disciplinas_encontradas == 15
    assert "429" in (log.mensagem or "")

