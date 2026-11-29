import { lerInscricao, limparInscricao } from "../utils/storage.js";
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

const dados = lerInscricao();
const resumo = document.getElementById("resumo-card");
const iconeSucesso = document.getElementById("icone-sucesso");

if (dados && resumo) {
  definirTexto("aluno", dados.aluno);
  definirTexto("matricula", dados.matricula);
  definirTexto("semestre", dados.semestre);
  definirTexto("disciplina", dados.disciplinaNome);
  definirTexto("ira", formatarIra(dados.ira));
  resumo.hidden = false;
}

if (iconeSucesso && !prefereMenosMovimentoAgora()) {
  // Pop sutil só quando a tela de sucesso abre.
  reiniciarAnimacaoClasse(iconeSucesso, "anim-pop");
}

iniciarReveals();

// Inscrição concluída: não precisamos mais guardar os dados no navegador.
limparInscricao();
