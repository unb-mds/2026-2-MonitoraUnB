import { iniciarReveals } from "../utils/animacoes.js";

const cabecalho = document.querySelector(".lp-top");
const botaoMenu = document.getElementById("lp-menu-toggle") as HTMLButtonElement | null;
const linksMenu = Array.from(
  document.querySelectorAll<HTMLAnchorElement>(".lp-nav a"),
);
const menuMobile = window.matchMedia("(max-width: 700px)");

function fecharMenuMobile(): void {
  if (!cabecalho || !botaoMenu) return;
  cabecalho.classList.remove("menu-aberto");
  botaoMenu.setAttribute("aria-expanded", "false");
  botaoMenu.setAttribute("aria-label", "Abrir menu de navegação");
}

function alternarMenuMobile(): void {
  if (!cabecalho || !botaoMenu) return;
  const aberto = cabecalho.classList.toggle("menu-aberto");
  botaoMenu.setAttribute("aria-expanded", aberto ? "true" : "false");
  botaoMenu.setAttribute(
    "aria-label",
    aberto ? "Fechar menu de navegação" : "Abrir menu de navegação",
  );
}

if (botaoMenu && cabecalho) {
  botaoMenu.addEventListener("click", alternarMenuMobile);

  for (const link of linksMenu) {
    link.addEventListener("click", () => {
      if (menuMobile.matches) {
        fecharMenuMobile();
      }
    });
  }

  menuMobile.addEventListener("change", (evento) => {
    if (!evento.matches) {
      fecharMenuMobile();
    }
  });
}

iniciarReveals();
