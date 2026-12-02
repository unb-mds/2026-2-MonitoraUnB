import type { DadosHistorico, DadosInscricao } from "../types/dados-inscricao.js";
import type { InscricaoRanking } from "../types/inscricao-ranking.js";

const API_BASE = "/api";

export type DisciplinaCatalogo = {
    id: number;
    codigo: string;
    nome: string;
};

async function obterDetalheErro(resposta: Response, padrao: string): Promise<string> {
    try {
        const erro = await resposta.json() as { detail?: unknown };
        if (typeof erro.detail === "string" && erro.detail.trim()) return erro.detail;
    } catch {
        // A API pode responder sem JSON.
    }
    return padrao;
}

// RF-03: extrair os dados do PDF do histórico.
export async function extrairDadosHistorico(
    arquivo: File,
    disciplina: string,
    matricula: string,
): Promise<DadosHistorico> {

    const formulario = new FormData();
    formulario.append("arquivo", arquivo);
    formulario.append("disciplina", disciplina);
    formulario.append("matricula", matricula);

    const resposta = await fetch(
        `${API_BASE}/historico`,
        {
            method: "POST",
            body: formulario
        }
    );

    if (!resposta.ok) {
        throw new Error(await obterDetalheErro(resposta, "Não foi possível ler o histórico."));
    }

    return await resposta.json() as DadosHistorico;
}

// RF-07: registrar a inscrição.
export async function enviarInscricao(dados: DadosInscricao): Promise<string> {
    const resposta = await fetch(`${API_BASE}/inscricoes`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            token_validacao: dados.tokenValidacao,
            semestre: dados.semestre,
            email: dados.email,
            professor: dados.professor || null,
            declaracao_sem_outra_bolsa: dados.declaracaoSemOutraBolsa,
        }),
    });

    if (!resposta.ok) {
        throw new Error(await obterDetalheErro(resposta, "Não foi possível validar a inscrição."));
    }

    const resultado = await resposta.json() as { mensagem?: unknown };
    return typeof resultado.mensagem === "string"
        ? resultado.mensagem
        : "Os dados da inscrição foram validados pela API.";
}

export async function obterProcessoAberto(): Promise<{ semestre: string }> {
    const resposta = await fetch(`${API_BASE}/inscricoes/processo-aberto`);

    if (!resposta.ok) {
        throw new Error(
            await obterDetalheErro(
                resposta,
                "Não há processo seletivo aberto para inscrições.",
            ),
        );
    }

    return await resposta.json() as { semestre: string };
}

export async function buscarDisciplinasCatalogo(termo: string): Promise<DisciplinaCatalogo[]> {
    const consulta = termo.trim();

    const porNome = new URL(`${API_BASE}/disciplinas`, window.location.origin);
    porNome.searchParams.set("page", "1");
    porNome.searchParams.set("per_page", "12");
    if (consulta) {
        porNome.searchParams.set("nome", consulta);
    }

    const respostaPorNome = await fetch(porNome);
    if (!respostaPorNome.ok) {
        throw new Error(await obterDetalheErro(respostaPorNome, "Não foi possível carregar as disciplinas."));
    }

    const dadosPorNome = await respostaPorNome.json() as { items?: unknown };
    const itensPorNome = Array.isArray(dadosPorNome.items) ? dadosPorNome.items : [];
    const disciplinasPorNome = itensPorNome as DisciplinaCatalogo[];

    if (disciplinasPorNome.length > 0 || !consulta) {
        return disciplinasPorNome;
    }

    const porCodigo = new URL(`${API_BASE}/disciplinas`, window.location.origin);
    porCodigo.searchParams.set("page", "1");
    porCodigo.searchParams.set("per_page", "12");
    porCodigo.searchParams.set("codigo", consulta.toUpperCase());

    const respostaPorCodigo = await fetch(porCodigo);
    if (!respostaPorCodigo.ok) {
        throw new Error(await obterDetalheErro(respostaPorCodigo, "Não foi possível carregar as disciplinas."));
    }

    const dadosPorCodigo = await respostaPorCodigo.json() as { items?: unknown };
    return Array.isArray(dadosPorCodigo.items)
        ? dadosPorCodigo.items as DisciplinaCatalogo[]
        : [];
}


// Consulta as inscrições de um semestre para a área do professor.
export async function listarInscricoes(semestre: string): Promise<InscricaoRanking[]> {
    const url = new URL(`${API_BASE}/inscricoes`, window.location.origin);
    url.searchParams.set("semestre", semestre);

    const resposta = await fetch(url, {
        method: "GET",
        credentials: "include",
    });

    if (!resposta.ok) {
        throw new Error(await obterDetalheErro(resposta, "Não foi possível carregar as inscrições."));
    }

    const resultado: unknown = await resposta.json();
    if (!Array.isArray(resultado)) {
        throw new Error("A API retornou um formato inválido para as inscrições.");
    }

    return resultado as InscricaoRanking[];
}

// Baixa a planilha .xlsx gerada pelo backend com as inscrições do semestre.
export async function baixarPlanilhaInscricoes(
    semestre: string,
    disciplina?: string,
): Promise<Blob> {
    const url = new URL(`${API_BASE}/inscricoes/planilha`, window.location.origin);
    url.searchParams.set("semestre", semestre);
    if (disciplina) {
        url.searchParams.set("disciplina", disciplina);
    }

    const resposta = await fetch(url, {
        method: "GET",
        credentials: "include",
    });

    if (!resposta.ok) {
        throw new Error(
            await obterDetalheErro(resposta, "Não foi possível baixar a planilha."),
        );
    }

    return await resposta.blob();
}

export type DecisaoResultado = "APROVADO" | "REPROVADO";

/** Persiste a decisão (aprovar/recusar) de uma inscrição no ranking. */
export async function registrarResultadoInscricao(
    idInscricao: number,
    decisao: DecisaoResultado,
    modalidade?: string | null,
): Promise<{ id_inscricao: number; decisao: string; email_enviado: boolean }> {
    const resposta = await fetch(`${API_BASE}/inscricoes/${idInscricao}/resultado`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            decisao,
            modalidade: modalidade ?? null,
        }),
    });

    if (!resposta.ok) {
        throw new Error(
            await obterDetalheErro(
                resposta,
                "Não foi possível registrar o resultado da inscrição.",
            ),
        );
    }

    return await resposta.json() as {
        id_inscricao: number;
        decisao: string;
        email_enviado: boolean;
    };
}

export type NotificarAprovadosResponse = {
    total_pendentes: number;
    enviados: number;
    falhas: number;
};

/** Envia e-mail de aprovação em lote aos candidatos aprovados ainda não notificados. */
export async function notificarAprovados(
    semestre: string,
    disciplina?: string,
): Promise<NotificarAprovadosResponse> {
    const resposta = await fetch(`${API_BASE}/inscricoes/notificar-aprovados`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            semestre,
            disciplina: disciplina ?? null,
        }),
    });

    if (!resposta.ok) {
        throw new Error(
            await obterDetalheErro(
                resposta,
                "Não foi possível enviar os e-mails aos aprovados.",
            ),
        );
    }

    return await resposta.json() as NotificarAprovadosResponse;
}
