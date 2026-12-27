"""Navegação, detecção de bloqueios e resolução de URLs de cartas na LigaPokémon."""

from __future__ import annotations

import re
import time
from typing import Any, Callable
from urllib.parse import quote, urljoin

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError

from pokemon_tcg.normalizacao import resolve_liga_set_code, resolve_liga_total_base

TIMEOUT_NAVEGACAO_MS = 30000
TIMEOUT_ESTRUTURA_MS = 7000

SELETORES_ESTRUTURA_LIGA = (
    "#marketplace-stores, #marketplace-filter, "
    "#marketplace-stores-noregisters, #no-card-found, "
    "a[href*='view=cards/card']"
)

PauseHandler = Callable[[Page, str, str, str], str]
_ACTIVE_PAUSE_HANDLER: PauseHandler | None = None


def set_pause_handler(handler: PauseHandler | None) -> PauseHandler | None:
    """Define um handler global de pausa (ex.: UI web) e retorna o anterior."""
    global _ACTIVE_PAUSE_HANDLER
    prev = _ACTIVE_PAUSE_HANDLER
    _ACTIVE_PAUSE_HANDLER = handler
    return prev


class UserAbortException(Exception):
    """Exceção controlada quando o usuário opta por encerrar na pausa manual."""


def normalizar_nome_liga(nome: str) -> str:
    """Converte apóstrofos tipográficos e normaliza espaços para busca na LigaPokémon."""
    return re.sub(r"\s+", " ", nome.replace("’", "'").replace("‘", "'")).strip()


def _remover_parenteses(nome: str) -> str:
    return re.sub(r"\s*\([^)]*\)\s*", " ", nome).strip()


def detectar_verificacao_humana(
    page: Page,
    timeout_estrutura_ms: int = TIMEOUT_ESTRUTURA_MS,
) -> str | None:
    """Retorna motivo de bloqueio real apenas quando houver desafio ativo sem estrutura da carta."""
    titulos_desafio = (
        "just a moment",
        "um momento",
        "attention required",
        "access denied",
        "verify you are human",
        "verifique se você é humano",
    )

    try:
        page.wait_for_selector(SELETORES_ESTRUTURA_LIGA, timeout=timeout_estrutura_ms)
    except PlaywrightTimeoutError:
        pass

    try:
        info = page.evaluate(
            """() => {
                const rawTitle = (document.title || '').trim();
                const title = rawTitle.toLowerCase();
                const bodyText = (document.body?.innerText || '').toLowerCase();
                const hasMainDom = Boolean(
                    document.querySelector(
                        '#marketplace-stores, #marketplace-filter, ' +
                        '#marketplace-stores-noregisters, #no-card-found, ' +
                        'a[href*="view=cards/card"]'
                    )
                );
                const hasStock = typeof window.cards_stock !== 'undefined';
                return { rawTitle, title, bodyText: bodyText.slice(0, 2000), hasMainDom, hasStock };
            }"""
        )
    except Exception:
        return "A página não respondeu durante a inspeção de bloqueio."

    if info["hasMainDom"] or info["hasStock"]:
        return None

    for termo in titulos_desafio:
        if termo in info["title"]:
            return f"Desafio anti-bot/Cloudflare detectado (título: '{info['rawTitle']}')."

    if any(
        termo in info["bodyText"]
        for termo in ("verify you are human", "verifique se você é humano", "cf-turnstile", "g-recaptcha")
    ):
        return "Desafio anti-bot/CAPTCHA visível na página."

    return None


def aguardar_resolucao_humana_terminal(
    page: Page,
    motivo: str,
    contexto_carta: str,
    url: str,
) -> str:
    """Pausa o script para intervenção manual no navegador (sem timeout)."""
    if _ACTIVE_PAUSE_HANDLER is not None:
        return _ACTIVE_PAUSE_HANDLER(page, motivo, contexto_carta, url)

    print("\a", end="", flush=True)
    print(f"\n{motivo}")
    print("=" * 78)
    print("⚠️  INTERVENÇÃO MANUAL NECESSÁRIA NA LIGAPOKÉMON!")
    print(f"Carta em andamento: {contexto_carta}")
    print(f"URL atual: {url}")
    print(f"Condição: {motivo}")
    print("-" * 78)
    print("Resolva o desafio/busca manualmente na aba aberta da LigaPokémon e escolha:")
    print("  [c] ou ENTER : Tentar novamente / continuar com a URL")
    print("  [m]          : Já abri a página da carta manualmente no Chrome")
    print("  [p]          : Pular apenas esta carta")
    print("  [s]          : Sair salvando tudo o que já foi coletado")
    print("=" * 78)

    while True:
        resp = input("Escolha [c / m / p / s]: ").strip().lower()
        if resp in {"s", "sair"}:
            raise UserAbortException("Execução encerrada pelo usuário durante intervenção manual.")
        if resp in {"p", "pular"}:
            return "pular"
        if resp in {"m", "manual"}:
            try:
                page.wait_for_load_state("domcontentloaded", timeout=5000)
                has_stock = page.evaluate("() => typeof window.cards_stock !== 'undefined'")
            except Exception:
                has_stock = False
            if has_stock:
                return "manual"
            print(
                "[AVISO] A aba atual da LigaPokémon ainda não está em uma página de carta "
                "válida (cards_stock ausente). Abra a carta desejada no Chrome e digite 'm'."
            )
            continue
        if resp in {"", "c", "continuar"}:
            return "continuar"


def _navegar_com_protecao(
    page: Page,
    url: str,
    contexto_carta: str,
    pause_handler: PauseHandler,
    timeout_navegacao_ms: int,
    timeout_estrutura_ms: int,
    max_tentativas_timeout: int = 3,
) -> str:
    """Navega para uma URL da LigaPokémon; retorna 'ok', 'manual' ou 'pular'."""
    tentativas_timeout = 0
    while True:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_navegacao_ms)
            tentativas_timeout = 0
        except PlaywrightTimeoutError:
            tentativas_timeout += 1
            if tentativas_timeout < max_tentativas_timeout:
                print(
                    f"   [AVISO] Timeout ao carregar {contexto_carta} "
                    f"(tentativa {tentativas_timeout}/{max_tentativas_timeout}). Tentando novamente..."
                )
                time.sleep(2 * tentativas_timeout)
                continue

            tentativas_timeout = 0
            acao = pause_handler(
                page,
                f"Timeout ao carregar a página ({timeout_navegacao_ms // 1000}s excedidos)",
                contexto_carta,
                page.url or url,
            )
            if acao in {"manual", "pular"}:
                return acao
            continue

        motivo = detectar_verificacao_humana(page, timeout_estrutura_ms=timeout_estrutura_ms)
        if motivo is None:
            return "ok"
        acao = pause_handler(page, motivo, contexto_carta, page.url or url)
        if acao in {"manual", "pular"}:
            return acao
        if detectar_verificacao_humana(page, timeout_estrutura_ms=timeout_estrutura_ms) is None:
            return "ok"


def construir_url_direta_liga(
    nome: str,
    numero: str,
    total_base: str,
    sigla_edicao: str,
    total_pad3: bool = False,
) -> str:
    nome_norm = normalizar_nome_liga(nome)
    sigla_liga = resolve_liga_set_code(sigla_edicao)
    total_resolvido = resolve_liga_total_base(sigla_liga, total_base)
    total = total_resolvido.zfill(3) if total_pad3 else total_resolvido
    termo_card = quote(f"{nome_norm} ({numero}/{total})", safe="()")
    return (
        "https://www.ligapokemon.com.br/?view=cards/card"
        f"&card={termo_card}&ed={quote(sigla_liga)}&num={quote(numero)}"
    )


def _buscar_link_carta_na_pagina(page: Page, sigla: str, num: str) -> str | None:
    return page.evaluate(
        """({ sigla, num }) => {
            const links = Array.from(document.querySelectorAll('a[href*="view=cards/card"]'));
            const match = links.find(a => {
                const h = a.getAttribute('href') || '';
                return h.includes(`ed=${sigla}`) && h.includes(`num=${num}`);
            });
            return match ? match.getAttribute('href') : null;
        }""",
        {"sigla": sigla, "num": num},
    )


def resolver_pagina_carta_liga(
    page: Page,
    nome: str,
    numero: str,
    total_base: str,
    sigla_edicao: str,
    contexto_carta: str,
    pause_handler: PauseHandler | None = None,
    timeout_navegacao_ms: int = TIMEOUT_NAVEGACAO_MS,
    timeout_estrutura_ms: int = TIMEOUT_ESTRUTURA_MS,
) -> str | None:
    """Abre a página exata da carta na LigaPokémon ou pausa para resolução manual."""
    handler = pause_handler or _ACTIVE_PAUSE_HANDLER or aguardar_resolucao_humana_terminal

    url_direta = construir_url_direta_liga(nome, numero, total_base, sigla_edicao)
    status = _navegar_com_protecao(
        page, url_direta, contexto_carta, handler, timeout_navegacao_ms, timeout_estrutura_ms
    )
    if status == "pular":
        return None
    if status == "manual" or page.evaluate("() => typeof window.cards_stock !== 'undefined'"):
        return page.url

    href_exato = _buscar_link_carta_na_pagina(page, sigla_edicao, numero)
    if href_exato:
        url_resolvida = urljoin("https://www.ligapokemon.com.br/", href_exato)
        status = _navegar_com_protecao(
            page, url_resolvida, contexto_carta, handler, timeout_navegacao_ms, timeout_estrutura_ms
        )
        if status == "pular":
            return None
        if status == "manual" or page.evaluate("() => typeof window.cards_stock !== 'undefined'"):
            return page.url

    nome_norm = normalizar_nome_liga(nome)
    nome_sem_parenteses = _remover_parenteses(nome_norm)
    nome_sem_basic = re.sub(r"^Basic\s+", "", nome_sem_parenteses, flags=re.IGNORECASE).strip()

    urls_alternativas = []
    if nome_sem_basic != nome_norm or total_base != total_base.zfill(3):
        urls_alternativas.append(
            construir_url_direta_liga(
                nome_sem_basic, numero, total_base, sigla_edicao, total_pad3=True
            )
        )
    urls_alternativas.append(
        f"https://www.ligapokemon.com.br/?view=cards/search&tipo=1&card={quote(nome_sem_basic)}"
    )

    for url_alt in urls_alternativas:
        status = _navegar_com_protecao(
            page, url_alt, contexto_carta, handler, timeout_navegacao_ms, timeout_estrutura_ms
        )
        if status == "pular":
            return None
        if status == "manual" or page.evaluate("() => typeof window.cards_stock !== 'undefined'"):
            return page.url

        href_busca = _buscar_link_carta_na_pagina(page, sigla_edicao, numero)
        if href_busca:
            url_resolvida = urljoin("https://www.ligapokemon.com.br/", href_busca)
            status = _navegar_com_protecao(
                page, url_resolvida, contexto_carta, handler, timeout_navegacao_ms, timeout_estrutura_ms
            )
            if status == "pular":
                return None
            if status == "manual" or page.evaluate("() => typeof window.cards_stock !== 'undefined'"):
                return page.url

    while True:
        acao = handler(
            page,
            "[MANUAL] Carta não encontrada automaticamente na busca da LigaPokémon.",
            contexto_carta,
            page.url,
        )
        if acao == "pular":
            return None
        if acao == "manual":
            return page.url
        status = _navegar_com_protecao(
            page, url_direta, contexto_carta, handler, timeout_navegacao_ms, timeout_estrutura_ms
        )
        if status == "pular":
            return None
        if status == "manual" or page.evaluate("() => typeof window.cards_stock !== 'undefined'"):
            return page.url
