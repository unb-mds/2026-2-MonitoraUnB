import { login } from "../services/auth.js";
import {
  iniciarReveals,
  prefereMenosMovimentoAgora,
  reiniciarAnimacaoClasse,
  definirBotaoLoading,
} from "../utils/animacoes.js";

const DESTINO = "ranking.html";

const formLogin = document.getElementById("form-login") as HTMLFormElement;
const campoLogin = document.getElementById("login") as HTMLInputElement;
const campoSenha = document.getElementById("senha") as HTMLInputElement;
const erroLogin = document.getElementById("erro-login") as HTMLParagraphElement;
const botaoEntrar = formLogin.querySelector(
  'button[type="submit"]',
) as HTMLButtonElement;
const toggleSenha = document.getElementById("toggle-senha");
const textoOriginalBotao = botaoEntrar.textContent ?? "Entrar no Portal";

function marcarCamposErro(): void {
  campoLogin.classList.add("login-campo-erro");
  campoSenha.classList.add("login-campo-erro");
  if (!prefereMenosMovimentoAgora()) {
    reiniciarAnimacaoClasse(campoLogin, "anim-shake");
    reiniciarAnimacaoClasse(campoSenha, "anim-shake");
  }
}

function limparCamposErro(): void {
  campoLogin.classList.remove("login-campo-erro", "anim-shake");
  campoSenha.classList.remove("login-campo-erro", "anim-shake");
}

function mostrarErro(mensagem: string): void {
  erroLogin.textContent = mensagem;
  marcarCamposErro();
  if (!prefereMenosMovimentoAgora()) {
    reiniciarAnimacaoClasse(erroLogin, "anim-fade-in");
  }
}

function limparErro(): void {
  erroLogin.textContent = "";
  limparCamposErro();
}

function definirCarregando(carregando: boolean): void {
  definirBotaoLoading(botaoEntrar, carregando, "Entrando...");
  if (!carregando) {
    botaoEntrar.textContent = textoOriginalBotao;
  }
}

if (toggleSenha instanceof HTMLButtonElement) {
  toggleSenha.addEventListener("click", () => {
    const revelado = campoSenha.type === "text";
    campoSenha.type = revelado ? "password" : "text";
    toggleSenha.setAttribute(
      "aria-label",
      revelado ? "Mostrar senha" : "Ocultar senha",
    );
    toggleSenha.title = revelado ? "Mostrar senha" : "Ocultar senha";
  });
}

campoLogin.addEventListener("input", limparCamposErro);
campoSenha.addEventListener("input", limparCamposErro);

formLogin.addEventListener("submit", async (evento) => {
  evento.preventDefault();
  if (botaoEntrar.disabled) return;

  limparErro();

  const username = campoLogin.value.trim();
  const password = campoSenha.value;

  if (!username || !password) {
    mostrarErro("Preencha o usuário e a senha.");
    return;
  }

  definirCarregando(true);

  try {
    await login(username, password);
    // Transição suave antes de entrar no painel.
    if (!prefereMenosMovimentoAgora()) {
      document.body.classList.add("anim-fade-in");
      await new Promise((r) => setTimeout(r, 180));
    }
    window.location.href = DESTINO;
  } catch (erro) {
    const mensagem =
      erro instanceof Error && erro.message.trim()
        ? erro.message
        : "Não foi possível entrar. Tente de novo.";
    mostrarErro(mensagem);
    definirCarregando(false);
  }
});

iniciarReveals();
