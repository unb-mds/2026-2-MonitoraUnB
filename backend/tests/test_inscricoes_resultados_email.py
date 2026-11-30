from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from backend.routers import inscricoes
from backend.services.resultados_service import InscricaoNaoEncontradaError

INSCRICAO = SimpleNamespace(
    aluno=SimpleNamespace(nome="Ana Souza", email="ana@example.com"),
    disciplina=SimpleNamespace(nome="Cálculo 1"),
)


@pytest.fixture
def client(monkeypatch):
    """Cliente de teste com login, banco e serviços simulados."""
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="segredo-de-teste")
    app.include_router(inscricoes.router)
    app.dependency_overrides[inscricoes.get_db] = lambda: MagicMock()

    monkeypatch.setattr(inscricoes, "professor_autenticado", lambda sessao: True)
    monkeypatch.setattr(
        inscricoes,
        "registrar_resultado_service",
        lambda db, id_inscricao, decisao, modalidade: (SimpleNamespace(), INSCRICAO),
    )

    return TestClient(app)


@pytest.fixture
def mock_resultado(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(inscricoes, "send_selection_result", mock)
    return mock


@pytest.fixture
def mock_marcar(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(inscricoes, "marcar_email_enviado", mock)
    return mock


@pytest.fixture
def mock_planilha(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(inscricoes, "send_spreadsheet_to_committee", mock)
    monkeypatch.setattr(
        inscricoes, "gerar_planilha_inscricoes", lambda **kwargs: b"xlsx"
    )
    return mock


def test_resultado_aprovado_envia_email(client, mock_resultado, mock_marcar):
    resposta = client.post("/inscricoes/1/resultado", json={"decisao": "APROVADO"})

    assert resposta.status_code == 200
    assert resposta.json()["email_enviado"] is True
    mock_resultado.assert_called_once_with(
        "ana@example.com", "Ana Souza", "Cálculo 1", True
    )
    mock_marcar.assert_called_once()


def test_resultado_reprovado_envia_email_de_nao_selecionado(
    client, mock_resultado, mock_marcar
):
    resposta = client.post("/inscricoes/1/resultado", json={"decisao": "REPROVADO"})

    assert resposta.status_code == 200
    mock_resultado.assert_called_once_with(
        "ana@example.com", "Ana Souza", "Cálculo 1", False
    )


def test_falha_no_email_mantem_o_resultado_gravado(
    client, mock_resultado, mock_marcar
):
    mock_resultado.side_effect = RuntimeError("Gmail fora do ar")

    resposta = client.post("/inscricoes/1/resultado", json={"decisao": "APROVADO"})

    assert resposta.status_code == 200
    assert resposta.json()["email_enviado"] is False
    mock_marcar.assert_not_called()


def test_resultado_de_inscricao_inexistente(
    client, mock_resultado, mock_marcar, monkeypatch
):
    def nao_encontrada(db, id_inscricao, decisao, modalidade):
        raise InscricaoNaoEncontradaError

    monkeypatch.setattr(inscricoes, "registrar_resultado_service", nao_encontrada)

    resposta = client.post("/inscricoes/99/resultado", json={"decisao": "APROVADO"})

    assert resposta.status_code == 404
    mock_resultado.assert_not_called()


def test_resultado_exige_professor_autenticado(
    client, mock_resultado, monkeypatch
):
    monkeypatch.setattr(inscricoes, "professor_autenticado", lambda sessao: False)

    resposta = client.post("/inscricoes/1/resultado", json={"decisao": "APROVADO"})

    assert resposta.status_code == 401
    mock_resultado.assert_not_called()


def test_envia_planilha_para_o_destinatario_informado(client, mock_planilha):
    resposta = client.post(
        "/inscricoes/planilha/enviar",
        json={"semestre": "2026/2", "destinatario": "presidente@example.com"},
    )

    assert resposta.status_code == 200
    assert resposta.json() == {
        "enviada": True,
        "destinatario": "presidente@example.com",
    }
    mock_planilha.assert_called_once_with("presidente@example.com", b"xlsx")


def test_envia_planilha_sem_destinatario_configurado(
    client, mock_planilha, monkeypatch
):
    monkeypatch.setattr(
        inscricoes, "get_settings", lambda: SimpleNamespace(COMISSAO_EMAIL="")
    )

    resposta = client.post(
        "/inscricoes/planilha/enviar", json={"semestre": "2026/2"}
    )

    assert resposta.status_code == 400
    mock_planilha.assert_not_called()


def test_falha_no_envio_da_planilha_retorna_erro(client, mock_planilha):
    mock_planilha.side_effect = RuntimeError("Gmail fora do ar")

    resposta = client.post(
        "/inscricoes/planilha/enviar",
        json={"semestre": "2026/2", "destinatario": "presidente@example.com"},
    )

    assert resposta.status_code == 502
