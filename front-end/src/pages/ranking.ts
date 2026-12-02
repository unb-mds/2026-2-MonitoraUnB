import {
    baixarPlanilhaInscricoes,
    listarInscricoes,
    notificarAprovados,
    obterProcessoAberto,
    registrarResultadoInscricao,
    type DecisaoResultado,
} from "../services/inscricao.js";
import type { InscricaoRanking, StatusInscricao } from "../types/inscricao-ranking.js";
import {
    animarTrocaLista,
    aplicarStaggerLinhas,
    definirBotaoLoading,
    flashBotaoOk,
    iniciarReveals,
    preencherSkeletonTabela,
} from "../utils/animacoes.js";

type LinhaVisivel = {
    pos: number;
    item: InscricaoRanking;
};

let semestreAtual = "";
const inscricoes: InscricaoRanking[] = [];

const selDisciplina = document.getElementById("filtro-disciplina") as HTMLSelectElement;
const selOrdenar = document.getElementById("ordenar") as HTMLSelectElement;
const corpo = document.getElementById("ranking-corpo") as HTMLTableSectionElement;
const contador = document.getElementById("contador") as HTMLParagraphElement;
const btnBaixar = document.getElementById("btn-baixar") as HTMLButtonElement;
const btnEmail = document.getElementById("btn-email") as HTMLButtonElement;
const rankingCard = document.querySelector(".ranking-tabela") as HTMLElement | null;
const statTotal = document.getElementById("stat-total");
const statPendente = document.getElementById("stat-pendente");
const statAprovado = document.getElementById("stat-aprovado");
const statReprovado = document.getElementById("stat-reprovado");
const painelSubtitulo = document.getElementById("painel-subtitulo");

/** Linhas que estão aparecendo agora (usadas na planilha). */
let visiveis: LinhaVisivel[] = [];
let enviandoEmails = false;

const ROTULOS: Record<StatusInscricao, string> = {
    pendente: "Pendente",
    aprovado: "Aprovado",
    reprovado: "Recusado",
};

function fmt(n: number): string {
    return n.toFixed(2).replace(".", ",");
}

function unicos(lista: string[]): string[] {
    return lista
        .filter((v, i) => lista.indexOf(v) === i)
        .sort((a, b) => a.localeCompare(b, "pt-BR"));
}

function preencherDisciplinas(): void {
    const nomes = unicos(inscricoes.map((i) => i.disciplina));
    const todas = document.createElement("option");
    todas.value = "";
    todas.textContent = "Todas as disciplinas";
    selDisciplina.replaceChildren(todas);

    nomes.forEach((nome) => {
        const opcao = document.createElement("option");
        opcao.value = nome;
        opcao.textContent = nome;
        selDisciplina.append(opcao);
    });
}

function filtradas(): InscricaoRanking[] {
    return inscricoes.filter(
        (i) => !selDisciplina.value || i.disciplina === selDisciplina.value,
    );
}

function porRanking(a: InscricaoRanking, b: InscricaoRanking): number {
    return b.ira - a.ira || b.coef - a.coef;
}

function escaparHtml(valor: string): string {
    return valor.replace(/[&<>"']/g, (caractere) => {
        const entidades: Record<string, string> = {
            "&": "&amp;",
            "<": "&lt;",
            ">": "&gt;",
            '"': "&quot;",
            "'": "&#39;",
        };
        return entidades[caractere];
    });
}

function atualizarBotaoEmail(lista: InscricaoRanking[]): void {
  if (enviandoEmails) {
    btnEmail.disabled = true;
    return;
  }
  const haAprovados = lista.some((i) => i.status === "aprovado");
  btnEmail.disabled = !semestreAtual || !haAprovados;
}

function atualizarStats(lista: InscricaoRanking[]): void {
  const pendentes = lista.filter((i) => i.status === "pendente").length;
  const aprovados = lista.filter((i) => i.status === "aprovado").length;
  const reprovados = lista.filter((i) => i.status === "reprovado").length;

  if (statTotal) statTotal.textContent = String(lista.length);
  if (statPendente) statPendente.textContent = String(pendentes);
  if (statAprovado) statAprovado.textContent = String(aprovados);
  if (statReprovado) statReprovado.textContent = String(reprovados);

  if (painelSubtitulo) {
    painelSubtitulo.textContent = selDisciplina.value
      ? `${selDisciplina.value} — ranking filtrado`
      : "Ranking de candidatos às monitorias";
  }

  atualizarBotaoEmail(lista);
}

function aplicarStatusNaLinha(
    linha: HTMLTableRowElement,
    status: StatusInscricao,
): void {
    linha.classList.remove("aprovado", "reprovado");
    if (status !== "pendente") {
        linha.classList.add(status);
    }

    const situacao = linha.querySelector(".situacao");
    if (situacao) {
        situacao.textContent = ROTULOS[status];
    }

    const btnAprovar = linha.querySelector<HTMLButtonElement>(".btn-aprovar");
    const btnReprovar = linha.querySelector<HTMLButtonElement>(".btn-reprovar");

    btnAprovar?.setAttribute("aria-pressed", String(status === "aprovado"));
    btnReprovar?.setAttribute("aria-pressed", String(status === "reprovado"));
}

function desenhar(comTransicao = false): void {
    const lista = filtradas();
    atualizarStats(lista);

    // posição no ranking (por IRA) dentro do filtro atual
    const posicao: Record<number, number> = {};
    lista
        .slice()
        .sort(porRanking)
        .forEach((i, idx) => {
            posicao[i.id] = idx + 1;
        });

    const ordenada = lista.slice().sort(
        selOrdenar.value === "alfabetica"
            ? (a, b) => a.nome.localeCompare(b.nome, "pt-BR")
            : porRanking,
    );

    contador.textContent =
        lista.length + (lista.length === 1 ? " candidato" : " candidatos");

    visiveis = ordenada.map((i) => ({ pos: posicao[i.id], item: i }));
    btnBaixar.disabled = !ordenada.length;

    if (comTransicao && rankingCard) {
        animarTrocaLista(rankingCard);
    }

    if (!ordenada.length) {
        corpo.innerHTML =
            '<tr><td colspan="8" class="vazio">Nenhuma inscrição encontrada.</td></tr>';
        return;
    }

    corpo.innerHTML = ordenada
        .map(
            (i, indice) =>
                `<tr class="${i.status === "pendente" ? "" : i.status}${indice === 0 ? " anim-linha-topo" : ""}" data-id="${i.id}">` +
                `<td>${posicao[i.id]}</td>` +
                `<td>${escaparHtml(i.nome)}</td>` +
                `<td>${escaparHtml(i.disciplina)}</td>` +
                `<td>${escaparHtml(i.professor ?? "Não informado")}</td>` +
                `<td>${fmt(i.ira)}</td>` +
                `<td>${fmt(i.coef)}</td>` +
                `<td><span class="situacao">${ROTULOS[i.status]}</span></td>` +
                `<td><div class="botoes-acao">` +
                `<button type="button" class="btn-acao btn-aprovar" data-acao="aprovado" aria-pressed="${i.status === "aprovado"}">Aprovar</button>` +
                `<button type="button" class="btn-acao btn-reprovar" data-acao="reprovado" aria-pressed="${i.status === "reprovado"}">Recusar</button>` +
                `</div></td>` +
                `</tr>`,
        )
        .join("");

    aplicarStaggerLinhas(corpo.querySelectorAll("tr"));
}

async function baixarPlanilha(): Promise<void> {
    if (!visiveis.length || !semestreAtual) return;

    const textoOriginal = btnBaixar.textContent ?? "↓ Baixar planilha";
    definirBotaoLoading(btnBaixar, true, "Baixando...");

    try {
        const disciplina = selDisciplina.value || undefined;
        const blob = await baixarPlanilhaInscricoes(semestreAtual, disciplina);

        const hoje = new Date().toISOString().slice(0, 10);
        const escopo = disciplina
            ? disciplina
                .toLowerCase()
                .replace(/[^a-z0-9]+/g, "-")
                .replace(/^-|-$/g, "")
            : "todas-as-disciplinas";

        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");

        a.href = url;
        a.download = `ranking-monitoria-${escopo}-${hoje}.xlsx`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);

        definirBotaoLoading(btnBaixar, false);
        btnBaixar.textContent = textoOriginal;
        btnBaixar.disabled = !visiveis.length;
        flashBotaoOk(btnBaixar);
    } catch (erro) {
        const mensagem = erro instanceof Error
            ? erro.message
            : "Não foi possível baixar a planilha.";
        alert(mensagem);
        definirBotaoLoading(btnBaixar, false);
        btnBaixar.textContent = textoOriginal;
        btnBaixar.disabled = !visiveis.length;
    }
}

async function enviarEmailAprovados(): Promise<void> {
    const listaAtual = filtradas();
    const totalAprovados = listaAtual.filter((i) => i.status === "aprovado").length;
    if (!semestreAtual || totalAprovados === 0 || enviandoEmails) return;

    const disciplina = selDisciplina.value || undefined;
    const escopo = disciplina
        ? `da disciplina "${disciplina}"`
        : "de todas as disciplinas";
    const confirmou = confirm(
        `Enviar e-mail de aprovação para os candidatos aprovados ${escopo} que ainda não foram notificados?`,
    );
    if (!confirmou) return;

    const textoOriginal = btnEmail.textContent ?? "✉ Enviar e-mail aos aprovados";
    enviandoEmails = true;
    definirBotaoLoading(btnEmail, true, "Enviando...");

    try {
        const resultado = await notificarAprovados(semestreAtual, disciplina);

        definirBotaoLoading(btnEmail, false);
        btnEmail.textContent = textoOriginal;

        if (resultado.total_pendentes === 0) {
            alert("Todos os candidatos aprovados deste filtro já receberam o e-mail.");
        } else if (resultado.falhas === 0) {
            flashBotaoOk(btnEmail);
            alert(
                `${resultado.enviados} ${resultado.enviados === 1 ? "e-mail enviado" : "e-mails enviados"} com sucesso.`,
            );
        } else {
            alert(
                `Envio concluído com falhas: ${resultado.enviados} enviado(s) e ${resultado.falhas} falha(s). Verifique as configurações de SMTP no .env.`,
            );
        }
    } catch (erro) {
        const mensagem = erro instanceof Error
            ? erro.message
            : "Não foi possível enviar os e-mails aos aprovados.";
        alert(mensagem);
        definirBotaoLoading(btnEmail, false);
        btnEmail.textContent = textoOriginal;
    } finally {
        enviandoEmails = false;
        atualizarBotaoEmail(filtradas());
    }
}

function ehStatusInscricao(valor: string | undefined): valor is StatusInscricao {
    return valor === "pendente" || valor === "aprovado" || valor === "reprovado";
}

function exibirErroCarregamento(mensagem: string): void {
    contador.textContent = "Não foi possível carregar as inscrições.";
    btnBaixar.disabled = true;
    btnEmail.disabled = true;

    const linha = document.createElement("tr");
    const celula = document.createElement("td");
    celula.colSpan = 8;
    celula.className = "vazio";
    celula.textContent = mensagem;
    linha.append(celula);
    corpo.replaceChildren(linha);
}

async function carregarInscricoes(): Promise<void> {
    contador.textContent = "Carregando inscrições...";
    btnBaixar.disabled = true;
    btnEmail.disabled = true;
    preencherSkeletonTabela(corpo, 8, 6);

    try {
        const { semestre } = await obterProcessoAberto();
        semestreAtual = semestre;
        inscricoes.length = 0;
        inscricoes.push(...await listarInscricoes(semestre));
        preencherDisciplinas();
        desenhar(true);
    } catch (erro) {
        const mensagem = erro instanceof Error
            ? erro.message
            : "Não foi possível carregar as inscrições.";
        exibirErroCarregamento(mensagem);
    }
}

selDisciplina.addEventListener("change", () => desenhar(true));
btnBaixar.addEventListener("click", baixarPlanilha);
btnEmail.addEventListener("click", enviarEmailAprovados);
selOrdenar.addEventListener("change", () => desenhar(true));

function statusParaDecisao(status: StatusInscricao): DecisaoResultado | null {
    if (status === "aprovado") return "APROVADO";
    if (status === "reprovado") return "REPROVADO";
    return null;
}

corpo.addEventListener("click", (e) => {
    const alvo = e.target;
    if (!(alvo instanceof Element)) return;

    const botao = alvo.closest(".btn-acao");
    if (!(botao instanceof HTMLButtonElement)) return;

    const linha = botao.closest("tr");
    if (!linha) return;

    const id = Number(linha.dataset.id);
    const acao = botao.dataset.acao;
    if (!ehStatusInscricao(acao)) return;

    const inscricao = inscricoes.find((i) => i.id === id);
    if (!inscricao || inscricao.status === acao) return;

    const decisao = statusParaDecisao(acao);
    if (!decisao) return;

    const botoes = linha.querySelectorAll<HTMLButtonElement>(".btn-acao");
    botoes.forEach((b) => {
        b.disabled = true;
    });

    void (async () => {
        try {
            await registrarResultadoInscricao(id, decisao);
            inscricao.status = acao;
            aplicarStatusNaLinha(linha, acao);
            atualizarStats(filtradas());
        } catch (erro) {
            const mensagem = erro instanceof Error
                ? erro.message
                : "Não foi possível registrar o resultado da inscrição.";
            alert(mensagem);
        } finally {
            botoes.forEach((b) => {
                b.disabled = false;
            });
        }
    })();
});

iniciarReveals();
void carregarInscricoes();
