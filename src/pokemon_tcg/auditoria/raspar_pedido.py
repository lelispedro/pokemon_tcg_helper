#!/usr/bin/env python3
"""Raspa os itens de um pedido específico na página `Meus Pedidos` (?view=mp/compras).

Conecta-se via CDP (`http://127.0.0.1:9222`) à aba aberta
`https://www.ligapokemon.com.br/?view=mp/compras`, localiza o pedido informado
em `--pedido` (ex.: `MP1399526`), expande os itens de cada loja via
`sale.showItens(<cod>)` e salva o CSV em
`./auditoria_pedidos/pedidos/pedido_<PEDIDO>.csv`.
"""

from __future__ import annotations

import argparse
import csv
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import BrowserContext, Page, sync_playwright

from pokemon_tcg.config import CDP_ENDPOINT as DEFAULT_CDP_ENDPOINT, PEDIDOS_DIR

# ==============================================================================
# CONFIGURAÇÕES
# ==============================================================================

CDP_ENDPOINT = DEFAULT_CDP_ENDPOINT
URL_COMPRAS_LIGA = "https://www.ligapokemon.com.br/?view=mp/compras"

PASTA_PEDIDOS = PEDIDOS_DIR

CSV_HEADER = [
    "Loja",
    "Edicao",
    "Numero_Carta",
    "Nome_Carta",
    "Variante",
    "Quantidade",
    "Preco_Unitario",
    "Estado",
    "Idioma",
]

# ==============================================================================


def _obter_aba_compras_liga(context: BrowserContext) -> Page:
    """Reutiliza a aba `view=mp/compras` aberta no Chrome (ou navega se houver outra aba Liga)."""
    for page in context.pages:
        if "view=mp/compras" in (page.url or "").lower():
            return page

    for page in context.pages:
        if "ligapokemon.com.br" in (page.url or "").lower():
            page.goto(URL_COMPRAS_LIGA, wait_until="domcontentloaded", timeout=30000)
            return page

    raise RuntimeError(
        "Nenhuma aba da LigaPokémon encontrada no Chrome conectado. "
        f"Abra {URL_COMPRAS_LIGA} no Chrome e tente novamente."
    )


def _normalizar_numero_pedido(pedido: str) -> str:
    """Extrai os dígitos de um código como `MP1399526` ou `#MP1399526` -> `1399526`."""
    limpo = (pedido or "").strip().lstrip("#").upper()
    m = re.search(r"(\d+)", limpo)
    if not m:
        raise ValueError(f"Identificador de pedido inválido: '{pedido}'. Exemplo esperado: MP1399526")
    return m.group(1)


def _normalizar_variante(texto: str) -> str:
    """Padroniza o nome da variante para bater com o snapshot do pkmn.gg."""
    t = (texto or "").strip()
    tl = t.lower()
    if not tl or "normal" in tl or "sem extras" in tl:
        return "Normal"
    if "master ball" in tl or "masterball" in tl:
        return "Master Ball"
    if "pokeball" in tl or "poke ball" in tl:
        return "Poke Ball"
    if "reverse" in tl:
        return "Reverse Foil"
    if "foil" in tl or "holo" in tl:
        return "Holofoil"
    return t


def _extrair_ed_num_da_url(href: str) -> tuple[str, str]:
    """Extrai sigla (`ed`) e número (`num`) da URL `view=cards/card`."""
    if not href:
        return "", ""
    try:
        qs = parse_qs(urlparse(href).query)
        ed = (qs.get("ed", [""])[0] or "").strip().upper()
        num = (qs.get("num", [""])[0] or "").strip()
        if not num:
            card_param = qs.get("card", [""])[0] or ""
            m = re.search(r"\((\d+)\s*/", card_param)
            if m:
                num = m.group(1)
        if num.isdigit():
            num = num.zfill(3)
        return ed, num
    except Exception:
        return "", ""


def raspar_pedido_mp(page: Page, num_pedido: str) -> list[dict[str, Any]]:
    """Localiza `#venda_mp_<num_pedido>`, expande cada loja e extrai todos os itens."""
    page.wait_for_load_state("domcontentloaded")
    page.wait_for_selector(f"#venda_mp_{num_pedido}, font.titleorder", state="attached", timeout=15000)

    # 1. Garante que o bloco de lojas do pedido esteja visível e lista as lojas (#pedido_main_<cod>)
    lojas_info = page.evaluate(
        """(numPed) => {
            const vendaMp = document.getElementById(`venda_mp_${numPed}`);
            if (!vendaMp) {
                const disponiveis = Array.from(document.querySelectorAll('font.titleorder'))
                    .map(f => (f.textContent || '').trim())
                    .filter(Boolean);
                return { found: false, disponiveis };
            }

            // Se estiver recolhido em mobile/device view, exibe detalhes
            if (typeof sale !== 'undefined' && typeof sale.showDetails === 'function') {
                if (vendaMp.classList.contains('venda-device')) {
                    try { sale.showDetails(numPed); } catch (e) {}
                }
            }

            const lojas = [];
            const rows = Array.from(vendaMp.querySelectorAll('[id^="pedido_main_"]'));
            for (const row of rows) {
                const cod = row.id.replace('pedido_main_', '').trim();
                const labelEl = row.querySelector('.venda-store label.title');
                const lojaNome = (labelEl?.textContent || '').replace(/\\s+/g, ' ').trim();
                lojas.push({ cod, lojaNome });
            }
            return { found: true, lojas };
        }""",
        num_pedido,
    )

    if not lojas_info.get("found"):
        disponiveis = lojas_info.get("disponiveis") or []
        raise RuntimeError(
            f"Pedido #MP{num_pedido} não encontrado na página atual. "
            f"Pedidos visíveis: {disponiveis}"
        )

    # 2. Para cada loja do pedido, expande via sale.showItens(cod) se ainda não estiver carregada e raspa
    itens_brutos: list[dict[str, Any]] = []
    for loja_meta in lojas_info["lojas"]:
        cod = loja_meta["cod"]
        loja_nome = loja_meta["lojaNome"]
        print(f"  -> Carregando itens da loja '{loja_nome}' (#{cod})...")

        dados_loja = page.evaluate(
            """async ({ cod, lojaNome }) => {
                const container = document.getElementById(`venda_${cod}`);
                if (!container) return { error: 'Container não encontrado' };

                const precisaAbrir = getComputedStyle(container).display === 'none'
                    || Boolean(container.querySelector('.loading-itens'))
                    || container.querySelectorAll('#meucarrinho .itens > .row').length === 0;

                if (precisaAbrir && typeof sale !== 'undefined' && typeof sale.showItens === 'function') {
                    if (getComputedStyle(container).display === 'none') {
                        sale.showItens(Number(cod) || cod);
                    }
                    for (let i = 0; i < 40; i++) {
                        const temLoading = Boolean(container.querySelector('.loading-itens'));
                        const qtdRows = container.querySelectorAll('#meucarrinho .itens > .row').length;
                        if (!temLoading && qtdRows > 0) break;
                        await new Promise(r => setTimeout(r, 250));
                    }
                }

                const limpar = (s) => (s || '').replace(/\\s+/g, ' ').trim();
                const itens = [];
                for (const row of Array.from(container.querySelectorAll('#meucarrinho .itens > .row'))) {
                    const link = row.querySelector('p.cardtitle a[href*="view=cards/card"]')
                        || row.querySelector('a[href*="view=cards/card"]');
                    if (!link) continue;

                    // Variante: vem em td.icone (alert.png) + td.label logo antes de td[editioncard]
                    let varianteTxt = '';
                    const alertImg = row.querySelector('#carrinho-extras td.icone img[src*="alert"]');
                    if (alertImg) {
                        const tdIcone = alertImg.closest('td');
                        const tdLabel = tdIcone?.nextElementSibling;
                        if (tdLabel && tdLabel.classList.contains('label')) {
                            varianteTxt = limpar(tdLabel.textContent);
                        }
                    }

                    const edNome = limpar(
                        row.querySelector('#carrinho-extras td[editioncard] img')?.getAttribute('title')
                        || row.querySelector('#carrinho-extras a[href*="ed="]')?.textContent
                    );
                    const idioma = limpar(
                        row.querySelector('#carrinho-extras td[languagecard] img')?.getAttribute('alt')
                        || row.querySelector('#carrinho-extras td[languagecard] img')?.getAttribute('title')
                    ) || 'Português';
                    const estado = limpar(row.querySelector('#carrinho-extras td[qualitycard]')?.textContent);
                    const qtdTxt = limpar(row.querySelector('.item-estoque')?.textContent);
                    const precoTxt = limpar(row.querySelector('.item-subpreco')?.textContent);

                    itens.push({
                        loja: lojaNome,
                        nome: limpar(link.textContent),
                        href: link.href || link.getAttribute('href') || '',
                        varianteTxt,
                        edNome,
                        idioma,
                        estado,
                        qtdTxt,
                        precoTxt,
                    });
                }
                return { itens };
            }""",
            {"cod": cod, "lojaNome": loja_nome},
        )

        if "error" in dados_loja:
            print(f"     [AVISO] {dados_loja['error']}")
            continue

        itens_brutos.extend(dados_loja["itens"])

    resultados: list[dict[str, Any]] = []
    for raw in itens_brutos:
        ed, num = _extrair_ed_num_da_url(raw["href"])
        nome_limpo = re.sub(r"\s*\(\d+\s*/\s*\d+\)\s*$", "", raw["nome"]).strip()
        variante = _normalizar_variante(raw["varianteTxt"])

        m_qtd = re.search(r"(\d+)", raw["qtdTxt"])
        qtd = m_qtd.group(1) if m_qtd else "1"

        preco = ""
        m_preco = re.search(r"R\$\s*([0-9.]+,[0-9]{2})", raw["precoTxt"])
        if m_preco:
            preco = m_preco.group(1).replace(".", "").replace(",", ".")

        resultados.append({
            "Loja": raw["loja"],
            "Edicao": ed or raw["edNome"],
            "Numero_Carta": num,
            "Nome_Carta": nome_limpo,
            "Variante": variante,
            "Quantidade": qtd,
            "Preco_Unitario": preco,
            "Estado": raw["estado"],
            "Idioma": raw["idioma"],
        })

    return resultados


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Raspa os itens de um pedido na aba aberta '?view=mp/compras' da LigaPokémon."
    )
    parser.add_argument(
        "--pedido",
        required=True,
        type=str,
        help="Código do pedido na LigaPokémon (ex.: MP1399526).",
    )
    args = parser.parse_args()

    num_pedido = _normalizar_numero_pedido(args.pedido)
    codigo_fmt = f"MP{num_pedido}"

    PASTA_PEDIDOS.mkdir(parents=True, exist_ok=True)
    saida_csv = PASTA_PEDIDOS / f"pedido_{codigo_fmt}.csv"

    with sync_playwright() as p:
        print(f"Conectando ao Chrome via CDP em {CDP_ENDPOINT}...")
        browser = p.chromium.connect_over_cdp(CDP_ENDPOINT)
        if not browser.contexts:
            raise RuntimeError("Nenhum contexto encontrado no Chrome conectado.")
        context = browser.contexts[0]
        page = _obter_aba_compras_liga(context)

        print(f"Lendo pedido #{codigo_fmt} na aba: {page.url}")
        itens = raspar_pedido_mp(page, num_pedido)

    if not itens:
        print(f"[AVISO] Nenhum item encontrado para o pedido #{codigo_fmt}.")
        return

    with saida_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADER)
        writer.writeheader()
        writer.writerows(itens)

    lojas_unicas = sorted({item["Loja"] for item in itens})
    print("\n" + "=" * 72)
    print(f"Pedido salvo em: {saida_csv}")
    print(f"Total de cartas raspadas: {len(itens)}")
    print(f"Lojas encontradas ({len(lojas_unicas)}):")
    for loja in lojas_unicas:
        qtd_loja = sum(1 for item in itens if item["Loja"] == loja)
        print(f'  - "{loja}" ({qtd_loja} item(ns))')
    print("=" * 72)


if __name__ == "__main__":
    main()
