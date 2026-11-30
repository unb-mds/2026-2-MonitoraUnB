/**
 * Utilitários visuais de animação (opacity/transform).
 * Não altera regra de negócio — só feedback de UI.
 */

const SELETOR = "[data-reveal]";

function prefereMenosMovimento(): boolean {
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function marcarRevelado(el: Element): void {
  el.classList.add("is-revealed");
}

export function iniciarReveals(raiz: ParentNode = document): void {
  const alvos = Array.from(raiz.querySelectorAll(SELETOR));
  if (!alvos.length) return;

  if (prefereMenosMovimento()) {
    alvos.forEach(marcarRevelado);
    return;
  }

  const observador = new IntersectionObserver(
    (entradas) => {
      for (const entrada of entradas) {
        if (!entrada.isIntersecting) continue;
        marcarRevelado(entrada.target);
        observador.unobserve(entrada.target);
      }
    },
    {
      threshold: 0.14,
      rootMargin: "0px 0px -6% 0px",
    },
  );

  alvos.forEach((el) => observador.observe(el));
}

export function prefereMenosMovimentoAgora(): boolean {
  return prefereMenosMovimento();
}

export function reiniciarAnimacaoClasse(el: Element, classe: string): void {
  el.classList.remove(classe);
  void (el as HTMLElement).offsetWidth;
  el.classList.add(classe);
}

/** Marca botão em loading (spinner via CSS). */
export function definirBotaoLoading(
  botao: HTMLButtonElement,
  carregando: boolean,
  textoLoading?: string,
): void {
  if (carregando) {
    if (!botao.dataset.textoOriginal) {
      botao.dataset.textoOriginal = botao.textContent ?? "";
    }
    if (textoLoading) botao.textContent = textoLoading;
    botao.disabled = true;
    botao.classList.add("anim-btn-loading");
    botao.classList.remove("anim-btn-ok");
    return;
  }

  botao.classList.remove("anim-btn-loading");
  botao.disabled = false;
  if (botao.dataset.textoOriginal) {
    botao.textContent = botao.dataset.textoOriginal;
  }
}

/** Flash rápido de sucesso no botão (check) e restaura. */
export function flashBotaoOk(botao: HTMLButtonElement, ms = 900): void {
  if (prefereMenosMovimento()) return;
  botao.classList.remove("anim-btn-loading");
  botao.classList.add("anim-btn-ok");
  window.setTimeout(() => botao.classList.remove("anim-btn-ok"), ms);
}

/** Skeleton de linhas em tabela enquanto a lista carrega. */
export function preencherSkeletonTabela(
  corpo: HTMLTableSectionElement,
  colunas: number,
  linhas = 5,
): void {
  const html = Array.from({ length: linhas }, () => {
    const celulas = Array.from(
      { length: colunas },
      () => `<td><span class="anim-skeleton">&nbsp;</span></td>`,
    ).join("");
    return `<tr class="anim-skeleton-linha">${celulas}</tr>`;
  }).join("");
  corpo.innerHTML = html;
}

/** Stagger suave nas linhas recém-desenhadas. */
export function aplicarStaggerLinhas(
  linhas: HTMLCollectionOf<HTMLTableRowElement> | NodeListOf<HTMLTableRowElement> | HTMLTableRowElement[],
): void {
  if (prefereMenosMovimento()) return;
  Array.from(linhas).forEach((linha, indice) => {
    if (linha.querySelector(".vazio, .anim-skeleton")) return;
    (linha as HTMLElement).style.setProperty("--stagger-delay", `${indice * 45}ms`);
    reiniciarAnimacaoClasse(linha, "anim-linha-stagger");
  });
}

/** Fade na troca de lista (filtro/ordenação). */
export function animarTrocaLista(container: HTMLElement): void {
  if (prefereMenosMovimento()) return;
  reiniciarAnimacaoClasse(container, "anim-lista-fade");
}
