"""
Assinatura temporária dos dados acadêmicos já validados pelo histórico.
"""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from backend.services.spreadsheet_service import generate_spreadsheet
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import String, case, literal
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.database.models import (
    Aluno,
    Disciplina,
    Inscricao,
    ProcessoSeletivo,
    Resultado,
)
from backend.schemas.inscricoes import DadosHistoricoAssinados

FUSO_BRASILIA = ZoneInfo("America/Sao_Paulo")


def _formatar_data_inscricao_brasilia(data_inscricao: datetime | None) -> str:
    """Formata a data da inscrição no fuso America/Sao_Paulo."""
    if data_inscricao is None:
        return ""

    if data_inscricao.tzinfo is None:
        data_inscricao = data_inscricao.replace(tzinfo=timezone.utc)

    return data_inscricao.astimezone(FUSO_BRASILIA).strftime("%d/%m/%Y %H:%M")


TEMPO_MAXIMO_TOKEN_SEGUNDOS = 15 * 60
TOKEN_SALT = "monitoraunb-validacao-historico"
SEGREDO_LOCAL_DESENVOLVIMENTO = "dev-insecure-session-secret"


class DisciplinaNaoEncontradaError(Exception):
    """A disciplina do histórico ainda não está cadastrada no banco."""


class ProcessoNaoEncontradoError(Exception):
    """Não existe processo seletivo para o semestre solicitado."""


class ProcessoNaoAbertoError(Exception):
    """O processo seletivo existe, mas não está recebendo inscrições."""


class InscricaoDuplicadaError(Exception):
    """O aluno já possui inscrição no processo seletivo informado."""


def _serializador() -> URLSafeTimedSerializer:
    settings = get_settings()
    segredo = settings.SESSION_SECRET or SEGREDO_LOCAL_DESENVOLVIMENTO
    return URLSafeTimedSerializer(segredo, salt=TOKEN_SALT)


def gerar_token_validacao(dados: dict) -> str:
    """Assina os dados extraídos para que o frontend não possa alterá-los."""
    return _serializador().dumps(dados)


def ler_token_validacao(token: str) -> dict:
    """Valida a assinatura e a validade temporal do token recebido."""
    try:
        dados = _serializador().loads(
            token,
            max_age=TEMPO_MAXIMO_TOKEN_SEGUNDOS,
        )
    except SignatureExpired as erro:
        raise ValueError(
            "A validação do histórico expirou. Envie o histórico novamente."
        ) from erro
    except BadSignature as erro:
        raise ValueError(
            "O token de validação é inválido. Envie o histórico novamente."
        ) from erro

    if not isinstance(dados, dict):
        raise ValueError("O conteúdo do token de validação é inválido.")

    return dados


def obter_processo_aberto(db: Session) -> ProcessoSeletivo | None:
    """Retorna o processo seletivo que está recebendo inscrições, se houver."""
    return (
        db.query(ProcessoSeletivo)
        .filter(ProcessoSeletivo.status == "ABERTO")
        .first()
    )


def registrar_inscricao(
    db: Session,
    historico: DadosHistoricoAssinados,
    semestre: str,
    email: str,
    declaracao_sem_outra_bolsa: bool = False,
) -> Inscricao:
    """Localiza os registros relacionados e persiste a inscrição validada."""
    codigo_disciplina = historico.disciplina.codigo.strip().upper()
    disciplina = (
        db.query(Disciplina)
        .filter(Disciplina.codigo == codigo_disciplina)
        .first()
    )
    if disciplina is None:
        raise DisciplinaNaoEncontradaError

    # O bloqueio evita que o processo seja encerrado entre a consulta e a gravação.
    processo = (
        db.query(ProcessoSeletivo)
        .filter(ProcessoSeletivo.semestre == semestre)
        .with_for_update(read=True)
        .first()
    )
    if processo is None:
        raise ProcessoNaoEncontradoError
    if processo.status.strip().upper() != "ABERTO":
        raise ProcessoNaoAbertoError

    aluno_existente = (
        db.query(Aluno)
        .filter(Aluno.matricula == historico.matricula)
        .first()
    )
    if aluno_existente is not None:
        inscricao_existente = (
            db.query(Inscricao)
            .filter(
                Inscricao.id_aluno == aluno_existente.id_aluno,
                Inscricao.id_processo == processo.id_processo,
            )
            .first()
        )
        if inscricao_existente is not None:
            raise InscricaoDuplicadaError
        aluno = aluno_existente
    else:
        aluno = Aluno(
            matricula=historico.matricula,
            nome=historico.aluno,
            email=email,
        )
        db.add(aluno)

    inscricao = Inscricao(
        aluno=aluno,
        disciplina=disciplina,
        processo=processo,
        ira=historico.ira,
        mencao=historico.disciplina.mencao.strip().upper(),
        coeficiente=historico.coeficiente_candidatura,
        declaracao_sem_outra_bolsa=declaracao_sem_outra_bolsa,
    )
    db.add(inscricao)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()

        # A restrição do banco também protege contra duas requisições simultâneas.
        aluno_atual = (
            db.query(Aluno)
            .filter(Aluno.matricula == historico.matricula)
            .first()
        )
        if aluno_atual is not None:
            inscricao_atual = (
                db.query(Inscricao)
                .filter(
                    Inscricao.id_aluno == aluno_atual.id_aluno,
                    Inscricao.id_processo == processo.id_processo,
                )
                .first()
            )
            if inscricao_atual is not None:
                raise InscricaoDuplicadaError
        raise
    except SQLAlchemyError:
        db.rollback()
        raise

    return inscricao


def listar_inscricoes(db: Session, semestre: str) -> list[dict]:
    """Lista inscrições do semestre com os dados usados pelo ranking."""
    processo = (
        db.query(ProcessoSeletivo)
        .filter(ProcessoSeletivo.semestre == semestre)
        .first()
    )
    if processo is None:
        raise ProcessoNaoEncontradoError

    situacao = case(
        (Resultado.id_resultado.is_(None), "pendente"),
        (Resultado.decisao == "APROVADO", "aprovado"),
        (Resultado.decisao == "REPROVADO", "reprovado"),
        else_="pendente",
    ).label("status")

    linhas = (
        db.query(
            Inscricao.id_inscricao.label("id"),
            Aluno.nome.label("nome"),
            Disciplina.nome.label("disciplina"),
            literal(None, type_=String()).label("professor"),
            Inscricao.ira.label("ira"),
            Inscricao.coeficiente.label("coef"),
            situacao,
        )
        .join(Aluno, Inscricao.id_aluno == Aluno.id_aluno)
        .join(Disciplina, Inscricao.id_disciplina == Disciplina.id)
        .outerjoin(Resultado, Resultado.id_inscricao == Inscricao.id_inscricao)
        .filter(Inscricao.id_processo == processo.id_processo)
        .order_by(Inscricao.coeficiente.desc())
        .all()
    )

    return [dict(linha._mapping) for linha in linhas]


ROTULOS_STATUS_PLANILHA = {
    "pendente": "Pendente",
    "aprovado": "Aprovado",
    "reprovado": "Reprovado",
}


def gerar_planilha_inscricoes(
    db: Session,
    semestre: str,
    disciplina: str | None = None,
) -> bytes:
    """Consulta as inscrições do semestre no banco e gera a planilha .xlsx."""
    processo = (
        db.query(ProcessoSeletivo)
        .filter(ProcessoSeletivo.semestre == semestre)
        .first()
    )
    if processo is None:
        raise ProcessoNaoEncontradoError

    situacao = case(
        (Resultado.id_resultado.is_(None), "pendente"),
        (Resultado.decisao == "APROVADO", "aprovado"),
        (Resultado.decisao == "REPROVADO", "reprovado"),
        else_="pendente",
    ).label("status")

    consulta = (
        db.query(
            Aluno.nome.label("nome"),
            Aluno.matricula.label("matricula"),
            Aluno.email.label("email"),
            Disciplina.codigo.label("codigo_disciplina"),
            Disciplina.nome.label("disciplina"),
            Inscricao.ira.label("ira"),
            Inscricao.mencao.label("mencao"),
            Inscricao.coeficiente.label("coeficiente"),
            situacao,
            Resultado.modalidade.label("modalidade"),
            Inscricao.declaracao_sem_outra_bolsa.label("declaracao_sem_outra_bolsa"),
            Inscricao.data_inscricao.label("data_inscricao"),
        )
        .join(Aluno, Inscricao.id_aluno == Aluno.id_aluno)
        .join(Disciplina, Inscricao.id_disciplina == Disciplina.id)
        .outerjoin(Resultado, Resultado.id_inscricao == Inscricao.id_inscricao)
        .filter(Inscricao.id_processo == processo.id_processo)
    )

    if disciplina and disciplina.strip():
        consulta = consulta.filter(Disciplina.nome == disciplina.strip())

    linhas = consulta.order_by(
        Inscricao.coeficiente.desc(),
        Inscricao.ira.desc(),
    ).all()

    headers = [
        "Posição",
        "Nome completo",
        "Matrícula",
        "E-mail",
        "Código",
        "Disciplina",
        "IRA",
        "Menção",
        "Coeficiente",
        "Situação",
        "Modalidade",
        "Sem outra bolsa",
        "Data da inscrição",
    ]

    rows = [
        [
            indice,
            linha.nome,
            linha.matricula,
            linha.email,
            linha.codigo_disciplina,
            linha.disciplina,
            float(linha.ira),
            linha.mencao,
            float(linha.coeficiente),
            ROTULOS_STATUS_PLANILHA.get(linha.status, "Pendente"),
            linha.modalidade or "",
            "Sim" if linha.declaracao_sem_outra_bolsa else "Não",
            _formatar_data_inscricao_brasilia(linha.data_inscricao),
        ]
        for indice, linha in enumerate(linhas, start=1)
    ]

    titulo_aba = f"Inscricoes {semestre.replace('/', '-')}"
    return generate_spreadsheet(headers=headers, rows=rows, sheet_title=titulo_aba)
