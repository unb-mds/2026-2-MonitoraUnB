import { enviarInscricao } from "../services/inscricao.js";
import { lerInscricao } from "../utils/storage.js";
import { formatarIra } from "../utils/validadores.js";
import {
  iniciarReveals,
  prefereMenosMovimentoAgora,
  reiniciarAnimacaoClasse,
} from "../utils/animacoes.js";

function definirTexto(id: string, valor: string): void {
  const elemento = document.getElementById(id);
  if (elemento) elemento.textContent = valor;
}

function definirStatus(
  mensagem: string,
  estado: "padrao" | "carregando" | "erro" = "padrao",
): void {
  const elemento = document.getElementById("status");
  if (!elemento) return;
  elemento.textContent = mensagem;
  if (estado === "padrao") {
    elemento.removeAttribute("data-estado");
  } else {
    elemento.setAttribute("data-estado", estado);
  }
  if (!prefereMenosMovimentoAgora()) {
    reiniciarAnimacaoClasse(elemento, "anim-fade-in");
  }
}

function animarNumero(id: string, valor: number): void {
  const elemento = document.getElementById(id);
  if (!elemento) return;
  const alvo = elemento;

  if (prefereMenosMovimentoAgora()) {
    alvo.textContent = valor.toFixed(2).replace(".", ",");
    return;
  }

  const inicio = performance.now();
  const duracao = 650;

  function quadro(agora: number): void {
    const progresso = Math.min((agora - inicio) / duracao, 1);
    const atual = valor * progresso;
    alvo.textContent = atual.toFixed(2).replace(".", ",");
    if (progresso < 1) requestAnimationFrame(quadro);
  }

  requestAnimationFrame(quadro);
}

function iniciar(): void {
  const dados = lerInscricao();

  if (!dados) {
    window.location.href = "inscricao.html";
    return;
  }

  definirTexto("aluno", dados.aluno);
  definirTexto("matricula", dados.matricula);
  definirTexto("email", dados.email);
  definirTexto("semestre", dados.semestre);
  definirTexto("disciplina", `${dados.disciplina} — ${dados.disciplinaNome}`);
  definirTexto("professor", dados.professor || "Não informado");
  definirTexto("ira", formatarIra(dados.ira));
  animarNumero("coeficiente", dados.coeficienteCandidatura);

  const botaoEnviar = document.getElementById("enviar");
  const checkbox = document.getElementById("confirmo-dados");
  if (!(botaoEnviar instanceof HTMLAnchorElement)) return;

  botaoEnviar.addEventListener("click", async (evento) => {
    evento.preventDefault();
    if (botaoEnviar.getAttribute("aria-disabled") === "true") return;

    if (checkbox instanceof HTMLInputElement && !checkbox.checked) {
      definirStatus("Confirme os dados antes de enviar.", "erro");
      checkbox.focus();
      return;
    }

    botaoEnviar.setAttribute("aria-disabled", "true");
    botaoEnviar.textContent = "Enviando...";
    definirStatus("Enviando...", "carregando");

    try {
      await enviarInscricao(dados);
      definirStatus("Inscrição registrada. Redirecionando...");
      window.location.href = "solicitacao-registrada.html";
    } catch (erro) {
      botaoEnviar.setAttribute("aria-disabled", "false");
      botaoEnviar.textContent = "Confirmar e Enviar";
      definirStatus(
        erro instanceof Error ? erro.message : "Erro ao enviar. Tente novamente.",
        "erro",
      );
    }
  });
}

iniciar();
iniciarReveals();
