import {
  extrairDadosHistorico,
  obterProcessoAberto,
} from "../services/inscricao.js";
import { salvarInscricao, salvarMotivo } from "../utils/storage.js";
import { ehPdf } from "../utils/validadores.js";
import {
  iniciarReveals,
  prefereMenosMovimentoAgora,
  reiniciarAnimacaoClasse,
} from "../utils/animacoes.js";
const inputHistorico = document.getElementById("historico") as HTMLInputElement;
const campoEmail = document.getElementById("email") as HTMLInputElement;
const campoDisciplina = document.getElementById("disciplina") as HTMLInputElement;
const campoProfessor = document.getElementById("professor") as HTMLInputElement;
const campoMatricula = document.getElementById("matricula") as HTMLInputElement;
const campoConcordo = document.getElementById("concordo") as HTMLInputElement;
const botaoContinuar = document.getElementById("continuar") as HTMLAnchorElement;
const uploadZona = document.getElementById("upload-zona");
const uploadVazio = document.getElementById("upload-vazio");
const uploadOk = document.getElementById("upload-ok");
const uploadNome = document.getElementById("upload-nome");
const uploadDetalhe = document.getElementById("upload-detalhe");
const textoOriginalBotao = botaoContinuar.textContent ?? "Continuar →";
const formCard = document.querySelector(".form-card");

function formatarTamanho(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function atualizarUploadUI(): void {
  const arquivo = inputHistorico.files?.[0];

  if (!arquivo || !uploadZona || !uploadVazio || !uploadOk) return;

  uploadZona.classList.add("carregado");
  uploadVazio.hidden = true;
  uploadOk.hidden = false;

  if (uploadNome) uploadNome.textContent = arquivo.name;
  if (uploadDetalhe) {
    uploadDetalhe.textContent = `${formatarTamanho(arquivo.size)} · PDF`;
  }

  if (!prefereMenosMovimentoAgora()) {
    reiniciarAnimacaoClasse(uploadZona, "anim-fade-in");
  }
}

function mostrarErro(mensagem: string): void {
  let elemento = document.getElementById("mensagem-erro");

  if (!elemento) {
    elemento = document.createElement("p");
    elemento.id = "mensagem-erro";
    elemento.className = "erro";
    const acoes = botaoContinuar.closest(".form-acoes");
    if (acoes) {
      acoes.before(elemento);
    } else {
      botaoContinuar.before(elemento);
    }
  }

  elemento.textContent = mensagem;
  elemento.classList.add("anim-fade-in");
}

function limparErro(): void {
  document.getElementById("mensagem-erro")?.remove();
}

function definirCarregando(carregando: boolean): void {
  botaoContinuar.setAttribute("aria-disabled", carregando ? "true" : "false");
  botaoContinuar.textContent = carregando ? "Lendo histórico..." : textoOriginalBotao;
  uploadZona?.classList.toggle("lendo", carregando);
  formCard?.classList.toggle("processando", carregando);
}

function marcarCampoInvalido(
  campo: HTMLElement | null | undefined,
  comShake = true,
): void {
  if (!campo) return;
  campo.classList.add("invalido");
  if (comShake && !prefereMenosMovimentoAgora()) {
    reiniciarAnimacaoClasse(campo, "anim-shake");
  }
}

function limparCamposInvalidos(): void {
  document.querySelectorAll(".invalido").forEach((el) => el.classList.remove("invalido"));
}

function campoContainer(input: HTMLElement): HTMLElement | null {
  return input.closest(".campo, .campo-check");
}

function disciplinaNaoEncontrada(mensagem: string): boolean {
  return /n[aã]o foi encontrada/i.test(mensagem);
}

inputHistorico.addEventListener("change", () => {
  limparErro();
  limparCamposInvalidos();
  atualizarUploadUI();
});

[campoEmail, campoDisciplina, campoProfessor, campoMatricula, campoConcordo].forEach((campo) => {
  campo.addEventListener("input", limparCamposInvalidos);
  campo.addEventListener("change", limparCamposInvalidos);
});

botaoContinuar.addEventListener("click", async (evento) => {
  evento.preventDefault();
  if (botaoContinuar.getAttribute("aria-disabled") === "true") return;
  limparErro();
  limparCamposInvalidos();

  const arquivo = inputHistorico.files?.[0];
  const codigo = campoDisciplina.value.trim().toUpperCase();

  if (!campoEmail.value.trim() || !campoEmail.checkValidity()) {
    mostrarErro("Informe um e-mail válido.");
    marcarCampoInvalido(campoContainer(campoEmail));
    campoEmail.focus();
    return;
  }
  if (!arquivo) {
    mostrarErro("Envie o seu histórico em PDF.");
    marcarCampoInvalido(campoContainer(inputHistorico));
    return;
  }
  if (!ehPdf(arquivo)) {
    mostrarErro("O histórico precisa estar em formato PDF.");
    marcarCampoInvalido(campoContainer(inputHistorico));
    return;
  }
  if (!codigo) {
    mostrarErro("Informe o código da disciplina.");
    marcarCampoInvalido(campoContainer(campoDisciplina));
    return;
  }
  if (!campoMatricula.value.trim()) {
    mostrarErro("Informe a matrícula.");
    marcarCampoInvalido(campoContainer(campoMatricula));
    return;
  }
  if (!campoConcordo.checked) {
    mostrarErro("Confirme que você não recebe outra bolsa.");
    marcarCampoInvalido(campoContainer(campoConcordo));
    return;
  }

  definirCarregando(true);

  try {
    const processo = await obterProcessoAberto();
    const historico = await extrairDadosHistorico(
      arquivo,
      codigo,
      campoMatricula.value.trim(),
    );

    salvarInscricao({
      aluno: historico.aluno,
      matricula: historico.matricula,
      ira: historico.ira,
      semestre: processo.semestre,
      disciplina: historico.disciplina.codigo,
      disciplinaNome: historico.disciplina.nome,
      professor: campoProfessor.value.trim(),
      email: campoEmail.value.trim(),
      tokenValidacao: historico.token_validacao,
      mencao: historico.disciplina.mencao,
      situacaoDisciplina: historico.disciplina.situacao,
      periodoDisciplina: historico.disciplina.periodo,
      coefMencao: historico.disciplina.coef_mencao,
      coeficienteCandidatura: historico.coeficiente_candidatura,
      declaracaoSemOutraBolsa: true,
      arquivoHistorico: arquivo.name,
    });

    window.location.href = "revisao.html";
  } catch (erro) {
    const detalhe = erro instanceof Error ? erro.message : "Não foi possível ler o histórico.";

    if (disciplinaNaoEncontrada(detalhe)) {
      salvarMotivo(detalhe);
      window.location.href = "nao-apto.html";
      return;
    }

    const mensagem = detalhe === "Failed to fetch"
      ? "Não foi possível conectar à API. Verifique se o servidor está em execução."
      : detalhe;
    mostrarErro(mensagem);
    definirCarregando(false);
  }
});

iniciarReveals();
