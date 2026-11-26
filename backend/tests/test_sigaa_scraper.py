import asyncio
import time
from urllib.parse import parse_qs

import httpx
import pytest

from backend.scraping.sigaa import (
    AsyncRateLimiter,
    SigaaRateLimitError,
    SigaaResponseError,
    SigaaScraper,
    SigaaSessionExpiredError,
    calcular_proximo_semestre,
    parse_retry_after,
)

HTML_COMPONENTES = """
<html><body>
<form id="form">
  <input type="hidden" name="javax.faces.ViewState" value="vs_comp_1" />
</form>
<table class="listagem">
  <thead><tr><th>Código</th><th>Nome</th><th>Tipo</th><th>CH</th></tr></thead>
  <tbody>
    <tr>
      <td>CIC0004</td>
      <td>ALGORITMOS E PROGRAMAÇÃO DE COMPUTADORES</td>
      <td>DISCIPLINA</td>
      <td>90h</td>
    </tr>
    <tr>
      <td>FGA0158</td>
      <td>ORIENTAÇÃO A OBJETOS</td>
      <td>DISCIPLINA</td>
      <td>60h</td>
    </tr>
  </tbody>
</table>
</body></html>
"""

HTML_TURMAS = """
<html><body>
<form id="formTurma">
  <input type="hidden" name="javax.faces.ViewState" value="vs_turma_1" />
</form>
<table class="listagem">
  <tbody>
    <tr class="agrupador"><td colspan="8">CIC0004 - ALGORITMOS E PROGRAMAÇÃO DE COMPUTADORES</td></tr>
    <tr class="linhaPar">
      <td>01</td>
      <td>2026.2</td>
      <td>JOÃO DA SILVA (60h)<br/>MARIA JOSÉ (30h)</td>
      <td>35M12</td>
      <td></td>
      <td>40</td>
      <td>38</td>
      <td>ICC AT 01</td>
    </tr>
    <tr class="linhaImpar">
      <td>02</td>
      <td>2026.2</td>
      <td>A DEFINIR</td>
      <td>24T34</td>
      <td></td>
      <td>50</td>
      <td>0</td>
      <td>PJC BT 02</td>
    </tr>
  </tbody>
</table>
</body></html>
"""

HTML_DETALHES_LISTA = """
<html><body>
<table class="listagem">
  <tr><th>Código</th><th>Nome</th></tr>
  <tr>
    <td>CIC0004</td>
    <td>
      <a href="#" onclick="jsfcljs(document.getElementById('formListagemComponentes'),{'formListagemComponentes:det':'formListagemComponentes:det','id':'12345'},'');">Visualizar</a>
    </td>
  </tr>
</table>
<input type="hidden" name="javax.faces.ViewState" value="vs_det_lista" />
</body></html>
"""

HTML_DETALHES_PAGINA = """
<html><body>
<table class="visualizacao">
  <tr><th>Pré-requisitos:</th><td>-</td></tr>
  <tr><th>Co-requisitos:</th><td>-</td></tr>
  <tr><th>Equivalências:</th><td>( ( <acronym title="CIC0088 - INTRO A COMPUTACAO">CIC0088</acronym> ) )</td></tr>
  <tr><th>Ementa:</th><td>Construção de algoritmos e programação estruturada.</td></tr>
</table>
</body></html>
"""

HTML_DETALHES_SEM_DADOS = """
<html><body>
<table class="visualizacao">
  <tr><th>Pré-requisitos:</th><td>-</td></tr>
  <tr><th>Co-requisitos:</th><td>-</td></tr>
  <tr><th>Equivalências:</th><td>-</td></tr>
  <tr><th>Ementa:</th><td>-</td></tr>
</table>
</body></html>
"""

HTML_BUSCA_VAZIA = """
<html><body>
<div id="painel-erros">
  <ul class="erros">
    <li>Não foram encontrados resultados para a busca com estes parâmetros.</li>
  </ul>
</div>
<form id="form">
  <input type="hidden" name="javax.faces.ViewState" value="vs_vazia" />
</form>
</body></html>
"""

HTML_SESSAO_EXPIRADA = """
<html><body>
<p>Sua sessão foi expirada pelo servidor. ViewExpiredException.</p>
</body></html>
"""

HTML_RESET_SILENCIOSO = """
<html><body>
<form id="form">
  <input type="hidden" name="javax.faces.ViewState" value="j_id1" />
</form>
</body></html>
"""


def _html_form_busca(vs: str) -> str:
    return (
        '<html><body><form id="form">'
        '<input id="form:checkCodigo" type="checkbox" />'
        '<input name="form:inputCod" type="text" />'
        f'<input type="hidden" name="javax.faces.ViewState" value="{vs}" />'
        "</form></body></html>"
    )


def _html_form_turmas(vs: str, ano: str = "2026", periodo: str = "1") -> str:
    sel1 = "selected" if periodo == "1" else ""
    sel2 = "selected" if periodo == "2" else ""
    return (
        '<html><body><form id="formTurma">'
        f'<input id="formTurma:inputAno" value="{ano}" />'
        '<select id="formTurma:inputPeriodo">'
        f'<option value="1" {sel1}>1</option>'
        f'<option value="2" {sel2}>2</option>'
        "</select>"
        '<input type="submit" name="formTurma:btnBuscar" value="Buscar" />'
        f'<input type="hidden" name="javax.faces.ViewState" value="{vs}" />'
        "</form></body></html>"
    )


def _encode(text: str) -> bytes:
    return text.encode("iso-8859-1", errors="replace")


@pytest.mark.parametrize("parser_name", ["html.parser", "lxml"])
def test_parsers_produzem_mesmo_resultado(parser_name):
    scraper = SigaaScraper(html_parser=parser_name)
    comps = scraper._parse_resultados(HTML_COMPONENTES, "G")
    turmas = scraper._parse_turmas(HTML_TURMAS, "G")

    assert len(comps) == 2
    assert comps[0] == {
        "codigo": "CIC0004",
        "nome": "ALGORITMOS E PROGRAMAÇÃO DE COMPUTADORES",
        "tipo": "DISCIPLINA",
        "nivel": "GRADUAÇÃO",
        "carga_horaria": 90,
    }
    assert comps[1]["codigo"] == "FGA0158"
    assert comps[1]["carga_horaria"] == 60

    assert len(turmas) == 1
    assert turmas[0]["codigo"] == "CIC0004"
    assert turmas[0]["professores"] == ["JOÃO DA SILVA", "MARIA JOSÉ"]
    assert len(turmas[0]["turmas"]) == 2
    assert turmas[0]["turmas"][0]["docentes"] == ["JOÃO DA SILVA", "MARIA JOSÉ"]
    assert turmas[0]["turmas"][1]["docentes"] == []


def test_calcular_proximo_semestre():
    assert calcular_proximo_semestre("2026", "1") == ("2026", "2")
    assert calcular_proximo_semestre("2026", "2") == ("2027", "1")


def test_parse_retry_after():
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after(None, default=3.0) == 3.0
    assert parse_retry_after("invalid", default=4.0) == 4.0


def test_sessao_unica_e_single_get_detalhes():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        path = request.url.path
        if path.endswith("/public/home.jsf"):
            return httpx.Response(
                200,
                content=_encode("<html>home</html>"),
                headers={"Set-Cookie": "JSESSIONID=sess-abc; Path=/"},
            )
        if path.endswith("/busca_componentes.jsf") and request.method == "GET":
            return httpx.Response(200, content=_encode(_html_form_busca("vs_g1")))
        if path.endswith("/busca_componentes.jsf") and request.method == "POST":
            body = parse_qs(request.content.decode("utf-8"))
            if "form:btnBuscarComponentes" in body:
                if "form:checkCodigo" in body:
                    return httpx.Response(200, content=_encode(HTML_DETALHES_LISTA))
                return httpx.Response(200, content=_encode(HTML_COMPONENTES))
            if "formListagemComponentes" in body:
                return httpx.Response(200, content=_encode(HTML_DETALHES_PAGINA))
        if path.endswith("/turmas/listar.jsf") and request.method == "GET":
            return httpx.Response(200, content=_encode(_html_form_turmas("vs_t1")))
        if path.endswith("/turmas/listar.jsf") and request.method == "POST":
            return httpx.Response(200, content=_encode(HTML_TURMAS))
        return httpx.Response(404)

    async def run():
        scraper = SigaaScraper(
            transport=httpx.MockTransport(handler),
            retry_backoff=0.0,
        )
        try:
            c1 = await scraper.buscar_componentes(nivel="G", tipo=2, unidade_id=508)
            c2 = await scraper.buscar_componentes(nivel="G", tipo=2, unidade_id=673)
            t1 = await scraper.buscar_turmas(nivel="G", unidade_id=508, ano="2026", periodo="2")
            det = await scraper.buscar_detalhes_disciplina("CIC0004", nivel="G")
            return c1, c2, t1, det, scraper.stats.copy()
        finally:
            await scraper.close()

    c1, c2, t1, det, stats = asyncio.run(run())
    assert len(c1) == 2
    assert len(c2) == 2
    assert len(t1) == 1
    assert det["equivalencias"] == "( ( CIC0088 ) )"
    assert det["disciplinas_equivalentes"] == [
        {"codigo": "CIC0088", "nome": "INTRO A COMPUTACAO"}
    ]

    # HOME_URL deve ter sido chamada apenas 1 vez em toda a sessão reutilizada;
    # buscar_detalhes_disciplina usa apenas 1 GET + 2 POSTs.
    home_calls = [c for c in calls if c[1].endswith("/public/home.jsf")]
    busca_get_calls = [
        c for c in calls if c == ("GET", "/sigaa/public/componentes/busca_componentes.jsf")
    ]
    assert len(home_calls) == 1
    assert len(busca_get_calls) == 3  # 2 de componentes + 1 único GET em detalhes
    assert stats.requests_count == len(calls)


def test_busca_vazia_vs_sessao_expirada_e_retry():
    state = {"empty_mode": False, "attempt": 0}
    seen_vs_per_session = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        cookie = request.headers.get("cookie", "")
        if path.endswith("/public/home.jsf"):
            state["attempt"] += 1
            return httpx.Response(
                200,
                content=_encode("<html>home</html>"),
                headers={"Set-Cookie": f"JSESSIONID=sess_{state['attempt']}; Path=/"},
            )
        if path.endswith("/busca_componentes.jsf") and request.method == "GET":
            return httpx.Response(
                200, content=_encode(_html_form_busca(f"vs_{state['attempt']}"))
            )
        if path.endswith("/busca_componentes.jsf") and request.method == "POST":
            body = parse_qs(request.content.decode("utf-8"))
            seen_vs_per_session.append((cookie, body["javax.faces.ViewState"][0]))
            if state["empty_mode"]:
                return httpx.Response(200, content=_encode(HTML_BUSCA_VAZIA))
            if state["attempt"] == 1:
                # Simula expiração/reset silencioso na 1ª tentativa
                return httpx.Response(200, content=_encode(HTML_SESSAO_EXPIRADA))
            return httpx.Response(200, content=_encode(HTML_COMPONENTES))
        return httpx.Response(404)

    async def run():
        scraper = SigaaScraper(
            transport=httpx.MockTransport(handler),
            max_retries=2,
            retry_backoff=0.0,
        )
        try:
            comps = await scraper.buscar_componentes(nivel="G", tipo=2, unidade_id=508)
            state["empty_mode"] = True
            vazia = await scraper.buscar_componentes(nivel="G", tipo=2, unidade_id=69)
            return comps, vazia, scraper.stats.copy()
        finally:
            await scraper.close()

    comps, vazia, stats = asyncio.run(run())
    assert len(comps) == 2
    assert vazia == []
    assert stats.retries_count == 1
    # Garante que após expiração houve nova sessão e novo ViewState no POST de retry
    assert seen_vs_per_session[0][1] == "vs_1"
    assert seen_vs_per_session[1][1] == "vs_2"
    assert seen_vs_per_session[0][0] != seen_vs_per_session[1][0]


def test_reset_silencioso_sem_tabela_nem_mensagem_lanca_erro_apos_retries():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/public/home.jsf"):
            return httpx.Response(200, content=_encode("<html>home</html>"))
        if request.method == "GET":
            return httpx.Response(200, content=_encode(_html_form_busca("vs_x")))
        return httpx.Response(200, content=_encode(HTML_RESET_SILENCIOSO))

    async def run():
        scraper = SigaaScraper(
            transport=httpx.MockTransport(handler),
            max_retries=1,
            retry_backoff=0.0,
        )
        try:
            with pytest.raises(SigaaSessionExpiredError):
                await scraper.buscar_componentes(nivel="G", tipo=2, unidade_id=508)
        finally:
            await scraper.close()

    asyncio.run(run())


def test_http_429_respeita_retry_after_e_reduz_ritmo():
    attempts = {"posts": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/public/home.jsf"):
            return httpx.Response(200, content=_encode("<html>home</html>"))
        if request.method == "GET":
            return httpx.Response(200, content=_encode(_html_form_busca("vs_429")))
        attempts["posts"] += 1
        if attempts["posts"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0.05"})
        return httpx.Response(200, content=_encode(HTML_COMPONENTES))

    async def run():
        limiter = AsyncRateLimiter(requests_per_second=10.0, min_rps=0.5)
        scraper = SigaaScraper(
            rate_limiter=limiter,
            transport=httpx.MockTransport(handler),
            max_retries=2,
            retry_backoff=0.0,
        )
        try:
            res = await scraper.buscar_componentes(nivel="G", tipo=2, unidade_id=508)
            return res, limiter.current_rps, scraper.stats.retries_count
        finally:
            await scraper.close()

    res, new_rps, retries = asyncio.run(run())
    assert len(res) == 2
    assert retries == 1
    assert new_rps == 5.0


def test_http_429_fatal_quando_retry_after_excede_teto():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/public/home.jsf"):
            return httpx.Response(200, content=_encode("<html>home</html>"))
        if request.method == "GET":
            return httpx.Response(200, content=_encode(_html_form_busca("vs_429")))
        return httpx.Response(429, headers={"Retry-After": "300"})

    async def run():
        limiter = AsyncRateLimiter(requests_per_second=10.0)
        scraper = SigaaScraper(
            rate_limiter=limiter,
            transport=httpx.MockTransport(handler),
            max_retries=3,
            max_retry_after=10.0,
        )
        try:
            with pytest.raises(SigaaRateLimitError) as exc_info:
                await scraper.buscar_componentes(nivel="G", tipo=2, unidade_id=508)
            assert exc_info.value.fatal is True
        finally:
            await scraper.close()

    asyncio.run(run())


def test_erro_5xx_e_403():
    def handler_503(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/public/home.jsf"):
            return httpx.Response(200, content=_encode("<html>home</html>"))
        if request.method == "GET":
            return httpx.Response(200, content=_encode(_html_form_busca("vs_1")))
        return httpx.Response(503)

    def handler_403(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/public/home.jsf"):
            return httpx.Response(200, content=_encode("<html>home</html>"))
        if request.method == "GET":
            return httpx.Response(200, content=_encode(_html_form_busca("vs_1")))
        return httpx.Response(403)

    async def run():
        s1 = SigaaScraper(
            transport=httpx.MockTransport(handler_503), max_retries=1, retry_backoff=0.0
        )
        try:
            with pytest.raises(Exception):
                await s1.buscar_componentes(nivel="G", tipo=2, unidade_id=508)
            assert s1.stats.retries_count == 1
        finally:
            await s1.close()

        s2 = SigaaScraper(
            transport=httpx.MockTransport(handler_403), max_retries=2, retry_backoff=0.0
        )
        try:
            with pytest.raises(SigaaResponseError):
                await s2.buscar_componentes(nivel="G", tipo=2, unidade_id=508)
            assert s2.stats.retries_count == 0
        finally:
            await s2.close()

    asyncio.run(run())


def test_rate_limiter_global_controla_ritmo():
    async def run():
        limiter = AsyncRateLimiter(requests_per_second=20.0)
        t0 = time.perf_counter()
        await asyncio.gather(*(limiter.acquire() for _ in range(4)))
        return time.perf_counter() - t0

    elapsed = asyncio.run(run())
    # 4 aquisições a 20 req/s (intervalo 50ms): 0, 50ms, 100ms, 150ms -> >= 0.12s
    assert elapsed >= 0.12


def test_detalhes_sem_ementa_e_equivalencias_retorna_campos_vazios():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/public/home.jsf"):
            return httpx.Response(200, content=_encode("<html>home</html>"))
        if request.method == "GET":
            return httpx.Response(200, content=_encode(_html_form_busca("vs_d")))
        body = parse_qs(request.content.decode("utf-8"))
        if "form:btnBuscarComponentes" in body:
            return httpx.Response(200, content=_encode(HTML_DETALHES_LISTA))
        return httpx.Response(200, content=_encode(HTML_DETALHES_SEM_DADOS))

    async def run():
        scraper = SigaaScraper(transport=httpx.MockTransport(handler), retry_backoff=0.0)
        try:
            return await scraper.buscar_detalhes_disciplina("CIC0004", nivel="G")
        finally:
            await scraper.close()

    det = asyncio.run(run())
    assert det is not None
    assert det["ementa"] is None
    assert det["equivalencias"] is None
    assert det["pre_requisitos"] is None
