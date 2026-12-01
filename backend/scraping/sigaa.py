"""
Cliente assíncrono de scraping das páginas públicas do SIGAA UnB:
  - Componentes curriculares: https://sigaa.unb.br/sigaa/public/componentes/busca_componentes.jsf
  - Turmas e Docentes: https://sigaa.unb.br/sigaa/public/turmas/listar.jsf
"""

import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from typing import Any, Awaitable, Callable, Optional, TypeVar

import httpx
from bs4 import BeautifulSoup, FeatureNotFound

from backend.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

T = TypeVar("T")

# Regexes pré-compiladas para parsing de HTML
_RE_LISTAGEM = re.compile(r".*listagem.*", re.IGNORECASE)
_RE_CODIGO_COMP = re.compile(r"^[A-Z]{2,6}\d{3,6}$")
_RE_CODIGO_COMBINADO = re.compile(r"([A-Z]{2,6}\d{3,6})\s*[-–]\s*(.+)")
_RE_CARGA_HORARIA_DIGITOS = re.compile(r"(\d+)")
_RE_CARGA_HORARIA_H = re.compile(r"(\d+)\s*h")
_RE_ESPACOS = re.compile(r"\s+")
_RE_TURMA_TITULO = re.compile(r"([A-Z0-9]+)\s*[-–]\s*(.+)")
_RE_DOCENTE_HORAS = re.compile(r"\s*\(\d+h\)")
_RE_ONCLICK_OBJ = re.compile(r"\{([^}]+)\}")
_RE_CODIGO_EQ = re.compile(r"\b[A-Z]{2,6}\d{3,6}\b")

_EMPTY_RESULT_PHRASES = (
    "não foram encontrados resultados",
    "nao foram encontrados resultados",
    "nenhum registro encontrado",
    "nenhum componente encontrado",
    "nenhuma turma encontrada",
    "nenhum resultado encontrado",
)

_SESSION_EXPIRED_PHRASES = (
    "viewexpiredexception",
    "sessão expirada",
    "sessao expirada",
    "sua sessão foi expirada",
    "session expired",
)

_ERROR_PAGE_PHRASES = (
    "comportamento inesperado",
    "erro inesperado",
    "request rejected",
    "access denied",
    "acesso negado",
)


class SigaaError(Exception):
    """Erro base da comunicação com o SIGAA."""


class SigaaTransientError(SigaaError):
    """Falha transitória de rede ou servidor (passível de nova tentativa)."""


class SigaaSessionExpiredError(SigaaTransientError):
    """Sessão JSF ou ViewState inválido/expirado."""


class SigaaRateLimitError(SigaaError):
    """Erro HTTP 429 (limite de requisições excedido)."""

    def __init__(
        self,
        message: str,
        retry_after: float = 5.0,
        fatal: bool = False,
    ):
        super().__init__(message)
        self.retry_after = retry_after
        self.fatal = fatal


class SigaaResponseError(SigaaError):
    """Erro HTTP ou HTML inesperado não recuperável apenas com nova tentativa simples."""


@dataclass
class ScraperMetrics:
    """Contadores de requisições, tentativas e tempos de execução do scraper."""

    requests_count: int = 0
    retries_count: int = 0
    http_time_s: float = 0.0
    parse_time_s: float = 0.0

    def copy(self) -> "ScraperMetrics":
        return ScraperMetrics(
            requests_count=self.requests_count,
            retries_count=self.retries_count,
            http_time_s=self.http_time_s,
            parse_time_s=self.parse_time_s,
        )

    def delta_since(self, baseline: "ScraperMetrics") -> "ScraperMetrics":
        return ScraperMetrics(
            requests_count=self.requests_count - baseline.requests_count,
            retries_count=self.retries_count - baseline.retries_count,
            http_time_s=max(0.0, self.http_time_s - baseline.http_time_s),
            parse_time_s=max(0.0, self.parse_time_s - baseline.parse_time_s),
        )


def parse_retry_after(header_value: Optional[str], default: float = 5.0) -> float:
    """Interpreta o cabeçalho Retry-After em segundos ou HTTP-date."""
    if not header_value:
        return default
    raw = header_value.strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError):
        return default


class AsyncRateLimiter:
    """Limitador global de ritmo por requisição HTTP compartilhado entre workers."""

    def __init__(
        self,
        requests_per_second: float = 2.0,
        min_rps: float = 0.25,
    ):
        self.base_rps = max(0.0, float(requests_per_second))
        self.current_rps = self.base_rps
        self.min_rps = min_rps
        self._lock = asyncio.Lock()
        self._next_allowed_time = 0.0
        self._blocked_until = 0.0

    async def acquire(self) -> None:
        """Aguarda a próxima janela disponível respeitando ritmo global e cooldown 429."""
        while True:
            async with self._lock:
                now = time.monotonic()
                interval = (1.0 / self.current_rps) if self.current_rps > 0 else 0.0
                scheduled = max(now, self._next_allowed_time, self._blocked_until)
                wait_seconds = scheduled - now
                if wait_seconds <= 0:
                    self._next_allowed_time = scheduled + interval
                    return
                # Reserva a janela quando não há bloqueio ativo longo; se houver
                # apenas cooldown, reavalia após dormir.
                if self._blocked_until <= now:
                    self._next_allowed_time = scheduled + interval
                    reserve_done = True
                else:
                    wait_seconds = self._blocked_until - now
                    reserve_done = False

            await asyncio.sleep(wait_seconds)
            if reserve_done:
                if time.monotonic() >= self._blocked_until:
                    return

    async def on_rate_limited(self, retry_after: float) -> float:
        """Registra HTTP 429, impõe pausa global e reduz o ritmo de requisições."""
        async with self._lock:
            now = time.monotonic()
            wait = max(1.0, float(retry_after))
            self._blocked_until = max(self._blocked_until, now + wait)
            self._next_allowed_time = max(self._next_allowed_time, self._blocked_until)
            if self.current_rps > 0:
                self.current_rps = max(self.min_rps, self.current_rps * 0.5)
            else:
                self.current_rps = self.min_rps
            return self.current_rps


def calcular_proximo_semestre(ano_atual: str, periodo_atual: str) -> tuple[str, str]:
    """Calcula o semestre seguinte ao semestre atual informado."""
    if periodo_atual == "1":
        return ano_atual, "2"
    if periodo_atual == "2":
        return str(int(ano_atual) + 1), "1"
    raise ValueError(f"Período letivo inválido informado pelo SIGAA: {periodo_atual!r}.")


NIVEIS = {
    "F": "FORMAÇÃO COMPLEMENTAR",
    "G": "GRADUAÇÃO",
    "L": "LATO SENSU - ESPECIALIZAÇÃO",
    "R": "LATO SENSU - RESIDÊNCIA",
    "S": "STRICTO SENSU",
}

TIPOS = {
    0: "TODOS",
    1: "ATIVIDADE",
    2: "DISCIPLINA",
    3: "MÓDULO",
    4: "BLOCO",
}

DEPARTAMENTOS = {
    672: "CAMPUS UNB CEILÂNDIA: FACULDADE DE CIÊNCIAS E TECNOLOGIAS EM SAÚDE",
    673: "CAMPUS UNB GAMA: FACULDADE DE CIÊNCIAS E TECNOLOGIAS EM ENGENHARIA",
    640: "CENTRO DE DESENVOLVIMENTO SUSTENTÁVEL",
    314: "CENTRO DE EXCELÊNCIA EM TURISMO",
    650: "CENTRO ESTUDOS AVANÇADOS MULTIDISCIPLIN",
    316: "CENTRO INTEGRADO ORDENAMENTO TERRITORIAL",
    1448: "CENTRO INTERNACIONAL DE BIOÉTICA E HUMANIDADES",
    677: "CENTRO UNB CERRADO",
    130: "DECANATO DE ENSINO DE GRADUACAO / DEG",
    170: "DECANATO DE PÓS-GRADUAÇÃO / DPG",
    158: "DECANATO EXTENSÃO",
    351: "DEPARTAMENTO DE AUDIOVISUAIS E PUBLICIDADE/DAP",
    345: "DEPARTAMENTO DE COMUNICAÇÃO ORGANIZACIONAL/COM",
    660: "DEPARTAMENTO DE DESIGN",
    449: "DEPARTAMENTO DE ENGENHARIA MECANICA",
    479: "DEPARTAMENTO DE ESTUDOS LATINO AMERICANO",
    678: "DEPARTAMENTO DE FARMACIA",
    791: "DEPARTAMENTO DE GESTAO DE POLITICAS PUBL",
    352: "DEPARTAMENTO DE JORNALISMO/JOR",
    518: "DEPARTAMENTO DE MATEMÁTICA",
    390: "DEPARTAMENTO DE MÉTODOS E TÉCNICAS",
    391: "DEPARTAMENTO DE POLÍTICAS PÚBLICAS E GESTÃO DA EDUCAÇÃO",
    592: "DEPARTAMENTO DE PSICOLOGIA CLÍNICA",
    483: "DEPARTAMENTO DE SOCIOLOGIA",
    392: "DEPARTAMENTO DE TEORIA E FUNDAMENTOS",
    327: "DEPTO ADMINISTRAÇÃO",
    481: "DEPTO ANTROPOLOGIA",
    492: "DEPTO ARTES CÊNICAS",
    498: "DEPTO ARTES VISUAIS",
    464: "DEPTO BIOLOGIA CELULAR",
    462: "DEPTO BOTÂNICA",
    333: "DEPTO CIÊNCIAS CONTÁBEIS ATUARIAIS",
    508: "DEPTO CIÊNCIAS DA COMPUTAÇÃO",
    466: "DEPTO CIÊNCIAS FISIOLÓGICAS",
    337: "DEPTO CIÊNCIAS INFORMAÇÃO DOCUMENTAÇÃO",
    467: "DEPTO ECOLOGIA",
    548: "DEPTO ECONOMIA",
    422: "DEPTO ENFERMAGEM",
    437: "DEPTO ENGENHARIA CIVIL E AMBIENTAL",
    760: "DEPTO ENGENHARIA DE PRODUCAO",
    443: "DEPTO ENGENHARIA ELETRICA",
    433: "DEPTO ENGENHARIA FLORESTAL",
    514: "DEPTO ESTATÍSTICA",
    552: "DEPTO FILOSOFIA",
    469: "DEPTO FITOPATOLOGIA",
    471: "DEPTO GENÉTICA E MORFOLOGIA",
    555: "DEPTO GEOGRAFIA",
    539: "DEPTO GEOLOGIA GERAL APLICADA",
    541: "DEPTO GEOQUÍMICA E RECURSOS MINERAIS",
    559: "DEPTO HISTÓRIA",
    578: "DEPTO LINGUISTICA, PORT. LING. CLASSICAS",
    574: "DEPTO LÍNGUAS ESTRANGEIRAS E TRADUÇÃO",
    540: "DEPTO MINERALOGIA E PETROLOGIA",
    495: "DEPTO MÚSICA",
    424: "DEPTO NUTRICAO",
    427: "DEPTO ODONTOLOGIA",
    594: "DEPTO PROCESSOS PSICOLÓGICOS BÁSICOS",
    360: "DEPTO PROJETOS EXPRES REPRES ARQ E URBAN",
    593: "DEPTO PSICOLOGIA ESCOLAR DESENVOLVIMENTO",
    596: "DEPTO PSICOLOGIA SOCIAL E DO TRABALHO",
    420: "DEPTO SAUDE COLETIVA",
    563: "DEPTO SERVIÇO SOCIAL",
    361: "DEPTO TECNOLOGIA ARQUITETURA URBANISMO",
    362: "DEPTO TEORIA HISTORIA ARQUIT E URBANISM",
    580: "DEPTO TEORIA LITERÁRIA E LITERATURA",
    472: "DEPTO ZOOLOGIA",
    643: "DIRETORIA DO CENTRO DE APOIO AO DESENVOLVIMENTO TECNOLÓGICO",
    363: "FACULDADE DE AGRONOMIA E MEDICINA VETERINÁRIA",
    353: "FACULDADE DE ARQUITETURA E URBANISMO",
    674: "FACULDADE DE CIÊNCIA DA INFORMAÇÃO",
    410: "FACULDADE DE CIÊNCIAS DA SAÚDE",
    343: "FACULDADE DE COMUNICAÇÃO",
    370: "FACULDADE DE DIREITO",
    381: "FACULDADE DE EDUCAÇÃO",
    393: "FACULDADE DE EDUCAÇÃO FÍSICA",
    402: "FACULDADE DE MEDICINA",
    666: "FACULDADE DE PLANALTINA",
    429: "FACULDADE DE TECNOLOGIA",
    323: "FACULDADE ECONOMIA, ADMINISTRAÇÃO, CONTABILIDADE E GEST POL PÚBLICAS",
    284: "FAZENDA AGUA LIMPA",
    485: "INSTITUTO DE ARTES",
    668: "INSTITUTO DE CIÊNCIA POLÍTICA",
    455: "INSTITUTO DE CIÊNCIAS BIOLÓGICAS",
    504: "INSTITUTO DE CIÊNCIAS EXATAS",
    544: "INSTITUTO DE CIÊNCIAS HUMANAS",
    473: "INSTITUTO DE CIÊNCIAS SOCIAIS",
    524: "INSTITUTO DE FÍSICA",
    533: "INSTITUTO DE GEOCIÊNCIAS",
    567: "INSTITUTO DE LETRAS",
    583: "INSTITUTO DE PSICOLOGIA",
    610: "INSTITUTO DE QUÍMICA",
    669: "INSTITUTO DE RELAÇÕES INTERNACIONAIS",
    542: "OBSERVATÓRIO SISMOLÓGICO",
    69: "REITORIA",
    140: "SECRETARIA DE ADMINISTRACAO ACADEMICA",
}


class SigaaScraper:
    """Scraper para o portal público do SIGAA UnB."""

    HOME_URL = f"{settings.SIGAA_BASE_URL}/public/home.jsf"
    BUSCA_URL = f"{settings.SIGAA_BASE_URL}/public/componentes/busca_componentes.jsf"
    TURMAS_URL = f"{settings.SIGAA_BASE_URL}/public/turmas/listar.jsf?aba=p-ensino"

    ABA_POR_NIVEL = {
        "G": "p-graduacao",
        "S": "p-stricto",
        "L": "p-lato",
        "T": "p-tecnico",
    }

    HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": f"{settings.SIGAA_BASE_URL}/public/componentes/busca_componentes.jsf",
        "Origin": "https://sigaa.unb.br",
    }

    def __init__(
        self,
        rate_limiter: Optional[AsyncRateLimiter] = None,
        max_retries: Optional[int] = None,
        retry_backoff: Optional[float] = None,
        request_timeout: Optional[float] = None,
        html_parser: Optional[str] = None,
        max_retry_after: float = 60.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.client: Optional[httpx.AsyncClient] = None
        self._transport = transport
        self._session_initialized = False
        self.rate_limiter = rate_limiter
        self.max_retries = (
            settings.SCRAPER_MAX_RETRIES if max_retries is None else max(0, max_retries)
        )
        self.retry_backoff = (
            settings.SCRAPER_RETRY_BACKOFF
            if retry_backoff is None
            else max(0.0, retry_backoff)
        )
        self.request_timeout = (
            settings.SCRAPER_REQUEST_TIMEOUT
            if request_timeout is None
            else max(1.0, request_timeout)
        )
        self.html_parser = html_parser or settings.SCRAPER_HTML_PARSER
        self.max_retry_after = max_retry_after
        self.stats = ScraperMetrics()

    async def _get_client(self) -> httpx.AsyncClient:
        """Retorna um cliente HTTP reutilizável."""
        if self.client is None or self.client.is_closed:
            client_kwargs: dict[str, Any] = {
                "headers": self.HEADERS,
                "timeout": httpx.Timeout(self.request_timeout),
                "follow_redirects": True,
                "verify": True,
            }
            if self._transport is not None:
                client_kwargs["transport"] = self._transport
            self.client = httpx.AsyncClient(**client_kwargs)
            self._session_initialized = False
        return self.client

    async def close(self):
        """Fecha o cliente HTTP."""
        self._session_initialized = False
        if self.client and not self.client.is_closed:
            await self.client.aclose()

    def _reset_sessao(self) -> None:
        """Invalida o estado local da sessão JSF para forçar nova inicialização."""
        self._session_initialized = False
        if self.client and not self.client.is_closed:
            self.client.cookies.clear()

    def _make_soup(self, html: str) -> BeautifulSoup:
        """Constrói o objeto BeautifulSoup usando o parser configurado (com fallback seguro)."""
        t0 = time.perf_counter()
        try:
            return BeautifulSoup(html, self.html_parser)
        except FeatureNotFound:
            logger.warning(
                f"Parser '{self.html_parser}' indisponível; usando 'html.parser'."
            )
            self.html_parser = "html.parser"
            return BeautifulSoup(html, "html.parser")
        finally:
            self.stats.parse_time_s += time.perf_counter() - t0

    @staticmethod
    def _decode_html(response: httpx.Response) -> str:
        return response.content.decode("iso-8859-1", errors="replace")

    async def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """Executa requisição HTTP aplicando limitador de ritmo e tratamento de erros."""
        client = await self._get_client()
        if self.rate_limiter is not None:
            await self.rate_limiter.acquire()

        t0 = time.perf_counter()
        try:
            self.stats.requests_count += 1
            response = await client.request(method, url, **kwargs)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise SigaaTransientError(f"Falha de rede ao acessar SIGAA ({url}): {exc}") from exc
        finally:
            self.stats.http_time_s += time.perf_counter() - t0

        status = response.status_code
        if status == 429:
            retry_after = parse_retry_after(response.headers.get("Retry-After"), default=5.0)
            if self.rate_limiter is not None:
                new_rps = await self.rate_limiter.on_rate_limited(retry_after)
                logger.warning(
                    f"SIGAA retornou HTTP 429 (Retry-After={retry_after:.1f}s). "
                    f"Ritmo reduzido para {new_rps:.2f} req/s."
                )
            else:
                logger.warning(f"SIGAA retornou HTTP 429 (Retry-After={retry_after:.1f}s).")
            fatal = retry_after > self.max_retry_after
            raise SigaaRateLimitError(
                f"HTTP 429 recebido do SIGAA (Retry-After={retry_after:.1f}s)",
                retry_after=retry_after,
                fatal=fatal,
            )

        if status >= 500:
            raise SigaaTransientError(f"SIGAA retornou erro HTTP {status} em {url}")

        if status in (401, 403):
            raise SigaaResponseError(f"Acesso bloqueado pelo SIGAA (HTTP {status})")

        if status >= 400:
            raise SigaaResponseError(f"Erro HTTP {status} inesperado ao acessar {url}")

        return response

    async def _garantir_sessao(self) -> None:
        """Inicializa a sessão JSF no SIGAA uma única vez por cliente ativo."""
        if self._session_initialized:
            return
        resp = await self._request("GET", self.HOME_URL)
        html = self._decode_html(resp)
        lower_html = html.lower()
        if any(phrase in lower_html for phrase in _ERROR_PAGE_PHRASES):
            raise SigaaTransientError("Página inicial do SIGAA retornou mensagem de erro")
        self._session_initialized = True

    def _verificar_erros_ou_sessao(
        self, response: httpx.Response, html: str, soup: BeautifulSoup
    ) -> None:
        """Detecta páginas de sessão expirada, redirecionamento de login ou bloqueio."""
        final_url = str(response.url).lower()
        if any(tok in final_url for tok in ("vertelalogin", "logon.jsf", "expirada")):
            raise SigaaSessionExpiredError("SIGAA redirecionou para página de login ou sessão expirada")

        lower_html = html.lower()
        if any(phrase in lower_html for phrase in _SESSION_EXPIRED_PHRASES):
            raise SigaaSessionExpiredError("Sessão JSF ou ViewState expirado no SIGAA")

        if any(phrase in lower_html for phrase in _ERROR_PAGE_PHRASES):
            raise SigaaTransientError("SIGAA retornou página de erro ou bloqueio")

    def _extrair_view_state(self, soup: BeautifulSoup) -> str:
        """Extrai o token ViewState de um formulário JSF validado."""
        view_state_input = soup.find("input", {"name": "javax.faces.ViewState"})
        if not view_state_input or not view_state_input.get("value"):
            raise SigaaSessionExpiredError("ViewState não encontrado no formulário do SIGAA")
        return str(view_state_input["value"])

    def _classificar_resposta_busca(
        self,
        response: httpx.Response,
        html: str,
        soup: BeautifulSoup,
        *,
        contexto: str,
    ) -> tuple[bool, Optional[Any]]:
        """
        Distingue resultado com tabela, busca legitimamente vazia e página de erro/sessão expirada.
        Retorna (busca_vazia, tabela_listagem).
        """
        self._verificar_erros_ou_sessao(response, html, soup)

        erros_el = soup.find("ul", class_="erros") or soup.find(id="painel-erros")
        erros_text = erros_el.get_text(" ", strip=True) if erros_el else ""
        erros_lower = erros_text.lower()

        if any(phrase in erros_lower for phrase in _EMPTY_RESULT_PHRASES):
            return True, None

        if "excedeu o número máximo" in erros_lower or "excedeu o numero maximo" in erros_lower:
            logger.warning(f"SIGAA sinalizou truncamento em {contexto}: {erros_text}")

        tabela = soup.find("table", class_="listagem") or soup.find(
            "table", id=_RE_LISTAGEM
        )
        if tabela is not None:
            return False, tabela

        if erros_text and "excedeu o número máximo" not in erros_lower:
            raise SigaaResponseError(f"SIGAA retornou erro em {contexto}: {erros_text}")

        body_lower = soup.get_text(" ", strip=True).lower()
        if any(phrase in body_lower for phrase in _EMPTY_RESULT_PHRASES):
            return True, None

        raise SigaaSessionExpiredError(
            f"Resposta sem tabela de resultados nem indicação de busca vazia em {contexto}"
        )

    async def _executar_com_retry(
        self,
        operacao: str,
        fn: Callable[[], Awaitable[T]],
    ) -> T:
        """Executa operação JSF completa com backoff exponencial e reconstrução de sessão."""
        for attempt in range(self.max_retries + 1):
            try:
                return await fn()
            except SigaaRateLimitError as exc:
                if exc.fatal or attempt >= self.max_retries:
                    raise SigaaRateLimitError(
                        str(exc), retry_after=exc.retry_after, fatal=True
                    ) from exc
                self.stats.retries_count += 1
                wait = min(exc.retry_after, self.max_retry_after) + random.uniform(0.0, 0.3)
                logger.warning(
                    f"[{operacao}] HTTP 429 (tentativa {attempt + 1}/{self.max_retries + 1}); "
                    f"aguardando {wait:.2f}s"
                )
                await asyncio.sleep(wait)
            except SigaaSessionExpiredError as exc:
                self._reset_sessao()
                if attempt >= self.max_retries:
                    raise
                self.stats.retries_count += 1
                delay = self.retry_backoff * (2 ** attempt) + random.uniform(
                    0.0, 0.5 * self.retry_backoff
                )
                logger.warning(
                    f"[{operacao}] Sessão/ViewState inválido ({exc}); "
                    f"reinicializando em {delay:.2f}s (tentativa {attempt + 1}/{self.max_retries + 1})"
                )
                if delay > 0:
                    await asyncio.sleep(delay)
            except SigaaTransientError as exc:
                self._reset_sessao()
                if attempt >= self.max_retries:
                    raise
                self.stats.retries_count += 1
                delay = self.retry_backoff * (2 ** attempt) + random.uniform(
                    0.0, 0.5 * self.retry_backoff
                )
                logger.warning(
                    f"[{operacao}] Falha transitória ({exc}); "
                    f"nova tentativa em {delay:.2f}s ({attempt + 1}/{self.max_retries + 1})"
                )
                if delay > 0:
                    await asyncio.sleep(delay)

        raise SigaaTransientError(f"[{operacao}] Esgotadas as tentativas")

    async def _obter_formulario_busca(self, nivel: str = "G") -> tuple[str, BeautifulSoup]:
        """Garante sessão e faz GET único do formulário de componentes retornando (view_state, soup)."""
        await self._garantir_sessao()
        aba = self.ABA_POR_NIVEL.get(nivel, "p-ensino")
        url_com_aba = f"{self.BUSCA_URL}?nivel={nivel}&aba={aba}"
        response = await self._request("GET", url_com_aba)
        html = self._decode_html(response)
        soup = self._make_soup(html)
        self._verificar_erros_ou_sessao(response, html, soup)
        view_state = self._extrair_view_state(soup)
        return view_state, soup

    async def _obter_formulario_turmas(self) -> tuple[str, BeautifulSoup]:
        """Garante sessão e faz GET do formulário de turmas retornando (view_state, soup)."""
        await self._garantir_sessao()
        response = await self._request("GET", self.TURMAS_URL)
        html = self._decode_html(response)
        soup = self._make_soup(html)
        self._verificar_erros_ou_sessao(response, html, soup)
        view_state = self._extrair_view_state(soup)
        return view_state, soup

    @staticmethod
    def _extrair_semestre_proximo_do_soup(soup: BeautifulSoup) -> tuple[str, str]:
        """Lê o semestre atual exibido no formulário de turmas e calcula o próximo."""
        ano_input = soup.find("input", id=lambda x: x and "inputAno" in str(x))
        ano_atual = ano_input.get("value") if ano_input else None

        periodo_select = soup.find("select", id=lambda x: x and "inputPeriodo" in str(x))
        opcoes_periodo = periodo_select.find_all("option") if periodo_select else []
        opcao_atual = (
            periodo_select.find("option", selected=True) if periodo_select else None
        )
        if opcao_atual is None and opcoes_periodo:
            opcao_atual = opcoes_periodo[0]
        periodo_atual = opcao_atual.get("value") if opcao_atual else None

        if not ano_atual or not periodo_atual:
            raise ValueError(
                "Não foi possível identificar o semestre atual no formulário do SIGAA."
            )

        return calcular_proximo_semestre(str(ano_atual), str(periodo_atual))

    async def resolver_semestre_proximo(self) -> tuple[str, str]:
        """Consulta o formulário de turmas uma vez e calcula o próximo semestre."""

        async def _op() -> tuple[str, str]:
            _, soup = await self._obter_formulario_turmas()
            return self._extrair_semestre_proximo_do_soup(soup)

        return await self._executar_com_retry("resolver_semestre", _op)

    async def _inicializar_sessao(self, client: httpx.AsyncClient, nivel: str = "G") -> str:
        """Mantido para compatibilidade: garante sessão e retorna ViewState da busca."""
        view_state, _ = await self._obter_formulario_busca(nivel)
        return view_state

    async def buscar_componentes(
        self,
        nivel: str = "G",
        tipo: int = 2,
        unidade_id: int = 0,
    ) -> list[dict]:
        """
        Faz a busca das disciplinas de uma unidade no SIGAA.
        (Consultas com unidade_id=0 são truncadas pelo SIGAA em 2000 resultados.)
        """

        async def _op() -> list[dict]:
            view_state, _ = await self._obter_formulario_busca(nivel)

            form_data = {
                "form": "form",
                "form:nivel": nivel,
                "form:checkTipo": "on",
                "form:tipo": str(tipo),
                "form:btnBuscarComponentes": "Buscar Componentes",
                "javax.faces.ViewState": view_state,
            }

            if unidade_id and unidade_id != 0:
                form_data["form:checkUnidade"] = "on"
                form_data["form:unidades"] = str(unidade_id)
            else:
                form_data["form:unidades"] = "0"

            logger.info(
                f"Buscando componentes: nivel={nivel}, tipo={tipo}, unidade={unidade_id}"
            )
            response = await self._request(
                "POST",
                self.BUSCA_URL,
                data=form_data,
                headers={
                    **self.HEADERS,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )

            html = self._decode_html(response)
            soup = self._make_soup(html)
            vazia, tabela = self._classificar_resposta_busca(
                response,
                html,
                soup,
                contexto=f"componentes unidade={unidade_id}",
            )
            if vazia or tabela is None:
                return []

            t0 = time.perf_counter()
            try:
                disciplinas = self._parse_resultados_tabela(tabela, nivel)
            finally:
                self.stats.parse_time_s += time.perf_counter() - t0

            logger.info(f"Encontradas {len(disciplinas)} disciplinas (unidade={unidade_id})")
            return disciplinas

        return await self._executar_com_retry(f"componentes:{unidade_id}", _op)

    def _parse_resultados(self, html: str, nivel: str) -> list[dict]:
        """Extrai as disciplinas do HTML de resultados da busca de componentes."""
        soup = self._make_soup(html)
        tabela = soup.find("table", class_="listagem") or soup.find(
            "table", id=_RE_LISTAGEM
        )
        if not tabela:
            logger.warning("Tabela de resultados não encontrada no HTML")
            return []

        t0 = time.perf_counter()
        try:
            return self._parse_resultados_tabela(tabela, nivel)
        finally:
            self.stats.parse_time_s += time.perf_counter() - t0

    def _parse_resultados_tabela(self, tabela: Any, nivel: str) -> list[dict]:
        """Extrai as disciplinas diretamente de uma tabela BeautifulSoup já localizada."""
        disciplinas = []
        for linha in tabela.find_all("tr"):
            celulas = linha.find_all("td")
            if len(celulas) < 2:
                continue

            try:
                disciplina = self._extrair_disciplina(celulas, nivel)
                if disciplina:
                    disciplinas.append(disciplina)
            except Exception as e:
                logger.warning(f"Erro ao processar linha: {e}")
                continue

        return disciplinas

    def _extrair_disciplina(self, celulas: list, nivel: str) -> Optional[dict]:
        col0 = unescape(celulas[0].get_text(strip=True))
        col1 = unescape(celulas[1].get_text(strip=True)) if len(celulas) > 1 else ""

        codigo = None
        nome = None
        tipo = None
        carga_horaria = None

        if _RE_CODIGO_COMP.match(col0) and col1:
            codigo = col0
            nome = _RE_ESPACOS.sub(" ", col1).strip()
            if len(celulas) > 2:
                tipo = celulas[2].get_text(strip=True)
            if len(celulas) > 3:
                ch_text = celulas[3].get_text(strip=True)
                ch_match = _RE_CARGA_HORARIA_DIGITOS.search(ch_text)
                if ch_match:
                    carga_horaria = int(ch_match.group(1))

        if not codigo:
            match = _RE_CODIGO_COMBINADO.search(col0)
            if match:
                codigo = match.group(1).strip()
                nome = _RE_ESPACOS.sub(" ", match.group(2)).strip(" -–")
                if len(celulas) > 1:
                    tipo_texto = celulas[1].get_text(strip=True)
                    if tipo_texto in ("DISCIPLINA", "ATIVIDADE", "BLOCO", "MÓDULO"):
                        tipo = tipo_texto
                for celula in celulas:
                    ch_m = _RE_CARGA_HORARIA_H.search(celula.get_text(strip=True))
                    if ch_m:
                        carga_horaria = int(ch_m.group(1))
                        break

        if not codigo or not nome:
            return None

        return {
            "codigo": codigo,
            "nome": nome,
            "tipo": tipo or "DISCIPLINA",
            "nivel": NIVEIS.get(nivel, nivel),
            "carga_horaria": carga_horaria,
        }

    async def buscar_turmas(
        self,
        nivel: str = "G",
        unidade_id: int = 0,
        ano: Optional[str] = None,
        periodo: Optional[str] = None,
    ) -> list[dict]:
        """
        Busca as turmas e professores de um departamento no SIGAA.
        Retorna lista de disciplinas com suas turmas e professores.
        """
        if (ano is None) != (periodo is None):
            raise ValueError(
                "Informe ano e período juntos ou deixe ambos vazios "
                "para buscar o próximo semestre."
            )

        async def _op() -> list[dict]:
            view_state, soup = await self._obter_formulario_turmas()

            req_ano, req_periodo = ano, periodo
            if req_ano is None and req_periodo is None:
                req_ano, req_periodo = self._extrair_semestre_proximo_do_soup(soup)

            form = soup.find("form", id="formTurma") or soup.find("form")
            submit_btn = (
                form.find("input", {"type": "submit", "value": "Buscar"})
                if form
                else None
            )
            btn_name = (
                submit_btn.get("name", "formTurma:j_id_jsp_1370969402_11")
                if submit_btn
                else "formTurma:j_id_jsp_1370969402_11"
            )
            btn_value = submit_btn.get("value", "Buscar") if submit_btn else "Buscar"

            form_data = {
                "formTurma": "formTurma",
                "formTurma:inputNivel": nivel,
                "formTurma:inputDepto": str(unidade_id),
                "formTurma:inputAno": req_ano,
                "formTurma:inputPeriodo": req_periodo,
                btn_name: btn_value,
                "javax.faces.ViewState": view_state,
            }

            logger.info(
                f"Buscando turmas/professores: depto={unidade_id}, nivel={nivel}, "
                f"ano={req_ano}, periodo={req_periodo}"
            )
            response = await self._request(
                "POST",
                f"{settings.SIGAA_BASE_URL}/public/turmas/listar.jsf",
                data=form_data,
                headers={
                    **self.HEADERS,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )

            html_res = self._decode_html(response)
            soup_res = self._make_soup(html_res)
            vazia, tabela = self._classificar_resposta_busca(
                response,
                html_res,
                soup_res,
                contexto=f"turmas unidade={unidade_id}",
            )
            if vazia or tabela is None:
                return []

            t0 = time.perf_counter()
            try:
                disciplinas_turmas = self._parse_turmas_tabela(tabela, nivel)
            finally:
                self.stats.parse_time_s += time.perf_counter() - t0

            logger.info(
                f"Encontradas {len(disciplinas_turmas)} disciplinas com turmas no depto {unidade_id}"
            )
            return disciplinas_turmas

        return await self._executar_com_retry(f"turmas:{unidade_id}", _op)

    def _parse_turmas(self, html: str, nivel: str) -> list[dict]:
        """Extrai disciplinas, turmas e professores do HTML de turmas/listar.jsf."""
        soup = self._make_soup(html)
        tabela = soup.find("table", class_="listagem") or soup.find(
            "table", id=_RE_LISTAGEM
        )
        if not tabela:
            return []

        t0 = time.perf_counter()
        try:
            return self._parse_turmas_tabela(tabela, nivel)
        finally:
            self.stats.parse_time_s += time.perf_counter() - t0

    def _parse_turmas_tabela(self, tabela: Any, nivel: str) -> list[dict]:
        """Extrai disciplinas, turmas e professores diretamente da tabela já localizada."""
        resultado = []
        disc_atual = None
        nivel_str = NIVEIS.get(nivel, nivel)

        for tr in tabela.find_all("tr"):
            classes = tr.get("class") or []

            if "agrupador" in classes:
                texto = tr.get_text(" ", strip=True)
                m = _RE_TURMA_TITULO.search(texto)
                if m:
                    cod = m.group(1).strip()
                    nome = m.group(2).strip()
                    disc_atual = {
                        "codigo": cod,
                        "nome": nome,
                        "nivel": nivel_str,
                        "professores": set(),
                        "turmas": [],
                    }
                    resultado.append(disc_atual)
                else:
                    disc_atual = None

            elif ("linhaPar" in classes or "linhaImpar" in classes) and disc_atual:
                tds = tr.find_all(["th", "td"])
                if len(tds) >= 3:
                    cod_turma = tds[0].get_text(strip=True)
                    ano_periodo = tds[1].get_text(strip=True)
                    td_docente = tds[2]

                    docentes = []
                    for part in td_docente.stripped_strings:
                        doc = _RE_DOCENTE_HORAS.sub("", part).strip()
                        doc = _RE_ESPACOS.sub(" ", doc).strip()
                        if doc and doc not in ("--", "A DEFINIR"):
                            docentes.append(doc)
                            disc_atual["professores"].add(doc)

                    horario = tds[3].get_text(" ", strip=True) if len(tds) > 3 else None
                    if horario:
                        horario = _RE_ESPACOS.sub(" ", horario).strip()

                    vagas_ofertadas = None
                    vagas_ocupadas = None
                    if len(tds) > 5:
                        m_vof = _RE_CARGA_HORARIA_DIGITOS.search(
                            tds[5].get_text(strip=True)
                        )
                        if m_vof:
                            vagas_ofertadas = int(m_vof.group(0))
                    if len(tds) > 6:
                        m_voc = _RE_CARGA_HORARIA_DIGITOS.search(
                            tds[6].get_text(strip=True)
                        )
                        if m_voc:
                            vagas_ocupadas = int(m_voc.group(0))

                    local = tds[7].get_text(" ", strip=True) if len(tds) > 7 else None
                    if local:
                        local = _RE_ESPACOS.sub(" ", local).strip()

                    disc_atual["turmas"].append(
                        {
                            "codigo": cod_turma,
                            "ano_periodo": ano_periodo,
                            "horario": horario,
                            "local": local,
                            "vagas_ofertadas": vagas_ofertadas,
                            "vagas_ocupadas": vagas_ocupadas,
                            "docentes": docentes,
                        }
                    )

        for item in resultado:
            item["professores"] = sorted(item["professores"])

        return resultado

    async def buscar_detalhes_disciplina(
        self,
        codigo: str,
        nivel: str = "G",
    ) -> Optional[dict]:
        """
        Busca detalhes completos de uma disciplina no SIGAA pelo código:
        - Ementa / Descrição
        - Pré-requisitos
        - Co-requisitos
        - Equivalências e lista de disciplinas equivalentes
        """
        codigo_norm = codigo.strip().upper()

        async def _op() -> Optional[dict]:
            view_state, soup_busca = await self._obter_formulario_busca(nivel)

            check_cod = soup_busca.find(
                "input", id=lambda x: x and "checkCodigo" in str(x)
            )
            if not check_cod:
                raise SigaaSessionExpiredError("Campo checkCodigo ausente no formulário")
            input_cod = check_cod.find_next("input", {"type": "text"})
            if not input_cod or not input_cod.get("name"):
                raise SigaaSessionExpiredError("Campo de texto de código ausente no formulário")

            post_data = {
                "form": "form",
                "form:nivel": nivel,
                "form:tipo": "0",
                "form:checkCodigo": "on",
                input_cod["name"]: codigo_norm,
                "form:unidades": "0",
                "form:btnBuscarComponentes": "Buscar Componentes",
                "javax.faces.ViewState": view_state,
            }

            resp_result = await self._request(
                "POST",
                self.BUSCA_URL,
                data=post_data,
                headers={
                    **self.HEADERS,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            html_res = self._decode_html(resp_result)
            soup_res = self._make_soup(html_res)
            vazia, tabela = self._classificar_resposta_busca(
                resp_result,
                html_res,
                soup_res,
                contexto=f"detalhes:{codigo_norm}",
            )
            if vazia or tabela is None:
                return None

            rows = tabela.find_all("tr")
            if len(rows) < 2:
                return None

            target_row = None
            for row in rows[1:]:
                tds = row.find_all("td")
                if tds and tds[0].get_text(strip=True).upper() == codigo_norm:
                    target_row = row
                    break
            if target_row is None:
                target_row = rows[1]

            links = target_row.find_all("a")
            if not links:
                return None

            onclick = links[0].get("onclick", "")
            m = _RE_ONCLICK_OBJ.search(onclick)
            if not m:
                return None

            vs2 = self._extrair_view_state(soup_res)
            post_details = {
                "formListagemComponentes": "formListagemComponentes",
                "javax.faces.ViewState": vs2,
            }
            for item in m.group(1).split(","):
                sub = item.strip(" {}").split("':")
                if len(sub) == 2:
                    post_details[sub[0].strip("' \"")] = sub[1].strip("' \"")

            resp_det = await self._request(
                "POST",
                self.BUSCA_URL,
                data=post_details,
                headers={
                    **self.HEADERS,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            html_det = self._decode_html(resp_det)
            soup_det = self._make_soup(html_det)
            self._verificar_erros_ou_sessao(resp_det, html_det, soup_det)

            tbl_vis = soup_det.find("table", class_="visualizacao")
            if not tbl_vis:
                raise SigaaSessionExpiredError(
                    f"Tabela de visualização ausente ao detalhar {codigo_norm}"
                )

            return self._parse_detalhes_tabela(tbl_vis, codigo_norm)

        return await self._executar_com_retry(f"detalhes:{codigo_norm}", _op)

    def _parse_detalhes_tabela(self, tbl_vis: Any, codigo_norm: str) -> dict:
        """Extrai campos estruturados da tabela de detalhes de um componente."""
        t0 = time.perf_counter()
        try:
            info: dict[str, Any] = {
                "codigo": codigo_norm,
                "pre_requisitos": None,
                "co_requisitos": None,
                "equivalencias": None,
                "disciplinas_equivalentes": [],
                "ementa": None,
            }

            for tr in tbl_vis.find_all("tr"):
                th = tr.find("th")
                td = tr.find("td")
                if not th or not td:
                    continue
                campo = th.get_text(strip=True).lower().replace(":", "")
                valor = td.get_text(" ", strip=True)

                if "pré-requisito" in campo:
                    info["pre_requisitos"] = None if valor in ("-", "") else valor
                elif "co-requisito" in campo:
                    info["co_requisitos"] = None if valor in ("-", "") else valor
                elif campo in ("equivalência", "equivalências"):
                    if valor not in ("-", ""):
                        info["equivalencias"] = valor

                        eq_map = {}
                        for acr in td.find_all("acronym"):
                            cod_eq = acr.get_text(strip=True)
                            nome_eq = acr.get("title", "")
                            if " - " in nome_eq:
                                nome_eq = nome_eq.split(" - ", 1)[1].strip()
                            if cod_eq and cod_eq != codigo_norm:
                                eq_map[cod_eq] = nome_eq

                        if not eq_map:
                            for cod_eq in _RE_CODIGO_EQ.findall(valor):
                                if cod_eq != codigo_norm:
                                    eq_map[cod_eq] = ""

                        info["disciplinas_equivalentes"] = [
                            {"codigo": c, "nome": n} for c, n in eq_map.items()
                        ]
                elif "ementa" in campo or "descrição" in campo:
                    info["ementa"] = None if valor in ("-", "") else valor

            return info
        finally:
            self.stats.parse_time_s += time.perf_counter() - t0
