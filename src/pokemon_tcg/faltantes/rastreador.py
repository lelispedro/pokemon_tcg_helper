#!/usr/bin/env python3
"""Rastreador multi-edição (pkmn.gg -> LigaPokémon) conectado ao Chrome via CDP.

Lê as cartas faltantes da aba aberta do `pkmn.gg` (modo Grid, filtro "Need"),
identifica a variante exata necessária pelos espaços vazios (Normal, Holofoil
ou Reverse Foil), coleta até as 20 primeiras ofertas válidas em Português (NM/SP)
na LigaPokémon e salva incrementalmente em `./dados_edicoes/liga_<slug>.csv`.
"""

from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import random
import re
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from pokemon_tcg.config import CDP_ENDPOINT as DEFAULT_CDP_ENDPOINT, EDICOES_DIR, load_colecoes_config

# ==============================================================================
# CONFIGURAÇÕES DO USUÁRIO — AJUSTE CONFORME NECESSÁRIO
# ==============================================================================

# Endpoint CDP do Chrome iniciado com --remote-debugging-port=9222
CDP_ENDPOINT = DEFAULT_CDP_ENDPOINT

# Lista de URLs das coleções do pkmn.gg a serem rastreadas em lote (config/colecoes.json).
_COLECOES_CFG = load_colecoes_config()
COLECOES_URLS: list[str] = list(_COLECOES_CFG.get("colecoes_rastreador", [])) or [
    "https://www.pkmn.gg/series/mega-evolution/ascended-heroes",
]

# Pasta onde os CSVs por edição serão salvos incrementalmente
PASTA_SAIDA = EDICOES_DIR

# Limite de cartas para teste rápido (ex.: 5). Use None para rodar a coleção inteira.
LIMITE_TESTE: int | None = None

# Quantidade máxima de ofertas válidas salvas por carta (Top 20)
TOP_OFERTAS = 20

# Intervalo aleatório (em segundos) entre requisições na LigaPokémon (anti-bloqueio)
DELAY_MIN_SEG = 3.0
DELAY_MAX_SEG = 6.0

# Timeout padrão de navegação e espera pela estrutura da carta/ofertas (em milissegundos)
TIMEOUT_NAVEGACAO_MS = 30000
TIMEOUT_ESTRUTURA_MS = 7000

SELETORES_ESTRUTURA_LIGA = (
    "#marketplace-stores, #marketplace-filter, "
    "#marketplace-stores-noregisters, #no-card-found, "
    "a[href*='view=cards/card']"
)

# Como decidir quando um card tem MAIS DE UM espaço vazio (ex.: falta Normal e Reverse):
# - "todas": gera uma busca separada para cada espaço vazio relevante do Master Set
# - "priorizar_base": escolhe apenas 1 variante por slot (Normal > Holofoil > Reverse Foil)
MODO_MULTIPLAS_VARIANTES = "todas"

# Mapa opcional para forçar a sigla da edição na LigaPokémon caso o slug/código difira.
# Exemplo: {"paldea-evolved": "PAL", "obsidian-flames": "OBF"}
MAPA_SIGLAS_OVERRIDE: dict[str, str] = {
    "pitch-black": "PBL",
}

# Faixa PNG (70x15) em base64 contendo os 10 templates exatos (7x15 px) dos dígitos 0..9
SPRITE_TEMPLATES_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAEYAAAAPCAAAAAB8Eub8AAAByklEQVR4nN2TwWoTURSGvyZDYKA4xEkIyb7lUgZxLQ2X0AcQWpgXcECy"
    "CghCVllkFRAKrsqU6QsMWPoGIQRchxLkokVw0xDGGCJC4cKgnGmo4NqFeBb3v/89h//85wyz85O/ESX+QxkHO8Lt7srdjrQmNXg9BFQo"
    "j+mX7q4wtGYZS06I4HRclEzHaO1wpcL0ogdSBMZEjfOJNiYqx/MAlsaFfKV1URDVRhMdgkmPMOOoHE90AX7JmgZPNrdbFdSgVfZnAoXZ"
    "/LI4M1/go9eqDEQvH6uAzH1UZcm116rVP5TW+FT5BuiX93MuTVNsxVEA720HWHM5fAuL+tkwlYpP2SHs331fcyC07C9+r7ghfWRDcZFU"
    "/WSCHR8VNtxX/U0KN8/7ZgLiABphEh8HMok1OH/uPL9ABXKpqJm+UsEUaLdBLcBr5fWZxhrpaNKoNlpp1Uncuu9UWbHm8YPMu8wrvhD5q"
    "mkNQzh7vU01F+IfPrO3taRmWnqklCpqSSYm78MY9wUwffPja3ZQGQwGHbcrzJqn7G/mArJcEZVpmpjhrTWHDifnQ7f7YOaau1O83rP5Kb"
    "qYTUKY0jTCVGAb7UWCF7JXTzhu7fxTv+Yv0LW2QDsqJfUAAAAASUVORK5CYII="
)
ARQUIVO_SPRITE_CACHE = PASTA_SAIDA / "sprite_cache.json"

# Mapeamento verificado ao vivo na LigaPokémon (Skiploom 002/193 — 05/12/2026)
SPRITE_CACHE_INICIAL: dict[str, dict[str, str]] = {
    "https://repositorio.sbrauble.com/arquivos/up/comp/imgnum/files/img/260422vXlRp56l15y037f1zz0kg6m5nx0oie.jpg": {
        "-424px -23px": "0",
        "-208px -65px": "1",
        "-32px -44px": "2",
        "-280px -23px": "3",
        "-392px -23px": "4",
        "-200px -65px": "5",
        "-584px -2px": "6",
        "-440px -2px": "7",
        "-536px -2px": "8",
        "-544px -65px": "9",
    }
}

# ==============================================================================

CSV_HEADER = [
    "Edicao",
    "Numero_Carta",
    "Nome_Carta",
    "Variante_Necessaria",
    "Preco_USD_pkmn_gg",
    "Rank_Oferta",
    "Loja",
    "Preco_BRL",
    "Idioma",
    "Estado",
    "Estoque",
    "URL_Liga",
]


class UserAbortException(Exception):
    """Exceção controlada quando o usuário opta por encerrar na pausa manual."""


@dataclass
class CartaFaltante:
    edicao: str
    edicao_slug: str
    sigla_edicao: str
    numero: str
    total_base: str
    nome: str
    variante_necessaria: str
    tem_versao_normal: bool
    preco_usd: float | None


def _normalizar_nome_liga(nome: str) -> str:
    """Converte apóstrofos tipográficos e normaliza espaços para busca na LigaPokémon."""
    return re.sub(r"\s+", " ", nome.replace("’", "'").replace("‘", "'")).strip()


def _remover_parenteses(nome: str) -> str:
    return re.sub(r"\s*\([^)]*\)\s*", " ", nome).strip()


def _obter_aba_dedicada_pkmn_gg(context: BrowserContext) -> tuple[Page, bool]:
    """Retorna a aba dedicada do pkmn.gg (reutiliza existente se houver, sem tocar nas demais)."""
    for page in context.pages:
        if "pkmn.gg" in (page.url or ""):
            return page, False
    return context.new_page(), True


def _garantir_grid_e_need_pkmn_gg(page: Page) -> int | None:
    """Garante modo Grid e filtro Need ativos sem desativá-los se já estiverem marcados.

    Retorna a contagem numérica exibida em `Need (N)` quando detectável, ou None.
    """
    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(1200)
    page.wait_for_selector('button[role="radio"]', timeout=35000)

    # 1. Garante modo de visualização Grid ativo
    grid_status = page.evaluate(
        """() => {
            const gridIcon = document.querySelector(
                'span[data-icon-key="views-grid"], span[aria-label="grid"]'
            );
            let gridBtn = gridIcon?.parentElement || null;
            if (!gridBtn) {
                gridBtn = Array.from(document.querySelectorAll('div, button')).find(
                    el => el.innerText?.trim() === 'Grid'
                ) || null;
            }
            if (!gridBtn) return { found: false, active: false };

            const cor = getComputedStyle(gridBtn).color;
            const pathFill = gridBtn.querySelector('svg path')?.getAttribute('fill') || '';
            const active = cor === 'rgb(255, 255, 255)' || pathFill.toUpperCase() === '#FFD54A';
            if (!active) gridBtn.click();
            return { found: true, wasActive: active };
        }"""
    )
    if grid_status.get("found") and not grid_status.get("wasActive"):
        page.wait_for_timeout(800)

    # 2. Garante filtro Need ativo (sem desativar se aria-checked já for "true")
    need_status = page.evaluate(
        """() => {
            const radios = Array.from(document.querySelectorAll('button[role="radio"], [role="radio"]'));
            const needBtn = radios.find(el => /^\\s*Need\\b/i.test((el.innerText || '').trim()));
            if (!needBtn) return { found: false, wasChecked: false, count: null };

            const wasChecked = needBtn.getAttribute('aria-checked') === 'true';
            if (!wasChecked) needBtn.click();
            const m = (needBtn.innerText || '').match(/\\((\\d+)\\)/);
            return {
                found: true,
                wasChecked,
                count: m ? parseInt(m[1], 10) : null
            };
        }"""
    )

    if not need_status.get("found"):
        raise RuntimeError("Botão de filtro 'Need' não encontrado na página do pkmn.gg.")
    if not need_status.get("wasChecked"):
        page.wait_for_timeout(1000)

    count = need_status.get("count")
    if count == 0:
        return 0

    slug_match = re.search(r"/series/[^/]+/([^/?#]+)", page.url or "")
    seletor_cards = (
        f'a[href*="/{slug_match.group(1)}/"], '
        if slug_match
        else ""
    ) + 'div[style*="content-visibility: auto"] a[href^="/series/"], .tcgds-variant-checkmark'
    page.wait_for_selector(seletor_cards, timeout=40000)
    return count


def _scroll_completo_grid_pkmn(page: Page) -> None:
    """Rola o Grid do pkmn.gg incrementalmente até montar todos os placeholders."""
    page.evaluate(
        """async () => {
            const wait = ms => new Promise(r => setTimeout(r, ms));
            const firstLink = document.querySelector('a[href^="/series/"]');
            if (!firstLink) return;
            let cardRoot = firstLink;
            while (
                cardRoot &&
                cardRoot.parentElement &&
                cardRoot.parentElement.querySelectorAll('a[href^="/series/"]').length <= 1
            ) {
                cardRoot = cardRoot.parentElement;
            }
            const grid = cardRoot ? cardRoot.parentElement : null;
            const step = Math.max(400, Math.floor(window.innerHeight * 0.8));

            for (let y = 0; y <= document.documentElement.scrollHeight; y += step) {
                window.scrollTo(0, y);
                await wait(250);
            }
            window.scrollTo(0, document.documentElement.scrollHeight);
            await wait(400);

            if (grid) {
                for (let tentativa = 0; tentativa < 20; tentativa++) {
                    const pendentes = grid.querySelectorAll(':scope > div[aria-hidden="true"]').length;
                    if (pendentes === 0) break;
                    window.scrollTo(0, document.documentElement.scrollHeight);
                    await wait(300);
                }
            }
            window.scrollTo(0, 0);
        }"""
    )


def extrair_cartas_pkmn_gg(page: Page) -> tuple[str, str, list[CartaFaltante]]:
    """Extrai edição, sigla e todas as cartas faltantes do Grid filtrado por Need."""
    _scroll_completo_grid_pkmn(page)

    dados = page.evaluate(
        """() => {
            const slugMatch = location.pathname.match(/\\/series\\/[^/]+\\/([^/?#]+)/);
            const setSlug = slugMatch ? slugMatch[1] : 'colecao';

            const firstLink = document.querySelector(`a[href*="/series/"][href*="/${setSlug}/"]`)
                || document.querySelector('a[href^="/series/"]');
            if (!firstLink) {
                return { error: 'Nenhum card encontrado no Grid do pkmn.gg.' };
            }

            let cardRoot = firstLink;
            while (
                cardRoot &&
                cardRoot.parentElement &&
                cardRoot.parentElement.querySelectorAll('a[href^="/series/"]').length <= 1
            ) {
                cardRoot = cardRoot.parentElement;
            }
            const grid = cardRoot.parentElement;
            const fiberKey = Object.keys(grid.children[0] || {}).find(k => k.startsWith('__reactFiber'));

            let setName = (document.title.split('|')[0] || '').trim() || setSlug;
            let setCode = '';
            const itens = [];

            for (const el of Array.from(grid.children)) {
                if (el.getAttribute('aria-hidden') === 'true') continue;
                const link = el.querySelector('a[href^="/series/"]');
                if (!link) continue;

                let cardProp = null;
                let setProp = null;
                if (fiberKey && el[fiberKey]) {
                    let f = el[fiberKey];
                    for (let i = 0; i < 12 && f; i++) {
                        if (!cardProp && f.memoizedProps?.card) cardProp = f.memoizedProps.card;
                        if (!setProp && f.memoizedProps?.set) setProp = f.memoizedProps.set;
                        if (cardProp && setProp) break;
                        f = f.return;
                    }
                }

                if (setProp?.name) setName = setProp.name;
                if (!setCode && setProp?.tcgPlayerSetCode) setCode = setProp.tcgPlayerSetCode;
                if (!setCode && cardProp?.tcgPlayerMassEntry) {
                    const m = cardProp.tcgPlayerMassEntry.match(/\\[([A-Z0-9-]+)\\]/);
                    if (m) setCode = m[1];
                }
                if (!setCode && cardProp?.tcgLiveCode) {
                    const parts = cardProp.tcgLiveCode.trim().split(/\\s+/);
                    if (parts.length >= 2) setCode = parts[parts.length - 2];
                }

                // Lê os quadradinhos de variantes visíveis diretamente no card (ignora +X variants)
                const normalizarVariante = (vKey, vDisplay, border) => {
                    if (vKey === 'normal' || border === 'rgb(255, 225, 101)') return 'Normal';
                    if (vKey === 'holofoil' || border === 'rgb(155, 107, 255)') return 'Holofoil';
                    if (vKey === 'reverseHolofoil' || border === 'rgb(50, 181, 255)') return 'Reverse Foil';
                    if (vKey === 'pokeballPattern' || border === 'rgb(232, 62, 52)') return 'Poke Ball';
                    if (vKey === 'masterballPattern' || border === 'rgb(232, 100, 185)') return 'Master Ball';
                    if (vDisplay) return String(vDisplay).replace(/\\s+Pattern$/i, '').trim();
                    if (vKey) return String(vKey).trim();
                    return null;
                };

                const vmap = cardProp?.variantMap || {};
                const checks = Array.from(el.querySelectorAll('.tcgds-variant-checkmark')).map(sp => {
                    const border = getComputedStyle(sp).borderColor;
                    const checked = sp.classList.contains('tcgds-variant-checkmark--checked');
                    let vObj = null;
                    const spFiberKey = Object.keys(sp).find(k => k.startsWith('__reactFiber'));
                    if (spFiberKey && sp[spFiberKey]) {
                        let sf = sp[spFiberKey];
                        for (let i = 0; i < 8 && sf; i++) {
                            if (sf.memoizedProps?.variant) {
                                vObj = sf.memoizedProps.variant;
                                break;
                            }
                            sf = sf.return;
                        }
                    }
                    const vKey = vObj?.key || null;
                    const vDisplay = vObj?.display || sp.getAttribute('aria-label') || sp.getAttribute('title') || null;
                    const variant = normalizarVariante(vKey, vDisplay, border);
                    return { variant, vKey, checked };
                }).filter(c => c.variant);

                const missing = checks.filter(c => !c.checked).map(c => c.variant);
                const name = cardProp?.name || link.textContent.trim();
                const numberDisplay = cardProp?.numberDisplay
                    || (link.getAttribute('href').split('/').pop() || '').padStart(3, '0');
                const totalDisplay = String(cardProp?.totalDisplay || '193');

                const prices = {};
                for (const c of checks) {
                    const fallbackKey = (
                        c.variant === 'Normal' ? 'normal' :
                        c.variant === 'Holofoil' ? 'holofoil' :
                        c.variant === 'Reverse Foil' ? 'reverseHolofoil' :
                        c.variant === 'Poke Ball' ? 'pokeballPattern' :
                        c.variant === 'Master Ball' ? 'masterballPattern' : null
                    );
                    const vInfo = (c.vKey && vmap[c.vKey]) || (fallbackKey && vmap[fallbackKey]) || null;
                    prices[c.variant] = vInfo?.price ?? cardProp?.sortPrice ?? null;
                }

                itens.push({
                    name,
                    numberDisplay,
                    totalDisplay,
                    missing,
                    hasNormal: Boolean(vmap.normal),
                    prices,
                });
            }

            return { setName, setSlug, setCode, itens };
        }"""
    )

    if "error" in dados:
        raise RuntimeError(dados["error"])

    set_slug = dados["setSlug"]
    set_name = dados["setName"]
    sigla = MAPA_SIGLAS_OVERRIDE.get(set_slug) or dados["setCode"]
    if not sigla:
        raise RuntimeError(
            f"Não foi possível detectar automaticamente a sigla da edição '{set_name}'. "
            f"Adicione '{set_slug}': 'SIGLA' em MAPA_SIGLAS_OVERRIDE."
        )

    cartas: list[CartaFaltante] = []
    prioridade = {
        "Normal": 0,
        "Holofoil": 1,
        "Reverse Foil": 2,
        "Poke Ball": 3,
        "Master Ball": 4,
    }

    for item in dados["itens"]:
        missing_bruto = item["missing"] or (["Normal"] if item["hasNormal"] else ["Holofoil"])
        missing = list(dict.fromkeys(missing_bruto))
        if MODO_MULTIPLAS_VARIANTES == "priorizar_base" and len(missing) > 1:
            missing = [min(missing, key=lambda v: prioridade.get(v, 99))]
        else:
            missing.sort(key=lambda v: prioridade.get(v, 99))

        for variante in missing:
            preco_usd = item["prices"].get(variante)
            cartas.append(
                CartaFaltante(
                    edicao=f"{set_name} ({sigla})",
                    edicao_slug=set_slug.replace("-", "_"),
                    sigla_edicao=sigla,
                    numero=item["numberDisplay"],
                    total_base=item["totalDisplay"],
                    nome=item["name"],
                    variante_necessaria=variante,
                    tem_versao_normal=bool(item["hasNormal"]),
                    preco_usd=float(preco_usd) if preco_usd is not None else None,
                )
            )

    return set_name, set_slug.replace("-", "_"), cartas


def _detectar_verificacao_humana(page: Page) -> str | None:
    """Retorna motivo de bloqueio real apenas quando houver desafio ativo sem estrutura da carta."""
    titulos_desafio = (
        "just a moment",
        "um momento",
        "attention required",
        "access denied",
        "verify you are human",
        "verifique se você é humano",
    )

    # Aguarda até 7s pelos elementos reais da carta, filtros ou busca na LigaPokémon
    try:
        page.wait_for_selector(SELETORES_ESTRUTURA_LIGA, timeout=TIMEOUT_ESTRUTURA_MS)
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
    except Exception as exc:
        return f"[ALERTA] Falha ao inspecionar DOM da página ({exc})"

    if any(t in info["title"] for t in titulos_desafio):
        return f"[ALERTA] Título de desafio detectado ('{info['rawTitle']}')"

    estrutura_presente = info["hasMainDom"] or info["hasStock"]
    if estrutura_presente:
        return None

    frases_bloqueio = (
        "verify you are human",
        "checking your browser",
        "confirme que você é humano",
        "verifique se você é humano",
        "acesso negado",
        "access denied",
        "enable javascript and cookies",
    )
    frase_encontrada = next((f for f in frases_bloqueio if f in info["bodyText"]), None)
    if frase_encontrada:
        return (
            f"[ALERTA] Frase de bloqueio ativo detectada sem estrutura da carta "
            f"('{frase_encontrada}')"
        )

    # Página de busca da LigaPokémon sem resultados não é CAPTCHA; deixa o resolvedor tratar
    if "nenhum item encontrado" in info["bodyText"]:
        return None

    return (
        f"[ALERTA] Estrutura da carta ausente na página após "
        f"{TIMEOUT_ESTRUTURA_MS // 1000}s (título: '{info['rawTitle']}')"
    )


def _aguardar_resolucao_humana(
    page: Page,
    motivo: str,
    contexto_carta: str,
    url: str,
) -> str:
    """Pausa o loop e aguarda ação manual no Chrome ('c', 'm', 'p' ou 's')."""
    print("\a", end="", flush=True)
    print(f"\n{motivo}")
    print("=" * 78)
    print("⚠️  INTERVENÇÃO MANUAL NECESSÁRIA NA LIGAPOKÉMON!")
    print(f"Carta em andamento: {contexto_carta}")
    print(f"URL atual: {url}")
    print(f"Condição: {motivo}")
    print("-" * 78)
    print("Opções na aba da LigaPokémon no Chrome:")
    print("  [c] ou ENTER : Tentar novamente / recarregar a busca automática (pós-CAPTCHA)")
    print("  [m]          : Já abri a carta MANUALMENTE no Chrome -> aplicar filtros e coletar")
    print("  [p]          : Pular esta carta e seguir para a próxima")
    print("  [s]          : Sair do script preservando o CSV")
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


def _navegar_com_protecao(page: Page, url: str, contexto_carta: str) -> str:
    """Navega para uma URL da LigaPokémon; retorna 'ok', 'manual' ou 'pular'."""
    while True:
        page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_NAVEGACAO_MS)
        motivo = _detectar_verificacao_humana(page)
        if motivo is None:
            return "ok"
        acao = _aguardar_resolucao_humana(page, motivo, contexto_carta, page.url or url)
        if acao in {"manual", "pular"}:
            return acao
        if _detectar_verificacao_humana(page) is None:
            return "ok"


def _construir_url_direta_liga(
    carta: CartaFaltante,
    nome_override: str | None = None,
    total_pad3: bool = False,
) -> str:
    nome = _normalizar_nome_liga(nome_override or carta.nome)
    total = carta.total_base.zfill(3) if total_pad3 else carta.total_base
    termo_card = quote(f"{nome} ({carta.numero}/{total})", safe="")
    return (
        "https://www.ligapokemon.com.br/?view=cards/card"
        f"&card={termo_card}&ed={quote(carta.sigla_edicao)}&num={quote(carta.numero)}"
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


def _resolver_pagina_carta_liga(
    page: Page,
    carta: CartaFaltante,
    contexto_carta: str,
) -> str | None:
    """Abre a página exata da carta na LigaPokémon ou pausa para resolução manual."""
    # Tentativa 1: URL direta padrão
    url_direta = _construir_url_direta_liga(carta)
    status = _navegar_com_protecao(page, url_direta, contexto_carta)
    if status == "pular":
        return None
    if status == "manual" or page.evaluate("() => typeof window.cards_stock !== 'undefined'"):
        return page.url

    # Tentativa 2: se caiu na tela de busca, procura o link exato com &ed=SIGLA&num=NUM
    href_exato = _buscar_link_carta_na_pagina(page, carta.sigla_edicao, carta.numero)
    if href_exato:
        url_resolvida = urljoin("https://www.ligapokemon.com.br/", href_exato)
        status = _navegar_com_protecao(page, url_resolvida, contexto_carta)
        if status == "pular":
            return None
        if status == "manual" or page.evaluate("() => typeof window.cards_stock !== 'undefined'"):
            return page.url

    # Tentativa 3: variações comuns (ex.: 'Basic Metal Energy' -> 'Metal Energy' e total 064)
    nome_norm = _normalizar_nome_liga(carta.nome)
    nome_sem_parenteses = _remover_parenteses(nome_norm)
    nome_sem_basic = re.sub(r"^Basic\s+", "", nome_sem_parenteses, flags=re.IGNORECASE).strip()

    urls_alternativas = []
    if nome_sem_basic != nome_norm or carta.total_base != carta.total_base.zfill(3):
        urls_alternativas.append(
            _construir_url_direta_liga(carta, nome_override=nome_sem_basic, total_pad3=True)
        )
    urls_alternativas.append(
        f"https://www.ligapokemon.com.br/?view=cards/search&tipo=1&card={quote(nome_sem_basic)}"
    )

    for url_alt in urls_alternativas:
        status = _navegar_com_protecao(page, url_alt, contexto_carta)
        if status == "pular":
            return None
        if status == "manual" or page.evaluate("() => typeof window.cards_stock !== 'undefined'"):
            return page.url

        href_busca = _buscar_link_carta_na_pagina(page, carta.sigla_edicao, carta.numero)
        if href_busca:
            url_resolvida = urljoin("https://www.ligapokemon.com.br/", href_busca)
            status = _navegar_com_protecao(page, url_resolvida, contexto_carta)
            if status == "pular":
                return None
            if status == "manual" or page.evaluate("() => typeof window.cards_stock !== 'undefined'"):
                return page.url

    # Tentativa 4 (Manual): nenhuma busca automática encontrou a carta
    while True:
        acao = _aguardar_resolucao_humana(
            page,
            "[MANUAL] Carta não encontrada automaticamente na busca da LigaPokémon.",
            contexto_carta,
            page.url,
        )
        if acao == "pular":
            return None
        if acao == "manual":
            return page.url
        # Se escolheu 'c' (continuar), tenta recarregar a URL direta
        status = _navegar_com_protecao(page, url_direta, contexto_carta)
        if status == "pular":
            return None
        if status == "manual" or page.evaluate("() => typeof window.cards_stock !== 'undefined'"):
            return page.url


def _resolver_seletor_variante_liga(variante: str) -> str | None:
    """Mapeia a variante extraída do pkmn.gg para o checkbox correspondente na LigaPokémon."""
    v = variante.strip().lower()
    if v == "normal":
        return "#field_4_0"
    if v == "holofoil":
        return "#field_4_1"
    if v == "reverse foil" or "energy" in v:
        return "#field_4_2"
    if v == "master ball":
        return "#field_4_14"
    if v == "poke ball" or "ball" in v or "rocket" in v:
        return "#field_4_15"
    return None


def _aplicar_filtros_ui_liga(page: Page, carta: CartaFaltante) -> None:
    """Marca os checkboxes de Português, NM/SP e Variante no DOM quando presentes."""
    seletor_variante = _resolver_seletor_variante_liga(carta.variante_necessaria)

    seletores = ["#field_6_7", "#field_5_1", "#field_5_2"]
    if seletor_variante:
        seletores.append(seletor_variante)

    page.evaluate(
        """(seletores) => {
            for (const sel of seletores) {
                const cb = document.querySelector(sel);
                if (cb && !cb.checked && !cb.disabled) {
                    cb.click();
                }
            }
        }""",
        seletores,
    )
    page.wait_for_timeout(200)


def _carregar_cache_sprites() -> dict[str, dict[str, str]]:
    """Carrega o cache de sprites CSS em disco mesclado com os mapas validados."""
    cache = {url: dict(mapa) for url, mapa in SPRITE_CACHE_INICIAL.items()}
    if ARQUIVO_SPRITE_CACHE.exists():
        try:
            salvo = json.loads(ARQUIVO_SPRITE_CACHE.read_text(encoding="utf-8"))
            if isinstance(salvo, dict):
                for url, mapa in salvo.items():
                    if isinstance(mapa, dict):
                        cache.setdefault(url, {}).update(
                            {str(k): str(v) for k, v in mapa.items()}
                        )
        except Exception:
            pass
    return cache


def _salvar_cache_sprites(cache: dict[str, dict[str, str]]) -> None:
    ARQUIVO_SPRITE_CACHE.parent.mkdir(parents=True, exist_ok=True)
    ARQUIVO_SPRITE_CACHE.write_text(
        json.dumps(cache, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _preparar_imagem_ocr(img: Any, escala: int = 5) -> Any:
    """Converte recorte pequeno (7x15) em imagem ampliada de alto contraste para OCR."""
    from PIL import Image, ImageOps

    cinza = img.convert("L")
    l, a = cinza.size
    ampliada = cinza.resize((l * escala, a * escala), Image.Resampling.NEAREST)
    # Adiciona borda branca generosa para evitar erro de segmentação em dígitos 7x15
    return ImageOps.expand(ampliada, border=16, fill=255)


def _reconhecer_texto_ocr(img_pil: Any, psm: int = 10) -> str:
    """Tenta OCR leve com pytesseract ou easyocr; retorna string de dígitos."""
    try:
        import pytesseract

        cfg = f"--psm {psm} -c tessedit_char_whitelist=0123456789,"
        txt = pytesseract.image_to_string(img_pil, config=cfg)
        return re.sub(r"[^0-9,]", "", txt or "")
    except Exception:
        pass

    try:
        import easyocr
        import numpy as np

        if not hasattr(_reconhecer_texto_ocr, "_reader"):
            _reconhecer_texto_ocr._reader = easyocr.Reader(["pt"], gpu=False, verbose=False)
        res = _reconhecer_texto_ocr._reader.readtext(
            np.array(img_pil),
            allowlist="0123456789,",
            detail=0,
        )
        return re.sub(r"[^0-9,]", "", "".join(res))
    except Exception:
        return ""


def _carregar_templates_digitos() -> dict[str, Any]:
    """Carrega os 10 templates 7x15 px (dígitos '0'..'9') em escala de cinza."""
    import numpy as np
    from PIL import Image

    strip = Image.open(io.BytesIO(base64.b64decode(SPRITE_TEMPLATES_B64))).convert("L")
    return {
        str(i): np.array(strip.crop((i * 7, 0, i * 7 + 7, 15)), dtype=float)
        for i in range(10)
    }


def _baixar_imagem_sprite(page: Page, sprite_url: str) -> Any:
    """Baixa a folha sprite imgnum enviando Referer da LigaPokémon."""
    from PIL import Image

    headers = {
        "Referer": "https://www.ligapokemon.com.br/",
        "User-Agent": "Mozilla/5.0",
    }
    try:
        resp = page.context.request.get(sprite_url, headers=headers, timeout=15000)
        if resp.ok:
            return Image.open(io.BytesIO(resp.body())).convert("L")
    except Exception:
        pass

    req = urllib.request.Request(sprite_url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as r:
        return Image.open(io.BytesIO(r.read())).convert("L")


def _calibrar_sprite_via_ocr(
    page: Page,
    sprite_url: str,
    ofertas_filtradas: list[dict[str, Any]],
    cache_sprites: dict[str, dict[str, str]],
) -> dict[str, str]:
    """Mapeia `background-position -> dígito` via template matching 7x15 (e OCR como fallback)."""
    mapa = cache_sprites.setdefault(sprite_url, {})
    posicoes_usadas = {
        tok
        for item in ofertas_filtradas
        for tok in (item.get("sprite_tokens") or [])
        if tok != "V"
    }
    pendentes = [pos for pos in posicoes_usadas if pos not in mapa]
    if not pendentes:
        return mapa

    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        print(
            "   [SPRITE][ERRO] Pillow/numpy não instalados para decodificar sprite CSS."
        )
        return mapa

    # Tentativa 1 (instantânea e exata): template matching nos recortes 7x15 da folha sprite
    try:
        sheet_img = _baixar_imagem_sprite(page, sprite_url)
        templates = _carregar_templates_digitos()
        for pos in list(pendentes):
            m = re.match(r"^(-?\d+)px\s+(-?\d+)px$", pos.strip())
            if not m:
                continue
            x = abs(int(m.group(1)))
            y = abs(int(m.group(2)))
            crop = np.array(sheet_img.crop((x, y, x + 7, y + 15)), dtype=float)
            melhor_erro, melhor_dig = min(
                (float(np.mean(np.abs(crop - tmpl))), dig)
                for dig, tmpl in templates.items()
            )
            if melhor_erro < 5.0:
                mapa[pos] = melhor_dig
            else:
                digito = _reconhecer_texto_ocr(
                    _preparar_imagem_ocr(Image.fromarray(crop.astype("uint8")), escala=6),
                    psm=10,
                )
                if len(digito) == 1 and digito.isdigit():
                    mapa[pos] = digito
    except Exception as exc:
        print(f"   [SPRITE][AVISO] Falha ao baixar/decodificar folha sprite: {exc}")

    # Tentativa 2: fallback por screenshot dos elementos .new-price.price-with-image visíveis
    pendentes = [pos for pos in posicoes_usadas if pos not in mapa]
    if pendentes:
        for item in ofertas_filtradas:
            tokens_digitos = [t for t in (item.get("sprite_tokens") or []) if t != "V"]
            if not tokens_digitos:
                continue
            loc = page.locator(f"#mpline_1_{item['id']} .price .new-price.price-with-image")
            try:
                if loc.count() == 0 or not loc.first.is_visible():
                    continue
                png_bytes = loc.first.screenshot()
                el_img = Image.open(io.BytesIO(png_bytes))
                texto_ocr = _reconhecer_texto_ocr(_preparar_imagem_ocr(el_img, escala=4), psm=7)
                digitos_lidos = re.sub(r"[^0-9]", "", texto_ocr)
                if len(digitos_lidos) == len(tokens_digitos):
                    for pos, dig in zip(tokens_digitos, digitos_lidos):
                        mapa[pos] = dig
                    if all(pos in mapa for pos in posicoes_usadas):
                        break
            except Exception:
                continue

    faltantes_finais = [pos for pos in posicoes_usadas if pos not in mapa]
    if faltantes_finais:
        print(
            f"   [SPRITE][AVISO] Sem mapeamento para backgroundPosition(s): "
            f"{', '.join(faltantes_finais)}."
        )

    if mapa:
        _salvar_cache_sprites(cache_sprites)
    return mapa


def _decodificar_preco_sprite_tokens(
    sprite_tokens: list[str] | None,
    mapa_pos_digito: dict[str, str],
) -> tuple[float | None, str | None]:
    """Reconstrói float BRL a partir de `backgroundPosition` extraídos via getComputedStyle."""
    if not sprite_tokens:
        return None, "sprite_tokens vazio no DOM"
    caracteres: list[str] = []
    for tok in sprite_tokens:
        if tok == "V":
            caracteres.append(".")
            continue
        digito = mapa_pos_digito.get(tok)
        if digito is None:
            return None, f"backgroundPosition '{tok}' sem dígito mapeado"
        caracteres.append(digito)
    try:
        valor = float("".join(caracteres))
        return (valor, None) if valor > 0 else (None, "valor decodificado <= 0")
    except ValueError:
        return None, f"falha ao converter '{''.join(caracteres)}' em float"


def coletar_ofertas_liga(
    page: Page,
    carta: CartaFaltante,
    url_carta: str,
    cache_sprites: dict[str, dict[str, str]],
    sprites_logadas: set[str],
) -> list[list[Any]]:
    """Extrai até as 20 primeiras ofertas válidas em PT-BR (NM/SP) para a variante exigida."""
    _aplicar_filtros_ui_liga(page, carta)

    dados = page.evaluate(
        """({ variante, temNormal }) => {
            if (window.screenfilter && !window.screenfilter.allHtmlCreated) {
                window.screenfilter.createAllHtml();
            }

            const stock = Array.isArray(window.cards_stock) ? window.cards_stock : [];
            const stores = window.screenfilter?.stores || {};
            const qualMap = { '2': 'NM', '3': 'SP' };

            const extrasValidos = (extras) => {
                const ex = Number(extras || 0);
                const vLower = String(variante || '').trim().toLowerCase();
                if (vLower === 'normal') return ex === 0;
                if (vLower === 'reverse foil' || vLower.includes('energy')) {
                    return ex > 0 && ex % 3 === 0 && ex % 43 !== 0 && ex % 47 !== 0;
                }
                if (vLower === 'holofoil') {
                    const ehFoil = ex > 0 && ex % 2 === 0 && ex % 43 !== 0 && ex % 47 !== 0;
                    return temNormal ? ehFoil : (ehFoil || ex === 0);
                }
                if (vLower === 'master ball') return ex > 0 && ex % 43 === 0;
                if (vLower === 'poke ball' || vLower.includes('ball') || vLower.includes('rocket')) {
                    return ex > 0 && ex % 47 === 0;
                }

                // Fallback dinâmico via window.screenfilter.extras caso surja outro padrão na coleção
                const extrasMeta = Object.values(window.screenfilter?.extras || {});
                const vNorm = String(variante || '').toLowerCase().replace(/[^a-z0-9]/g, '');
                const match = extrasMeta.find(m => {
                    const lNorm = String(m?.label || '').toLowerCase().replace(/[^a-z0-9]/g, '');
                    return lNorm && (lNorm === vNorm || lNorm.includes(vNorm) || vNorm.includes(lNorm));
                });
                if (match && Number(match.id) > 0) {
                    return ex > 0 && ex % Number(match.id) === 0;
                }
                return false;
            };

            const filtradas = stock.filter(item =>
                String(item.idioma) === '8' &&
                (String(item.qualid) === '2' || String(item.qualid) === '3') &&
                Number(item.is_graded || 0) === 0 &&
                extrasValidos(item.extras)
            );

            let spriteUrl = null;
            const itensFormatados = filtradas.map(item => {
                let precoTexto = null;
                let spriteTokens = null;

                if (item.precoFinal != null && item.precoFinal !== '') {
                    precoTexto = parseFloat(String(item.precoFinal).replace(',', '.'));
                } else if (item.preco != null && item.preco !== '') {
                    precoTexto = parseFloat(String(item.preco).replace(',', '.'));
                } else {
                    const row = document.getElementById(`mpline_1_${item.id}`);
                    const priceEl = row?.querySelector('.price .new-price');
                    if (priceEl && !priceEl.classList.contains('price-with-image')) {
                        const txt = priceEl.textContent.replace(/[^0-9,.-]/g, '').replace(',', '.');
                        const parsed = parseFloat(txt);
                        if (!Number.isNaN(parsed) && parsed > 0) precoTexto = parsed;
                    } else if (priceEl && priceEl.classList.contains('price-with-image')) {
                        const tokens = [];
                        for (const ch of Array.from(priceEl.children)) {
                            if (ch.classList.contains('imgnum-monet')) continue;
                            const cs = getComputedStyle(ch);
                            const bgImg = cs.backgroundImage || '';
                            if (bgImg.includes('v2.png') || parseFloat(cs.width) <= 4) {
                                tokens.push('V');
                                continue;
                            }
                            if (bgImg.includes('imgnum')) {
                                if (!spriteUrl) {
                                    const m = bgImg.match(/url\\(["']?([^"')]+)["']?\\)/);
                                    if (m) spriteUrl = m[1].startsWith('//') ? 'https:' + m[1] : m[1];
                                }
                                tokens.push(cs.backgroundPosition.trim());
                            }
                        }
                        if (tokens.length > 0) spriteTokens = tokens;
                    }
                }

                const storeInfo = stores[String(item.lj_id)] || stores[item.lj_id] || {};
                const nomeLoja = storeInfo.lj_name || `Loja_${item.lj_id}`;
                const estoque = item.quantFilter != null ? `${item.quantFilter}+` : '1+';

                return {
                    id: item.id,
                    loja: nomeLoja,
                    preco_texto: precoTexto,
                    sprite_tokens: spriteTokens,
                    idioma: 'Português',
                    estado: qualMap[String(item.qualid)] || String(item.qualid),
                    estoque,
                    p: Number(item.p ?? 9999),
                };
            });

            return {
                spriteUrl,
                itens: itensFormatados,
            };
        }""",
        {
            "variante": carta.variante_necessaria,
            "temNormal": carta.tem_versao_normal,
        },
    )

    preco_usd_str = f"{carta.preco_usd:.2f}" if carta.preco_usd is not None else ""
    itens_filtrados = dados["itens"]
    total_filtradas = len(itens_filtrados)

    if total_filtradas == 0:
        return [[
            carta.edicao,
            carta.numero,
            carta.nome,
            carta.variante_necessaria,
            preco_usd_str,
            0,
            "SEM_ESTOQUE",
            "",
            "Português",
            "",
            "0",
            url_carta,
        ]]

    sprite_url = dados["spriteUrl"]
    mapa_pos_digito: dict[str, str] = {}
    if sprite_url and any(it.get("preco_texto") is None and it.get("sprite_tokens") for it in itens_filtrados):
        if sprite_url not in sprites_logadas:
            em_cache = sprite_url in cache_sprites
            print(f"   [SPRITE] URL detectada: {sprite_url} (em cache: {'Sim' if em_cache else 'Não'})")
            sprites_logadas.add(sprite_url)
        mapa_pos_digito = _calibrar_sprite_via_ocr(
            page,
            sprite_url,
            itens_filtrados,
            cache_sprites,
        )

    ofertas: list[dict[str, Any]] = []
    nao_decodificadas = 0
    motivos_falha: list[str] = []
    for item in itens_filtrados:
        preco_brl = item["preco_texto"]
        if preco_brl is None:
            preco_brl, motivo_err = _decodificar_preco_sprite_tokens(
                item.get("sprite_tokens"),
                mapa_pos_digito,
            )
            if preco_brl is None and motivo_err and len(motivos_falha) < 3:
                motivos_falha.append(f"{item['loja']}: {motivo_err}")

        if preco_brl is None or preco_brl <= 0:
            nao_decodificadas += 1
            continue

        ofertas.append({
            "loja": item["loja"],
            "preco_brl": preco_brl,
            "idioma": item["idioma"],
            "estado": item["estado"],
            "estoque": item["estoque"],
            "p": item["p"],
        })

    ofertas.sort(key=lambda o: (o["preco_brl"], o["p"]))
    ofertas = ofertas[:TOP_OFERTAS]

    if not ofertas:
        print(
            f"   [AVISO] {total_filtradas} oferta(s) válida(s), mas não foi possível "
            f"decodificar as {nao_decodificadas} ofertas em sprite. Motivos: {'; '.join(motivos_falha)}"
        )
        return [[
            carta.edicao,
            carta.numero,
            carta.nome,
            carta.variante_necessaria,
            preco_usd_str,
            0,
            "APENAS_SPRITE_SEM_PRECO_TEXTO",
            "",
            "Português",
            "",
            str(total_filtradas),
            url_carta,
        ]]

    if nao_decodificadas > 0:
        print(
            f"   [INFO] {len(ofertas)} oferta(s) extraída(s) "
            f"({nao_decodificadas} não decodificada(s): {'; '.join(motivos_falha)})"
        )

    linhas: list[list[Any]] = []
    for rank, oferta in enumerate(ofertas, start=1):
        linhas.append([
            carta.edicao,
            carta.numero,
            carta.nome,
            carta.variante_necessaria,
            preco_usd_str,
            rank,
            oferta["loja"],
            f"{oferta['preco_brl']:.2f}",
            oferta["idioma"],
            oferta["estado"],
            oferta["estoque"],
            url_carta,
        ])
    return linhas


def carregar_cartas_ja_processadas(csv_path: Path) -> set[tuple[str, str, str]]:
    """Lê (Edicao, Numero_Carta, Variante_Necessaria) já salvos no CSV para permitir retomada."""
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return set()
    processadas: set[tuple[str, str, str]] = set()
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            edicao = (row.get("Edicao") or "").strip()
            num = (row.get("Numero_Carta") or "").strip()
            var = (row.get("Variante_Necessaria") or "").strip()
            if edicao and num and var:
                processadas.add((edicao, num, var))
    return processadas


def anexar_linhas_csv(csv_path: Path, linhas: list[list[Any]]) -> None:
    """Grava incrementalmente as linhas da carta no CSV (criando cabeçalho se novo)."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    arquivo_novo = not csv_path.exists() or csv_path.stat().st_size == 0
    with csv_path.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        if arquivo_novo:
            writer.writerow(CSV_HEADER)
        writer.writerows(linhas)
        f.flush()


def _processar_colecao(
    pkmn_page: Page,
    liga_page: Page,
    colecao_url: str,
    cache_sprites: dict[str, dict[str, str]],
    sprites_logadas: set[str],
) -> None:
    """Navega para uma coleção no pkmn.gg, coleta ofertas na Liga e salva CSV próprio."""
    url_alvo = colecao_url.strip()
    if pkmn_page.url.rstrip("/") != url_alvo.rstrip("/"):
        print(f"\nNavegando na aba dedicada do pkmn.gg para: {url_alvo}")
        pkmn_page.goto(url_alvo, wait_until="domcontentloaded", timeout=TIMEOUT_NAVEGACAO_MS)

    try:
        need_count = _garantir_grid_e_need_pkmn_gg(pkmn_page)
    except Exception as exc_inicial:
        print(
            f"[AVISO] Falha ao carregar '{url_alvo}' ({exc_inicial}). "
            "Tentando 1 reload na aba do pkmn.gg..."
        )
        try:
            pkmn_page.reload(wait_until="domcontentloaded", timeout=TIMEOUT_NAVEGACAO_MS)
            need_count = _garantir_grid_e_need_pkmn_gg(pkmn_page)
        except Exception as exc_reload:
            print(
                f"[ERRO] Coleção '{url_alvo}' não carregou mesmo após reload ({exc_reload}). "
                "Pulando para a próxima coleção."
            )
            return

    if need_count == 0:
        print(f"[INFO] Coleção sem cartas faltantes (Need = 0): {url_alvo}")
        return

    edicao_nome, edicao_slug, cartas = extrair_cartas_pkmn_gg(pkmn_page)
    print(f"Edição detectada: {edicao_nome} | Cartas faltantes mapeadas: {len(cartas)}")

    if LIMITE_TESTE is not None:
        cartas = cartas[:LIMITE_TESTE]
        print(f"LIMITE_TESTE ativo: processando apenas as primeiras {len(cartas)} carta(s).")

    csv_path = PASTA_SAIDA / f"liga_{edicao_slug}.csv"
    ja_processadas = carregar_cartas_ja_processadas(csv_path)
    if ja_processadas:
        print(f"Retomando coleta: {len(ja_processadas)} carta(s) já presentes em {csv_path}.")

    total = len(cartas)
    for idx, carta in enumerate(cartas, start=1):
        chave = (carta.edicao, carta.numero, carta.variante_necessaria)
        if chave in ja_processadas:
            print(
                f"[{idx}/{total}] Pulando {carta.nome} #{carta.numero} "
                f"({carta.variante_necessaria}) — já salva no CSV."
            )
            continue

        contexto_msg = (
            f"[{idx}/{total}] {carta.nome} #{carta.numero} ({carta.variante_necessaria})"
        )
        print(
            f"[{idx}/{total}] Buscando {carta.nome} #{carta.numero} "
            f"({carta.variante_necessaria})..."
        )

        url_resolvida = _resolver_pagina_carta_liga(liga_page, carta, contexto_msg)
        if url_resolvida is None:
            print(f"   [PULADA] {carta.nome} #{carta.numero} pulada manualmente pelo usuário.")
            continue
        linhas = coletar_ofertas_liga(liga_page, carta, url_resolvida, cache_sprites, sprites_logadas)
        anexar_linhas_csv(csv_path, linhas)
        ja_processadas.add(chave)

        if idx < total:
            time.sleep(random.uniform(DELAY_MIN_SEG, DELAY_MAX_SEG))

    print(f"Coleção '{edicao_nome}' concluída! Arquivo salvo em: {csv_path.resolve()}")


def limpar_dados_rastreamento(
    pasta_saida: Path = PASTA_SAIDA,
    sprite_cache_path: Path = ARQUIVO_SPRITE_CACHE,
) -> int:
    """Remove CSVs e arquivos de cache em `pasta_saida` para iniciar o rastreamento do zero."""
    removidos = 0
    if pasta_saida.is_dir():
        for padrao in ("*.csv", "*.tmp"):
            for arquivo in pasta_saida.glob(padrao):
                if arquivo.is_file():
                    arquivo.unlink()
                    removidos += 1

    if sprite_cache_path.is_file():
        sprite_cache_path.unlink()
        removidos += 1

    return removidos


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Rastreador multi-edição (pkmn.gg -> LigaPokémon) via Chrome CDP."
    )
    parser.add_argument(
        "--limpar",
        action="store_true",
        help="Apaga todos os CSVs e cache de sprites em data/edicoes antes de iniciar do zero.",
    )
    args = parser.parse_args(argv)

    if not COLECOES_URLS:
        raise RuntimeError("A lista COLECOES_URLS está vazia. Adicione ao menos uma URL do pkmn.gg.")

    if args.limpar:
        removidos = limpar_dados_rastreamento(PASTA_SAIDA, ARQUIVO_SPRITE_CACHE)
        print(f"Limpeza concluída: {removidos} arquivo(s) removido(s) de '{PASTA_SAIDA}'.")

    PASTA_SAIDA.mkdir(parents=True, exist_ok=True)
    cache_sprites = _carregar_cache_sprites()
    sprites_logadas: set[str] = set()

    with sync_playwright() as p:
        print(f"Conectando ao Chrome via CDP em {CDP_ENDPOINT}...")
        browser = p.chromium.connect_over_cdp(CDP_ENDPOINT)
        if not browser.contexts:
            raise RuntimeError("Nenhum contexto de navegador encontrado no Chrome conectado.")
        context = browser.contexts[0]

        # Mantém exatamente duas abas dedicadas fixas durante toda a execução (sem mexer nas demais)
        pkmn_page, criou_pkmn_page = _obter_aba_dedicada_pkmn_gg(context)
        liga_page = context.new_page()
        print(f"Aba dedicada pkmn.gg: {pkmn_page.url or '(nova aba)'}")
        print(f"Total de coleções na fila: {len(COLECOES_URLS)}")

        try:
            total_colecoes = len(COLECOES_URLS)
            for idx_col, colecao_url in enumerate(COLECOES_URLS, start=1):
                print("\n" + "#" * 78)
                print(f"COLEÇÃO [{idx_col}/{total_colecoes}]: {colecao_url}")
                print("#" * 78)
                _processar_colecao(pkmn_page, liga_page, colecao_url, cache_sprites, sprites_logadas)

            print("\nTodas as coleções de COLECOES_URLS foram processadas!")
        except UserAbortException as exc:
            print(f"\n{exc}")
            print("Dados já gravados nos CSVs de ./dados_edicoes/ foram preservados com segurança.")
        finally:
            for aba, deve_fechar in ((liga_page, True), (pkmn_page, criou_pkmn_page)):
                if deve_fechar:
                    try:
                        aba.close()
                    except Exception:
                        pass


if __name__ == "__main__":
    main()
