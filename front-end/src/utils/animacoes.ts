/**
 * Reveal on scroll — IntersectionObserver em [data-reveal].
 * Respeita prefers-reduced-motion (marca tudo como revelado).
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
