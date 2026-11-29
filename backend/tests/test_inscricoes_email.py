from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.routers import inscricoes
from backend.services.inscricoes_service import InscricaoDuplicadaError

PAYLOAD = {
    "token_validacao": "token-de-teste",
    "semestre": "2026/2",
    "email": "ana@example.com",
    "declaracao_sem_outra_bolsa": True,
}

HISTORICO_VALIDADO = {
    "aluno": "Ana Souza",
    "matricula": "123456789",
    "ira": 4.5,
    "status": "ATIVO",
    "disciplina": {
        "codigo": "CIC0004",
        "nome": "Cálculo 1",
        "mencao": "SS",
        "situacao": "APROVADO",
        "periodo": "2025/1",
        "coef_mencao": 5,
    },
    "coeficiente_candidatura": 4.8,
}


@pytest.fixture
def client(monkeypatch):
    """Cliente de teste com banco, token e envio de e-mail simulados."""
    app = FastAPI()
    app.include_router(inscricoes.router)
    app.dependency_overrides[inscricoes.get_db] = lambda: MagicMock()

    monkeypatch.setattr(
        inscricoes, "ler_token_validacao", lambda token: HISTORICO_VALIDADO
    )
    monkeypatch.setattr(
        inscricoes,
        "registrar_inscricao",
        lambda **kwargs: SimpleNamespace(
            disciplina=SimpleNamespace(nome="Cálculo 1")
        ),
    )

    return TestClient(app)


@pytest.fixture
def mock_email(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(inscricoes, "send_registration_confirmation", mock)
    return mock


def test_inscricao_envia_email_de_confirmacao(client, mock_email):
    resposta = client.post("/inscricoes", json=PAYLOAD)

    assert resposta.status_code == 200
    assert resposta.json()["status"] == "registrada"
    mock_email.assert_called_once_with("ana@example.com", "Ana Souza", "Cálculo 1")


def test_falha_no_email_nao_desfaz_a_inscricao(client, mock_email):
    mock_email.side_effect = RuntimeError("Gmail fora do ar")

    resposta = client.post("/inscricoes", json=PAYLOAD)

    assert resposta.status_code == 200
    assert resposta.json()["status"] == "registrada"
    mock_email.assert_called_once()


def test_inscricao_duplicada_nao_envia_email(client, mock_email, monkeypatch):
    def duplicada(**kwargs):
        raise InscricaoDuplicadaError

    monkeypatch.setattr(inscricoes, "registrar_inscricao", duplicada)

    resposta = client.post("/inscricoes", json=PAYLOAD)

    assert resposta.status_code == 409
    mock_email.assert_not_called()


def test_token_invalido_nao_envia_email(client, mock_email, monkeypatch):
    def token_invalido(token):
        raise ValueError("O token de validação é inválido.")

    monkeypatch.setattr(inscricoes, "ler_token_validacao", token_invalido)

    resposta = client.post("/inscricoes", json=PAYLOAD)

    assert resposta.status_code == 401
    mock_email.assert_not_called()
