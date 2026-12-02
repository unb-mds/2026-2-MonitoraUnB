import logging
from typing import Literal

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.database.database import get_db
from backend.schemas.inscricoes import (
    DadosHistoricoAssinados,
    InscricaoRequest,
    InscricaoRankingResponse,
    InscricaoResponse,
    ProcessoAbertoResponse,
)
from backend.services.auth_service import professor_autenticado
from backend.services.email_notifications import (
    send_registration_confirmation,
    send_selection_result,
    send_spreadsheet_to_committee,
)
from backend.services.inscricoes_service import (
    DisciplinaNaoEncontradaError,
    InscricaoDuplicadaError,
    ProcessoNaoAbertoError,
    ProcessoNaoEncontradoError,
    gerar_planilha_inscricoes,
    ler_token_validacao,
    listar_inscricoes as listar_inscricoes_service,
    obter_processo_aberto as obter_processo_aberto_service,
    registrar_inscricao,
)
from backend.services.resultados_service import (
    InscricaoNaoEncontradaError,
    listar_aprovados_pendentes_email,
    marcar_email_enviado,
    registrar_resultado as registrar_resultado_service,
)

router = APIRouter(
    prefix="/inscricoes",
    tags=["Inscricoes"],
)

logger = logging.getLogger(__name__)


class ResultadoRequest(BaseModel):
    decisao: Literal["APROVADO", "REPROVADO"]
    modalidade: str | None = Field(default=None, max_length=20)


class ResultadoResponse(BaseModel):
    id_inscricao: int
    decisao: str
    email_enviado: bool

class NotificarAprovadosRequest(BaseModel):
    semestre: str = Field(..., pattern=r"^\d{4}/[12]$")
    disciplina: str | None = None

class NotificarAprovadosResponse(BaseModel):
    total_pendentes: int
    enviados: int
    falhas: int

class EnviarPlanilhaRequest(BaseModel):
    semestre: str = Field(..., pattern=r"^\d{4}/[12]$")
    disciplina: str | None = None
    destinatario: str | None = Field(
        default=None,
        max_length=150,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    )


class EnviarPlanilhaResponse(BaseModel):
    enviada: bool
    destinatario: str


def _enviar_confirmacao_inscricao(email: str, nome: str, disciplina: str) -> None:
    """Envia o e-mail de confirmação sem afetar a inscrição já registrada."""
    try:
        send_registration_confirmation(email, nome, disciplina)
    except Exception:
        logger.exception(
            "Não foi possível enviar o e-mail de confirmação da inscrição."
        )


@router.get("/processo-aberto", response_model=ProcessoAbertoResponse)
def consultar_processo_aberto(
    db: Session = Depends(get_db),
) -> ProcessoAbertoResponse:
    try:
        processo = obter_processo_aberto_service(db)
    except SQLAlchemyError as erro:
        db.rollback()
        logger.exception("Erro ao consultar o processo seletivo aberto.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Não foi possível consultar o processo seletivo no banco de dados.",
        ) from erro

    if processo is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Não há processo seletivo aberto para inscrições.",
        )

    return ProcessoAbertoResponse(semestre=processo.semestre)


@router.get("", response_model=list[InscricaoRankingResponse])
def obter_inscricoes(
    request: Request,
    semestre: str = Query(..., pattern=r"^\d{4}/[12]$"),
    db: Session = Depends(get_db),
) -> list[dict]:
    if not professor_autenticado(request.session):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="É necessário autenticar como professor para consultar inscrições.",
        )

    try:
        return listar_inscricoes_service(db=db, semestre=semestre)
    except ProcessoNaoEncontradoError as erro:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Não existe processo seletivo cadastrado para o semestre informado.",
        ) from erro
    except SQLAlchemyError as erro:
        db.rollback()
        logger.exception("Erro ao consultar inscrições no banco de dados.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Não foi possível consultar as inscrições no banco de dados.",
        ) from erro


@router.get("/planilha")
def baixar_planilha_inscricoes(
    request: Request,
    semestre: str = Query(..., pattern=r"^\d{4}/[12]$"),
    disciplina: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> Response:
    if not professor_autenticado(request.session):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="É necessário autenticar como professor para baixar a planilha.",
        )

    try:
        conteudo = gerar_planilha_inscricoes(
            db=db,
            semestre=semestre,
            disciplina=disciplina,
        )
    except ProcessoNaoEncontradoError as erro:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Não existe processo seletivo cadastrado para o semestre informado.",
        ) from erro
    except SQLAlchemyError as erro:
        db.rollback()
        logger.exception("Erro ao gerar planilha de inscrições.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Não foi possível gerar a planilha de inscrições.",
        ) from erro

    nome_arquivo = f"inscricoes-monitoria-{semestre.replace('/', '-')}.xlsx"
    return Response(
        content=conteudo,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{nome_arquivo}"',
        },
    )


@router.post("/planilha/enviar", response_model=EnviarPlanilhaResponse)
def enviar_planilha_comissao(
    dados: EnviarPlanilhaRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> EnviarPlanilhaResponse:
    if not professor_autenticado(request.session):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="É necessário autenticar como professor para enviar a planilha.",
        )

    destinatario = dados.destinatario or getattr(
        get_settings(), "COMISSAO_EMAIL", ""
    )
    if not destinatario:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Informe o e-mail do destinatário ou configure COMISSAO_EMAIL.",
        )

    try:
        conteudo = gerar_planilha_inscricoes(
            db=db,
            semestre=dados.semestre,
            disciplina=dados.disciplina,
        )
    except ProcessoNaoEncontradoError as erro:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Não existe processo seletivo cadastrado para o semestre informado.",
        ) from erro
    except SQLAlchemyError as erro:
        db.rollback()
        logger.exception("Erro ao gerar planilha de inscrições.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Não foi possível gerar a planilha de inscrições.",
        ) from erro

    try:
        send_spreadsheet_to_committee(destinatario, conteudo)
    except Exception as erro:
        logger.exception("Não foi possível enviar a planilha por e-mail.")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Não foi possível enviar o e-mail com a planilha.",
        ) from erro

    return EnviarPlanilhaResponse(enviada=True, destinatario=destinatario)


@router.post("", response_model=InscricaoResponse)
def criar_inscricao(
    dados: InscricaoRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> InscricaoResponse:
    try:
        dados_assinados = ler_token_validacao(dados.token_validacao)
        historico = DadosHistoricoAssinados.model_validate(dados_assinados)
    except (ValueError, ValidationError) as erro:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(erro),
        ) from erro

    if historico.status.strip().upper() != "ATIVO":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Somente estudantes com status acadêmico ATIVO podem se inscrever.",
        )

    if historico.disciplina.situacao.strip().upper() != "APROVADO":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A disciplina precisa estar aprovada no histórico do estudante.",
        )

    try:
        inscricao = registrar_inscricao(
            db=db,
            historico=historico,
            semestre=dados.semestre,
            email=dados.email,
            declaracao_sem_outra_bolsa=dados.declaracao_sem_outra_bolsa,
        )
    except DisciplinaNaoEncontradaError as erro:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="A disciplina ainda não está cadastrada no sistema.",
        ) from erro
    except ProcessoNaoEncontradoError as erro:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Não existe processo seletivo cadastrado para o semestre informado.",
        ) from erro
    except ProcessoNaoAbertoError as erro:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="O processo seletivo informado não está aberto para inscrições.",
        ) from erro
    except InscricaoDuplicadaError as erro:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="O estudante já possui uma inscrição neste processo seletivo.",
        ) from erro
    except SQLAlchemyError as erro:
        db.rollback()
        logger.exception("Erro ao gravar inscrição no banco de dados.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Não foi possível gravar a inscrição no banco de dados.",
        ) from erro

    background_tasks.add_task(
        _enviar_confirmacao_inscricao,
        dados.email,
        historico.aluno,
        inscricao.disciplina.nome,
    )

    return InscricaoResponse(
        status="registrada",
        mensagem="Inscrição registrada com sucesso.",
        coeficiente_candidatura=historico.coeficiente_candidatura,
    )

@router.post("/notificar-aprovados", response_model=NotificarAprovadosResponse)
def notificar_aprovados(
    dados: NotificarAprovadosRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> NotificarAprovadosResponse:
    if not professor_autenticado(request.session):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="É necessário autenticar como professor para enviar os e-mails.",
        )

    try:
        pendentes = listar_aprovados_pendentes_email(
            db=db,
            semestre=dados.semestre,
            disciplina=dados.disciplina,
        )
    except ProcessoNaoEncontradoError as erro:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Não existe processo seletivo cadastrado para o semestre informado.",
        ) from erro
    except SQLAlchemyError as erro:
        db.rollback()
        logger.exception("Erro ao consultar aprovados pendentes de e-mail.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Não foi possível consultar os aprovados no banco de dados.",
        ) from erro

    enviados = 0
    falhas = 0
    for resultado, inscricao in pendentes:
        id_inscricao = inscricao.id_inscricao
        try:
            send_selection_result(
                inscricao.aluno.email,
                inscricao.aluno.nome,
                inscricao.disciplina.nome,
                True,
            )
            marcar_email_enviado(db, resultado)
            enviados += 1
        except Exception:
            db.rollback()
            logger.exception(
                "Não foi possível enviar o e-mail de aprovação para a inscrição %s.",
                id_inscricao,
            )
            falhas += 1

    return NotificarAprovadosResponse(
        total_pendentes=len(pendentes),
        enviados=enviados,
        falhas=falhas,
    )


@router.post("/{id_inscricao}/resultado", response_model=ResultadoResponse)
def registrar_resultado_inscricao(
    id_inscricao: int,
    dados: ResultadoRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> ResultadoResponse:
    if not professor_autenticado(request.session):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="É necessário autenticar como professor para registrar o resultado.",
        )

    try:
        resultado, _ = registrar_resultado_service(
            db, id_inscricao, dados.decisao, dados.modalidade
        )
    except InscricaoNaoEncontradaError as erro:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Inscrição não encontrada.",
        ) from erro
    except SQLAlchemyError as erro:
        db.rollback()
        logger.exception("Erro ao gravar o resultado da inscrição.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Não foi possível gravar o resultado no banco de dados.",
        ) from erro

    return ResultadoResponse(
        id_inscricao=id_inscricao,
        decisao=dados.decisao,
        email_enviado=resultado.email_enviado,
    )
