"""
Registro da decisão da comissão sobre uma inscrição.
"""

from datetime import datetime

from sqlalchemy.orm import Session

from backend.database.models import Inscricao, Resultado


class InscricaoNaoEncontradaError(Exception):
    """Não existe inscrição com o id informado."""


def registrar_resultado(
    db: Session,
    id_inscricao: int,
    decisao: str,
    modalidade: str | None = None,
) -> tuple[Resultado, Inscricao]:
    """Cria ou atualiza a decisão de uma inscrição e devolve ambos os registros."""
    inscricao = db.get(Inscricao, id_inscricao)
    if inscricao is None:
        raise InscricaoNaoEncontradaError

    resultado = (
        db.query(Resultado)
        .filter(Resultado.id_inscricao == id_inscricao)
        .first()
    )
    if resultado is None:
        resultado = Resultado(
            id_inscricao=id_inscricao,
            decisao=decisao,
            modalidade=modalidade,
        )
        db.add(resultado)
    else:
        # Decisão alterada: o aluno precisa receber um novo e-mail.
        resultado.decisao = decisao
        resultado.modalidade = modalidade
        resultado.email_enviado = False
        resultado.data_envio = None

    db.commit()
    db.refresh(resultado)
    return resultado, inscricao


def marcar_email_enviado(db: Session, resultado: Resultado) -> None:
    """Registra que o e-mail de resultado foi enviado ao aluno."""
    resultado.email_enviado = True
    resultado.data_envio = datetime.now()
    db.commit()
