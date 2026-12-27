#!/usr/bin/env python3
"""Captura um snapshot completo (Obtida vs. Faltante) das coleções no pkmn.gg.

Conecta-se ao Chrome aberto via CDP (http://127.0.0.1:9222), percorre as URLs
de `COLECOES_URLS` na visualização Grid + filtro Show All e gera um CSV único
auto-numerado em `./auditoria_pedidos/snapshots/snapshot_pkmn_NNN.csv`.
"""

from __future__ import annotations

import csv
import re
from datetime import datetime
from pathlib import Path

from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from pokemon_tcg.config import (
    CDP_ENDPOINT as DEFAULT_CDP_ENDPOINT,
    SNAPSHOTS_DIR,
    load_colecoes_config,
)
from pokemon_tcg.energia import prevenir_suspensao_windows, reforcar_anti_suspensao

# ==============================================================================
# CONFIGURAÇÕES DO USUÁRIO
# ==============================================================================

CDP_ENDPOINT = DEFAULT_CDP_ENDPOINT

_COLECOES_CFG = load_colecoes_config()
COLECOES_URLS: list[str] = list(_COLECOES_CFG.get("colecoes_snapshot", []))

# Overrides de sigla caso o código do pkmn.gg difira da LigaPokémon
MAPA_SIGLAS_OVERRIDE: dict[str, str] = dict(_COLECOES_CFG.get("mapa_siglas_override", {"pitch-black": "PBL"}))

TIMEOUT_NAVEGACAO_MS = 30000

PASTA_SNAPSHOTS = SNAPSHOTS_DIR

CSV_HEADER = [
    "timestamp_coleta",
    "Edicao",
    "Numero_Carta",
    "Nome_Carta",
    "Variante",
    "Status_pkmn",
    "Raridade",
]

# ==============================================================================


def _proximo_arquivo_snapshot(pasta: Path) -> Path:
    """Gera o próximo caminho sequencial `snapshot_pkmn_NNN.csv` sem sobrescrever."""
    pasta.mkdir(parents=True, exist_ok=True)
    maior_num = 0
    for arq in pasta.glob("snapshot_pkmn_*.csv"):
        m = re.fullmatch(r"snapshot_pkmn_(\d+)\.csv", arq.name)
        if m:
            maior_num = max(maior_num, int(m.group(1)))
    return pasta / f"snapshot_pkmn_{maior_num + 1:03d}.csv"


def _obter_aba_dedicada_pkmn_gg(context: BrowserContext) -> tuple[Page, bool]:
    """Reutiliza uma aba do pkmn.gg já aberta ou cria uma nova aba dedicada."""
    for page in context.pages:
        if "pkmn.gg" in (page.url or ""):
            return page, False
    return context.new_page(), True


def _garantir_grid_e_show_all_pkmn_gg(page: Page) -> None:
    """Garante modo Grid e filtro Show All ativos para capturar Obtidas e Faltantes."""
    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(1200)
    page.wait_for_selector('button[role="radio"]', timeout=35000)

    # 1. Garante modo Grid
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

    # 2. Garante filtro Show All ativo (captura tanto Obtida quanto Faltante)
    show_all_status = page.evaluate(
        """() => {
            const radios = Array.from(document.querySelectorAll('button[role="radio"], [role="radio"]'));
            const btn = radios.find(el => /^\\s*Show\\s*All\\b/i.test((el.innerText || '').trim()));
            if (!btn) return { found: false, wasChecked: false };

            const wasChecked = btn.getAttribute('aria-checked') === 'true';
            if (!wasChecked) btn.click();
            return { found: true, wasChecked };
        }"""
    )
    if not show_all_status.get("found"):
        raise RuntimeError("Botão de filtro 'Show All' não encontrado na página do pkmn.gg.")
    if not show_all_status.get("wasChecked"):
        page.wait_for_timeout(1000)

    slug_match = re.search(r"/series/[^/]+/([^/?#]+)", page.url or "")
    seletor_cards = (
        f'a[href*="/{slug_match.group(1)}/"], ' if slug_match else ""
    ) + 'div[style*="content-visibility: auto"] a[href^="/series/"], .tcgds-variant-checkmark'
    page.wait_for_selector(seletor_cards, timeout=40000)


def _scroll_completo_grid_pkmn(page: Page) -> None:
    """Rola o Grid até o final garantindo montagem de todos os cards lazy-loaded."""
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(300)

    for _ in range(80):
        estado = page.evaluate(
            """() => {
                const firstLink = document.querySelector('a[href^="/series/"]');
                let grid = null;
                if (firstLink) {
                    let cardRoot = firstLink;
                    while (
                        cardRoot &&
                        cardRoot.parentElement &&
                        cardRoot.parentElement.querySelectorAll('a[href^="/series/"]').length <= 1
                    ) {
                        cardRoot = cardRoot.parentElement;
                    }
                    grid = cardRoot.parentElement;
                }
                const placeholders = grid
                    ? grid.querySelectorAll(':scope > div[aria-hidden="true"]').length
                    : 0;
                const y = window.scrollY;
                const h = document.documentElement.scrollHeight;
                const vh = window.innerHeight;
                window.scrollBy(0, Math.floor(vh * 0.8));
                return { placeholders, atBottom: y + vh >= h - 5 };
            }"""
        )
        page.wait_for_timeout(300)
        if estado["atBottom"] and estado["placeholders"] == 0:
            break

    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    page.wait_for_timeout(600)


def extrair_snapshot_colecao(page: Page, timestamp_coleta: str) -> tuple[str, list[list[str]]]:
    """Extrai todas as cartas e variantes visíveis no card com status Obtida/Faltante."""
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
                    return { variant, checked };
                }).filter(c => c.variant);

                const name = cardProp?.name || link.textContent.trim();
                const numberDisplay = cardProp?.numberDisplay
                    || (link.getAttribute('href').split('/').pop() || '').padStart(3, '0');
                const rarity = String(cardProp?.rarity || cardProp?.rarityName || cardProp?.rarityDisplay || '').trim();

                itens.push({ name, numberDisplay, rarity, checks });
            }

            return { setName, setSlug, setCode, itens };
        }"""
    )

    if "error" in dados:
        raise RuntimeError(dados["error"])

    set_slug = dados["setSlug"]
    set_name = dados["setName"]
    sigla = MAPA_SIGLAS_OVERRIDE.get(set_slug) or dados["setCode"] or set_slug.upper()
    edicao_label = f"{set_name} ({sigla})"

    linhas: list[list[str]] = []
    for item in dados["itens"]:
        vistas: set[str] = set()
        for chk in item["checks"]:
            var = chk["variant"]
            if var in vistas:
                continue
            vistas.add(var)
            status = "Obtida" if chk["checked"] else "Faltante"
            linhas.append([
                timestamp_coleta,
                edicao_label,
                str(item["numberDisplay"]),
                str(item["name"]),
                var,
                status,
                str(item.get("rarity", "")),
            ])

    return edicao_label, linhas


def main() -> None:
    if not COLECOES_URLS:
        raise RuntimeError("A lista COLECOES_URLS está vazia.")

    timestamp_coleta = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    saida_csv = _proximo_arquivo_snapshot(PASTA_SNAPSHOTS)

    todas_linhas: list[list[str]] = []
    with prevenir_suspensao_windows(), sync_playwright() as p:
        print(f"Conectando ao Chrome via CDP em {CDP_ENDPOINT}...")
        browser = p.chromium.connect_over_cdp(CDP_ENDPOINT)
        if not browser.contexts:
            raise RuntimeError("Nenhum contexto encontrado no Chrome conectado.")
        context = browser.contexts[0]
        pkmn_page, criou_aba = _obter_aba_dedicada_pkmn_gg(context)

        try:
            total = len(COLECOES_URLS)
            for idx, url in enumerate(COLECOES_URLS, start=1):
                reforcar_anti_suspensao()
                url_limpa = url.strip()
                print(f"\n[{idx}/{total}] Capturando snapshot de: {url_limpa}")
                if pkmn_page.url.rstrip("/") != url_limpa.rstrip("/"):
                    pkmn_page.goto(url_limpa, wait_until="domcontentloaded", timeout=TIMEOUT_NAVEGACAO_MS)

                try:
                    _garantir_grid_e_show_all_pkmn_gg(pkmn_page)
                except Exception as exc_inicial:
                    print(f"  [AVISO] Falha ao carregar ({exc_inicial}). Tentando 1 reload...")
                    pkmn_page.reload(wait_until="domcontentloaded", timeout=TIMEOUT_NAVEGACAO_MS)
                    _garantir_grid_e_show_all_pkmn_gg(pkmn_page)

                edicao_label, linhas = extrair_snapshot_colecao(pkmn_page, timestamp_coleta)
                obtidas = sum(1 for l in linhas if l[5] == "Obtida")
                faltantes = sum(1 for l in linhas if l[5] == "Faltante")
                print(
                    f"  -> {edicao_label}: {len(linhas)} variante(s) "
                    f"(Obtidas={obtidas} | Faltantes={faltantes})"
                )
                todas_linhas.extend(linhas)
        finally:
            if criou_aba:
                try:
                    pkmn_page.close()
                except Exception:
                    pass

    with saida_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_HEADER)
        writer.writerows(todas_linhas)

    total_obt = sum(1 for l in todas_linhas if l[5] == "Obtida")
    total_fal = sum(1 for l in todas_linhas if l[5] == "Faltante")
    print("\n" + "=" * 72)
    print(f"Snapshot salvo em: {saida_csv}")
    print(f"Total de registros: {len(todas_linhas)} | Obtidas={total_obt} | Faltantes={total_fal}")
    print("=" * 72)


if __name__ == "__main__":
    main()
