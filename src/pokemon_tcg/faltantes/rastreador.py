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
from pokemon_tcg.energia import prevenir_suspensao_windows, reforcar_anti_suspensao
from pokemon_tcg.liga_common import (
    JS_COLETAR_OFERTAS_CARDS_STOCK,
    resolver_seletor_variante_liga as _resolver_seletor_variante_liga,
    seletores_ui_para_variante,
)
from pokemon_tcg.liga_navegacao import (
    UserAbortException,
    aguardar_resolucao_humana_terminal as _aguardar_resolucao_humana,
    resolver_pagina_carta_liga as _resolver_pagina_carta_liga_base,
)
from pokemon_tcg.liga_sprites import (
    ARQUIVO_SPRITE_CACHE_PADRAO,
    SPRITE_CACHE_INICIAL,
    SPRITE_TEMPLATES_B64,
    calibrar_sprite_via_ocr as _calibrar_sprite_via_ocr_base,
    carregar_cache_sprites as _carregar_cache_sprites_base,
    decodificar_preco_sprite_tokens as _decodificar_preco_sprite_tokens,
)
from pokemon_tcg.normalizacao import resolve_liga_total_base, resolver_sigla_colecao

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
MAPA_SIGLAS_OVERRIDE: dict[str, str] = dict(_COLECOES_CFG.get("mapa_siglas_override", {"pitch-black": "PBL"}))

ARQUIVO_SPRITE_CACHE = PASTA_SAIDA / "sprite_cache.json"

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
    sigla = resolver_sigla_colecao(set_slug, dados["setCode"], MAPA_SIGLAS_OVERRIDE, para_liga=False)
    sigla_liga = resolver_sigla_colecao(set_slug, dados["setCode"], MAPA_SIGLAS_OVERRIDE, para_liga=True)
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
                    sigla_edicao=sigla_liga,
                    numero=item["numberDisplay"],
                    total_base=resolve_liga_total_base(sigla_liga, item["totalDisplay"]),
                    nome=item["name"],
                    variante_necessaria=variante,
                    tem_versao_normal=bool(item["hasNormal"]),
                    preco_usd=float(preco_usd) if preco_usd is not None else None,
                )
            )

    return set_name, set_slug.replace("-", "_"), cartas


def _resolver_pagina_carta_liga(
    page: Page,
    carta: CartaFaltante,
    contexto_carta: str,
) -> str | None:
    """Abre a página exata da carta na LigaPokémon ou pausa para resolução manual."""
    return _resolver_pagina_carta_liga_base(
        page=page,
        nome=carta.nome,
        numero=carta.numero,
        total_base=carta.total_base,
        sigla_edicao=carta.sigla_edicao,
        contexto_carta=contexto_carta,
        pause_handler=_aguardar_resolucao_humana,
        timeout_navegacao_ms=TIMEOUT_NAVEGACAO_MS,
        timeout_estrutura_ms=TIMEOUT_ESTRUTURA_MS,
    )


def _aplicar_filtros_ui_liga(page: Page, carta: CartaFaltante) -> None:
    """Marca os checkboxes de Português, NM/SP e Variante no DOM quando presentes."""
    seletores = seletores_ui_para_variante(carta.variante_necessaria)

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
    return _carregar_cache_sprites_base(ARQUIVO_SPRITE_CACHE)


def _calibrar_sprite_via_ocr(
    page: Page,
    sprite_url: str,
    ofertas_filtradas: list[dict[str, Any]],
    cache_sprites: dict[str, dict[str, str]],
) -> dict[str, str]:
    return _calibrar_sprite_via_ocr_base(
        page, sprite_url, ofertas_filtradas, cache_sprites, ARQUIVO_SPRITE_CACHE
    )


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
        JS_COLETAR_OFERTAS_CARDS_STOCK,
        {
            "variante": carta.variante_necessaria,
            "permitirNormalNoHolo": not carta.tem_versao_normal,
            "estadosPreferidos": ["2", "3"],
            "fallbackOutrasConservacoes": False,
            "incluirInfoLoja": True,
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


def carregar_cartas_ja_processadas(csv_path: Path) -> set[tuple[str, str, str, str]]:
    """Lê (Edicao, Numero_Carta, Nome_Carta, Variante_Necessaria) já salvos no CSV para permitir retomada."""
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return set()
    processadas: set[tuple[str, str, str, str]] = set()
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            edicao = (row.get("Edicao") or "").strip()
            num = (row.get("Numero_Carta") or "").strip()
            nome = " ".join((row.get("Nome_Carta") or "").strip().lower().split())
            var = (row.get("Variante_Necessaria") or "").strip()
            if edicao and num and var:
                processadas.add((edicao, num, nome, var))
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
    ultima_chave_pagina: tuple[str, str, str] | None = None
    ultima_url_resolvida: str | None = None
    for idx, carta in enumerate(cartas, start=1):
        nome_norm = " ".join(carta.nome.strip().lower().split())
        chave = (carta.edicao, carta.numero, nome_norm, carta.variante_necessaria)
        if chave in ja_processadas:
            print(
                f"[{idx}/{total}] Pulando {carta.nome} #{carta.numero} "
                f"({carta.variante_necessaria}) — já salva no CSV."
            )
            continue

        contexto_msg = (
            f"[{idx}/{total}] {carta.nome} #{carta.numero} ({carta.variante_necessaria})"
        )
        chave_pagina = (carta.sigla_edicao, carta.numero, nome_norm)
        if ultima_chave_pagina == chave_pagina and ultima_url_resolvida:
            url_resolvida = ultima_url_resolvida
            print(
                f"[{idx}/{total}] Reaproveitando aba já aberta para {carta.nome} #{carta.numero} "
                f"({carta.variante_necessaria})..."
            )
        else:
            print(
                f"[{idx}/{total}] Buscando {carta.nome} #{carta.numero} "
                f"({carta.variante_necessaria})..."
            )
            url_resolvida = _resolver_pagina_carta_liga(liga_page, carta, contexto_msg)
            if url_resolvida is None:
                print(f"   [PULADA] {carta.nome} #{carta.numero} pulada manualmente pelo usuário.")
                continue
            ultima_chave_pagina = chave_pagina
            ultima_url_resolvida = url_resolvida

        linhas = coletar_ofertas_liga(liga_page, carta, url_resolvida, cache_sprites, sprites_logadas)
        anexar_linhas_csv(csv_path, linhas)
        ja_processadas.add(chave)

        proxima_mesma_carta = (
            idx < total
            and (
                cartas[idx].sigla_edicao,
                cartas[idx].numero,
                " ".join(cartas[idx].nome.strip().lower().split()),
            )
            == chave_pagina
        )
        if idx < total and not proxima_mesma_carta:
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

    with prevenir_suspensao_windows(), sync_playwright() as p:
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
                reforcar_anti_suspensao()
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
