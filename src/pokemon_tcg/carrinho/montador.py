#!/usr/bin/env python3
"""Automatiza a montagem de carrinhos por loja na LigaPokémon via Chrome CDP.

Lê o arquivo gerado pelo otimizador (`melhor_carrinho_detalhado.csv`), agrupa
os itens por loja e, conectado à sessão autenticada do Chrome na porta 9222,
valida cada anúncio (Português, NM/SP, variante exata) antes de clicar em
Comprar. Suporta modo simulação (`MODO_SIMULACAO = True`) e retomada via
`log_carrinhos_liga.csv`.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import random
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.async_api import (
    BrowserContext,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from pokemon_tcg.config import (
    CDP_ENDPOINT as DEFAULT_CDP_ENDPOINT,
    COMPRAS_DIR,
    get_env_bool,
)

# ==============================================================================
# CONFIGURAÇÕES DO USUÁRIO — AJUSTE CONFORME NECESSÁRIO
# ==============================================================================

# Endpoint CDP do Chrome iniciado com --remote-debugging-port=9222
CDP_ENDPOINT = DEFAULT_CDP_ENDPOINT

# Arquivo de entrada gerado pelo otimizador (ou padrão melhor_carrinho_detalhado*.csv)
ARQUIVO_CARRINHO_PADRAO = COMPRAS_DIR / "melhor_carrinho_detalhado.csv"

# Log incremental de itens adicionados e pendentes de revisão
ARQUIVO_LOG = COMPRAS_DIR / "log_carrinhos_liga.csv"

# True = apenas simula e mostra no terminal sem clicar em Comprar.
# False (ou passar --executar na linha de comando) = adiciona de fato ao carrinho.
MODO_SIMULACAO = get_env_bool("MODO_SIMULACAO", True)

# Opcional: filtrar uma única loja (ex.: "PlayGround"). None = processa todas as lojas.
LOJA_FILTRO: str | None = None

# Opcional: filtrar uma única edição (ex.: "DRI" ou "Destined Rivals"). None = todas.
EDICAO_FILTRO: str | None = None

# Intervalo aleatório curto (em segundos) entre ações na LigaPokémon por aba
DELAY_MIN_SEG = 2.0
DELAY_MAX_SEG = 4.0

# Quantidade padrão de abas paralelas da LigaPokémon (1 = sequencial)
ABAS_PADRAO = 1

# Intervalo mínimo global (em segundos) entre navegações (goto) quando --abas > 1
INTERVALO_MIN_GLOBAL_NAV_SEG = 1.2

TIMEOUT_NAVEGACAO_MS = 30000
TIMEOUT_ESTRUTURA_MS = 7000

URL_CARRINHO_LIGA = "https://www.ligapokemon.com.br/?view=mp/carrinho&open=1"

SELETORES_ESTRUTURA_LIGA = (
    "#marketplace-stores, #marketplace-filter, "
    "#marketplace-stores-noregisters, #no-card-found, "
    "a[href*='view=cards/card']"
)

# ==============================================================================

LOG_HEADER = [
    "Loja",
    "Edicao",
    "Numero",
    "Nome",
    "Variante",
    "Estado_Esperado",
    "Preco_Esperado_BRL",
    "Status",
    "Motivo",
    "URL_Liga",
]

ALIASES_CARRINHO = {
    "cenario": {"cenario_max_lojas", "cenário_max_lojas", "cenario", "cenário"},
    "loja": {"loja", "nome da loja", "nome_loja"},
    "edicao": {"edicao", "edição"},
    "numero": {"numero", "número", "numero_carta"},
    "nome": {"nome", "nome_carta"},
    "variante": {"variante", "variante_necessaria"},
    "preco_brl": {"preco_brl", "preço brl", "preco brl"},
    "estado": {"estado"},
    "url": {
        "url",
        "url_liga",
        "link direto da ligapokemon",
        "link direto da ligapokémon",
        "url da carta na ligapokemon",
        "url da carta na ligapokémon",
    },
}


class UserAbortException(Exception):
    """Encerramento controlado solicitado pelo usuário."""


@dataclass
class ItemCarrinho:
    loja: str
    edicao: str
    numero: str
    nome: str
    variante: str
    preco_esperado: str
    estado_esperado: str
    url_liga: str

    @property
    def chave(self) -> tuple[str, str, str, str]:
        return (
            self.loja.strip().lower(),
            self.edicao.strip().lower(),
            self.numero.strip(),
            self.variante.strip().lower(),
        )


def _resolver_arquivo_carrinho(caminho_cli: str | None, cenario: int | None = None) -> Path:
    if caminho_cli:
        p = Path(caminho_cli)
        if not p.exists():
            raise FileNotFoundError(f"Arquivo de carrinho não encontrado: {p}")
        return p

    if cenario is not None:
        cenario_csv = COMPRAS_DIR / f"carrinho_cenario_{cenario}_lojas.csv"
        if cenario_csv.exists():
            return cenario_csv
        consolidado_cenarios = COMPRAS_DIR / "todos_cenarios_detalhado.csv"
        if consolidado_cenarios.exists():
            return consolidado_cenarios
        raise FileNotFoundError(
            f"Arquivo do cenário {cenario} não encontrado (esperado '{cenario_csv}' "
            "ou 'todos_cenarios_detalhado.csv'). Execute primeiro 'python -m pokemon_tcg otimizar'."
        )

    if ARQUIVO_CARRINHO_PADRAO.exists():
        return ARQUIVO_CARRINHO_PADRAO

    candidatos = sorted(COMPRAS_DIR.glob("melhor_carrinho_detalhado*.csv"))
    if candidatos:
        return candidatos[0]

    raise FileNotFoundError(
        "Nenhum arquivo 'melhor_carrinho_detalhado*.csv' encontrado. "
        "Execute primeiro 'python -m pokemon_tcg otimizar' ou informe --arquivo."
    )


def _mapear_colunas(fieldnames: list[str] | None) -> dict[str, str]:
    if not fieldnames:
        return {}
    norm = {re.sub(r"\s+", " ", c.strip().lower()): c for c in fieldnames}
    mapa: dict[str, str] = {}
    for canonico, aliases in ALIASES_CARRINHO.items():
        for alias in aliases:
            if alias in norm:
                mapa[canonico] = norm[alias]
                break
    return mapa


def _corresponde_edicao(edicao: str, edicao_filtro: str) -> bool:
    """Verifica se a edição da linha corresponde ao filtro (nome completo, sigla ou trecho)."""
    ed_norm = edicao.strip().lower()
    flt_norm = edicao_filtro.strip().lower()
    if not flt_norm:
        return True
    if ed_norm == flt_norm:
        return True
    if f"({flt_norm})" in ed_norm:
        return True
    nome_sem_sigla = ed_norm.split("(")[0].strip()
    if nome_sem_sigla == flt_norm:
        return True
    if len(flt_norm) > 4 and flt_norm in ed_norm:
        return True
    return False


def carregar_itens_por_loja(
    csv_path: Path,
    loja_filtro: str | None = None,
    edicao_filtro: str | None = None,
    cenario_filtro: int | None = None,
) -> dict[str, list[ItemCarrinho]]:
    """Lê o CSV otimizado e agrupa as cartas por Loja."""
    por_loja: dict[str, list[ItemCarrinho]] = defaultdict(list)

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        amostra = f.read(4096)
        f.seek(0)
        delim = ";" if amostra.count(";") > amostra.count(",") else ","
        leitor = csv.DictReader(f, delimiter=delim)
        col = _mapear_colunas(list(leitor.fieldnames or []))

        for row in leitor:
            if cenario_filtro is not None and "cenario" in col:
                val_cen = (row.get(col["cenario"], "") or "").strip()
                if val_cen != str(cenario_filtro):
                    continue
            loja = (row.get(col.get("loja", ""), "") or "").strip()
            url = (row.get(col.get("url", ""), "") or "").strip()
            edicao = (row.get(col.get("edicao", ""), "") or "").strip()
            if not loja or not url:
                continue
            if loja_filtro and loja.lower() != loja_filtro.strip().lower():
                continue
            if edicao_filtro and not _corresponde_edicao(edicao, edicao_filtro):
                continue

            item = ItemCarrinho(
                loja=loja,
                edicao=edicao,
                numero=(row.get(col.get("numero", ""), "") or "").strip(),
                nome=(row.get(col.get("nome", ""), "") or "").strip(),
                variante=(row.get(col.get("variante", ""), "") or "").strip() or "Normal",
                preco_esperado=(row.get(col.get("preco_brl", ""), "") or "").strip(),
                estado_esperado=(row.get(col.get("estado", ""), "") or "").strip().upper(),
                url_liga=url,
            )
            por_loja[loja].append(item)

    return dict(por_loja)


def carregar_ja_adicionados(log_path: Path) -> set[tuple[str, str, str, str]]:
    """Lê do log os itens já marcados como ADICIONADO para retomada sem duplicatas."""
    if not log_path.exists() or log_path.stat().st_size == 0:
        return set()
    adicionados: set[tuple[str, str, str, str]] = set()
    with log_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("Status") or "").strip().upper() != "ADICIONADO":
                continue
            chave = (
                (row.get("Loja") or "").strip().lower(),
                (row.get("Edicao") or "").strip().lower(),
                (row.get("Numero") or "").strip(),
                (row.get("Variante") or "").strip().lower(),
            )
            adicionados.add(chave)
    return adicionados


def registrar_log(
    log_path: Path,
    item: ItemCarrinho,
    status: str,
    motivo: str,
) -> None:
    """Grava incrementalmente o resultado de um item em `log_carrinhos_liga.csv`."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    novo = not log_path.exists() or log_path.stat().st_size == 0
    with log_path.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        if novo:
            writer.writerow(LOG_HEADER)
        writer.writerow([
            item.loja,
            item.edicao,
            item.numero,
            item.nome,
            item.variante,
            item.estado_esperado,
            item.preco_esperado,
            status,
            motivo,
            item.url_liga,
        ])
        f.flush()


async def _obter_abas_dedicadas_liga(
    context: BrowserContext,
    qtd_abas: int,
) -> list[tuple[Page, bool]]:
    """Reutiliza até `qtd_abas` abas da LigaPokémon já abertas e cria o restante."""
    abas: list[tuple[Page, bool]] = []
    for page in context.pages:
        if "ligapokemon.com.br" in (page.url or ""):
            abas.append((page, False))
            if len(abas) >= qtd_abas:
                break
    while len(abas) < qtd_abas:
        nova = await context.new_page()
        abas.append((nova, True))
    return abas


async def _detectar_verificacao_humana(page: Page) -> str | None:
    """Detecta bloqueio/CAPTCHA ativo sem falso positivo por scripts passivos."""
    titulos_desafio = (
        "just a moment",
        "um momento",
        "attention required",
        "access denied",
        "verify you are human",
        "verifique se você é humano",
    )

    try:
        await page.wait_for_selector(SELETORES_ESTRUTURA_LIGA, timeout=TIMEOUT_ESTRUTURA_MS)
    except PlaywrightTimeoutError:
        pass

    try:
        info = await page.evaluate(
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
        return f"[ALERTA] Falha ao inspecionar DOM ({exc})"

    if any(t in info["title"] for t in titulos_desafio):
        return f"[ALERTA] Título de desafio detectado ('{info['rawTitle']}')"

    if info["hasMainDom"] or info["hasStock"]:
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
    frase = next((f for f in frases_bloqueio if f in info["bodyText"]), None)
    if frase:
        return f"[ALERTA] Bloqueio ativo detectado sem estrutura da carta ('{frase}')"

    return (
        f"[ALERTA] Estrutura da carta ausente após {TIMEOUT_ESTRUTURA_MS // 1000}s "
        f"(título: '{info['rawTitle']}')"
    )


async def _aguardar_resolucao_humana(
    page: Page,
    motivo: str,
    item: ItemCarrinho,
    tag_aba: str,
) -> str:
    """Pausa imediatamente e aguarda intervenção humana no Chrome."""
    print("\a", end="", flush=True)
    print(f"\n{tag_aba}{motivo}")
    print("=" * 78)
    print("⚠️  VERIFICAÇÃO HUMANA / BLOQUEIO DETECTADO NA LIGAPOKÉMON!")
    print(f"Loja: {item.loja} | Carta: {item.nome} #{item.numero} ({item.variante})")
    print(f"URL atual: {page.url}")
    print("Resolva o desafio diretamente na janela do Chrome conectada.")
    print("  [c] ou ENTER : Prosseguir / tentar novamente")
    print("  [p]          : Marcar este item como PENDENTE_REVISAO e pular")
    print("  [s]          : Sair do script preservando o log")
    print("=" * 78)

    while True:
        resp = (await asyncio.to_thread(input, "Escolha [c / p / s]: ")).strip().lower()
        if resp in {"s", "sair"}:
            raise UserAbortException("Execução interrompida pelo usuário.")
        if resp in {"p", "pular"}:
            return "pular"
        if resp in {"", "c", "continuar"}:
            return "continuar"


class _ControleConcorrencia:
    """Coordena locks de segurança, rate limit de navegação e pausa humana."""

    def __init__(self, qtd_abas: int) -> None:
        self.qtd_abas = qtd_abas
        self.lock_csv = asyncio.Lock()
        self.lock_ajax_carrinho = asyncio.Lock()
        self.lock_humano = asyncio.Lock()
        self.lock_nav = asyncio.Lock()
        self.pausa_event = asyncio.Event()
        self.pausa_event.set()
        self.abort_event = asyncio.Event()
        self._ultimo_goto_ts = 0.0

    async def aguardar_se_pausado(self) -> None:
        await self.pausa_event.wait()
        if self.abort_event.is_set():
            raise UserAbortException("Execução interrompida pelo usuário.")

    async def navegar_com_rate_limit(self, page: Page, url: str) -> None:
        if page.url.rstrip("/") == url.rstrip("/"):
            return
        if self.qtd_abas > 1:
            async with self.lock_nav:
                agora = time.monotonic()
                espera = INTERVALO_MIN_GLOBAL_NAV_SEG - (agora - self._ultimo_goto_ts)
                if espera > 0:
                    await asyncio.sleep(espera)
                self._ultimo_goto_ts = time.monotonic()
        await page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_NAVEGACAO_MS)


async def _navegar_carta_com_protecao(
    page: Page,
    item: ItemCarrinho,
    ctrl: _ControleConcorrencia,
    tag_aba: str,
) -> bool:
    """Navega para `item.url_liga` se necessário; retorna False se usuário optar por pular."""
    while True:
        await ctrl.aguardar_se_pausado()
        await ctrl.navegar_com_rate_limit(page, item.url_liga)
        motivo = await _detectar_verificacao_humana(page)
        if motivo is None:
            return True

        async with ctrl.lock_humano:
            # Pausa outras abas enquanto o usuário resolve o desafio
            ctrl.pausa_event.clear()
            try:
                motivo_recheck = await _detectar_verificacao_humana(page)
                if motivo_recheck is None:
                    return True
                acao = await _aguardar_resolucao_humana(page, motivo_recheck, item, tag_aba)
            except UserAbortException:
                ctrl.abort_event.set()
                raise
            finally:
                ctrl.pausa_event.set()

        if acao == "pular":
            return False
        if await _detectar_verificacao_humana(page) is None:
            return True


def _resolver_seletor_variante_liga(variante: str) -> str | None:
    """Mapeia a variante do CSV para o checkbox correspondente na LigaPokémon."""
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


async def _aplicar_filtros_e_localizar_oferta(page: Page, item: ItemCarrinho) -> dict[str, Any]:
    """Aplica filtros estritos na UI e localiza o anúncio da loja específica."""
    seletor_variante = _resolver_seletor_variante_liga(item.variante)

    seletores = ["#field_6_7", "#field_5_1", "#field_5_2"]
    if seletor_variante:
        seletores.append(seletor_variante)

    await page.evaluate(
        """(seletores) => {
            if (window.screenfilter && !window.screenfilter.allHtmlCreated) {
                window.screenfilter.createAllHtml();
            }
            for (const sel of seletores) {
                const cb = document.querySelector(sel);
                if (cb && !cb.checked && !cb.disabled) {
                    cb.click();
                }
            }
            if (window.screenfilter && !window.screenfilter.allHtmlCreated) {
                window.screenfilter.createAllHtml();
            }
        }""",
        seletores,
    )
    await page.wait_for_timeout(250)

    return await page.evaluate(
        """({ lojaAlvo, varianteAlvo, estadoEsperado }) => {
            const stock = Array.isArray(window.cards_stock) ? window.cards_stock : [];
            const stores = window.screenfilter?.stores || {};
            const qualMap = { '2': 'NM', '3': 'SP' };
            const alvoNorm = lojaAlvo.trim().toLowerCase();

            const extrasCompativel = (extras) => {
                const ex = Number(extras || 0);
                const vLower = String(varianteAlvo || '').trim().toLowerCase();
                if (vLower === 'normal') return ex === 0;
                if (vLower === 'reverse foil' || vLower.includes('energy')) {
                    return ex > 0 && ex % 3 === 0 && ex % 43 !== 0 && ex % 47 !== 0;
                }
                if (vLower === 'holofoil') {
                    const ehFoil = ex > 0 && ex % 2 === 0 && ex % 43 !== 0 && ex % 47 !== 0;
                    return ehFoil || ex === 0;
                }
                if (vLower === 'master ball') return ex > 0 && ex % 43 === 0;
                if (vLower === 'poke ball' || vLower.includes('ball') || vLower.includes('rocket')) {
                    return ex > 0 && ex % 47 === 0;
                }

                // Fallback dinâmico via window.screenfilter.extras caso surja outro padrão na coleção
                const extrasMeta = Object.values(window.screenfilter?.extras || {});
                const vNorm = String(varianteAlvo || '').toLowerCase().replace(/[^a-z0-9]/g, '');
                const match = extrasMeta.find(m => {
                    const lNorm = String(m?.label || '').toLowerCase().replace(/[^a-z0-9]/g, '');
                    return lNorm && (lNorm === vNorm || lNorm.includes(vNorm) || vNorm.includes(lNorm));
                });
                if (match && Number(match.id) > 0) {
                    return ex > 0 && ex % Number(match.id) === 0;
                }
                return false;
            };

            const candidatosLoja = [];
            for (const s of stock) {
                const info = stores[String(s.lj_id)] || stores[s.lj_id] || {};
                const nomeLoja = (info.lj_name || '').trim();
                if (nomeLoja.toLowerCase() !== alvoNorm) continue;

                const idiomaOk = String(s.idioma) === '8';
                const estadoStr = qualMap[String(s.qualid)] || String(s.qualid);
                const estadoOk = String(s.qualid) === '2' || String(s.qualid) === '3';
                const gradedOk = Number(s.is_graded || 0) === 0;
                const varianteOk = extrasCompativel(s.extras);

                candidatosLoja.push({
                    id: s.id,
                    p: Number(s.p ?? 9999),
                    idiomaOk,
                    estadoOk,
                    estadoStr,
                    gradedOk,
                    varianteOk,
                    hasBtn: Boolean(document.getElementById(`addtocart_${s.id}`)),
                });
            }

            const validos = candidatosLoja.filter(
                c => c.idiomaOk && c.estadoOk && c.gradedOk && c.varianteOk && c.hasBtn
            );
            if (validos.length === 0) {
                return {
                    encontrado: false,
                    qtdAnunciosLoja: candidatosLoja.length,
                    detalheRejeicao: candidatosLoja.slice(0, 3),
                };
            }

            // Prioriza o mesmo estado esperado e a menor posição `p` (menor preço)
            validos.sort((a, b) => {
                const matchA = a.estadoStr === estadoEsperado ? 0 : 1;
                const matchB = b.estadoStr === estadoEsperado ? 0 : 1;
                return (matchA - matchB) || (a.p - b.p);
            });

            return {
                encontrado: true,
                oferta: validos[0],
            };
        }""",
        {
            "lojaAlvo": item.loja,
            "varianteAlvo": item.variante,
            "estadoEsperado": item.estado_esperado,
        },
    )


async def _clicar_adicionar_ao_carrinho(page: Page, oferta_id: int) -> tuple[bool, str]:
    """Define quantidade 1, clica em #addtocart_<id> e aguarda resposta AJAX."""
    alertas: list[str] = []

    def _on_dialog(dialog: Any) -> None:
        alertas.append(dialog.message)
        asyncio.create_task(dialog.accept())

    page.on("dialog", _on_dialog)
    try:
        # Garante que a linha da loja esteja visível mesmo se algum filtro CSS ocultou
        await page.evaluate(
            """(id) => {
                const row = document.getElementById(`mpline_1_${id}`);
                if (row && getComputedStyle(row).display === 'none') {
                    row.style.display = 'grid';
                }
                const inp = document.getElementById(`mpitem_${id}`);
                if (inp) inp.value = '1';
            }""",
            oferta_id,
        )

        btn = page.locator(f"#addtocart_{oferta_id}")
        await btn.scroll_into_view_if_needed(timeout=5000)
        await btn.click(timeout=5000)

        # Aguarda o spinner #addtocart_loading_<id> concluir a requisição POST /ajax/mp/carrinho.php
        loading = page.locator(f"#addtocart_loading_{oferta_id}")
        try:
            await loading.wait_for(state="hidden", timeout=8000)
        except PlaywrightTimeoutError:
            pass
        await page.wait_for_timeout(500)

        if alertas:
            return False, f"Alerta da LigaPokémon ao adicionar: {' | '.join(alertas)}"
        return True, "Adicionado ao carrinho via #addtocart"
    except Exception as exc:
        return False, f"Erro ao clicar em #addtocart_{oferta_id}: {exc}"
    finally:
        page.remove_listener("dialog", _on_dialog)


class _AgendadorLojas:
    """Distribui lojas separadas primeiro; depois permite colaboração na mesma loja."""

    def __init__(self, por_loja: dict[str, list[ItemCarrinho]]) -> None:
        self.ordem_lojas = list(por_loja.keys())
        self.filas: dict[str, deque[tuple[int, ItemCarrinho]]] = {
            loja: deque(enumerate(itens, start=1))
            for loja, itens in por_loja.items()
        }
        self.totais_loja = {loja: len(itens) for loja, itens in por_loja.items()}
        self.lojas_sem_dono: deque[str] = deque(self.ordem_lojas)
        self.em_andamento: dict[str, int] = defaultdict(int)
        self.resumos_loja: dict[str, dict[str, int]] = {
            loja: {"adicionados": 0, "pulados_log": 0, "pendentes": 0, "simulados": 0}
            for loja in self.ordem_lojas
        }
        self.resumo_impresso: set[str] = set()
        self.lock = asyncio.Lock()

    async def obter_proximo_item(
        self,
        loja_preferida: str | None,
    ) -> tuple[str, int, int, ItemCarrinho, bool] | None:
        """Retorna (loja, idx_item, total_loja, item, iniciou_loja) ou None se acabou."""
        async with self.lock:
            # 1) Se a loja atual da aba ainda tem itens, continua nela
            if loja_preferida and self.filas.get(loja_preferida):
                idx_item, item = self.filas[loja_preferida].popleft()
                self.em_andamento[loja_preferida] += 1
                return loja_preferida, idx_item, self.totais_loja[loja_preferida], item, False

            # 2) Prioriza pegar uma loja que ainda não foi iniciada por outra aba
            while self.lojas_sem_dono:
                nova_loja = self.lojas_sem_dono.popleft()
                if self.filas[nova_loja]:
                    idx_item, item = self.filas[nova_loja].popleft()
                    self.em_andamento[nova_loja] += 1
                    return nova_loja, idx_item, self.totais_loja[nova_loja], item, True

            # 3) Todas as lojas já têm dono: ajuda na loja com mais itens restantes
            candidatas = [l for l in self.ordem_lojas if self.filas[l]]
            if not candidatas:
                return None
            loja_ajuda = max(candidatas, key=lambda l: len(self.filas[l]))
            idx_item, item = self.filas[loja_ajuda].popleft()
            self.em_andamento[loja_ajuda] += 1
            return loja_ajuda, idx_item, self.totais_loja[loja_ajuda], item, False

    async def finalizar_item(self, loja: str, campo: str) -> dict[str, int] | None:
        """Atualiza contadores e retorna o resumo se esta loja terminou por completo."""
        async with self.lock:
            self.resumos_loja[loja][campo] += 1
            self.em_andamento[loja] = max(0, self.em_andamento[loja] - 1)
            if not self.filas[loja] and self.em_andamento[loja] == 0 and loja not in self.resumo_impresso:
                self.resumo_impresso.add(loja)
                return dict(self.resumos_loja[loja])
            return None


async def _worker_aba(
    worker_id: int,
    page: Page,
    agendador: _AgendadorLojas,
    ctrl: _ControleConcorrencia,
    ja_adicionados: set[tuple[str, str, str, str]],
    totais: dict[str, int],
    modo_simulacao: bool,
) -> None:
    tag = f"[Aba {worker_id}] " if ctrl.qtd_abas > 1 else ""
    loja_atual: str | None = None

    while not ctrl.abort_event.is_set():
        proximo = await agendador.obter_proximo_item(loja_atual)
        if proximo is None:
            break

        loja, idx_item, total_loja, item, iniciou_loja = proximo
        if iniciou_loja:
            print(f"\n{tag}=== LOJA: {loja} ({total_loja} carta(s)) ===")
        elif loja_atual != loja:
            print(f"\n{tag}>>> Colaborando na loja '{loja}' (itens restantes)")
        loja_atual = loja

        async with ctrl.lock_csv:
            ja_esta_no_log = item.chave in ja_adicionados

        if ja_esta_no_log:
            print(
                f"{tag}  [{idx_item}/{total_loja}] PULAR (já ADICIONADO no log): "
                f"{item.nome} #{item.numero} ({item.variante})"
            )
            async with ctrl.lock_csv:
                totais["pulados_log"] += 1
            resumo_fim = await agendador.finalizar_item(loja, "pulados_log")
            if resumo_fim:
                _imprimir_resumo_loja(loja, resumo_fim)
            continue

        print(
            f"{tag}  [{idx_item}/{total_loja}] {item.nome} #{item.numero} "
            f"({item.variante}, {item.estado_esperado}, R$ {item.preco_esperado})..."
        )

        ok_nav = await _navegar_carta_com_protecao(page, item, ctrl, tag)
        if not ok_nav:
            motivo = "Pulado manualmente durante verificação humana"
            print(f"{tag}     -> PENDENTE_REVISAO: {motivo}")
            async with ctrl.lock_csv:
                if not modo_simulacao:
                    registrar_log(ARQUIVO_LOG, item, "PENDENTE_REVISAO", motivo)
                totais["pendentes"] += 1
            resumo_fim = await agendador.finalizar_item(loja, "pendentes")
            if resumo_fim:
                _imprimir_resumo_loja(loja, resumo_fim)
            continue

        busca = await _aplicar_filtros_e_localizar_oferta(page, item)
        campo_resumo = "pendentes"
        if not busca.get("encontrado"):
            qtd_loja = busca.get("qtdAnunciosLoja", 0)
            motivo = (
                f"Anúncio da loja '{loja}' indisponível na variante/idioma/conservação "
                f"exigidos ({qtd_loja} anúncio(s) incompatível(is) da loja)"
            )
            print(f"{tag}     -> PENDENTE_REVISAO: {motivo}")
            async with ctrl.lock_csv:
                if not modo_simulacao:
                    registrar_log(ARQUIVO_LOG, item, "PENDENTE_REVISAO", motivo)
                totais["pendentes"] += 1
        else:
            oferta = busca["oferta"]
            if modo_simulacao:
                print(
                    f"{tag}     -> [SIMULAÇÃO] Adicionaria id={oferta['id']} "
                    f"(Loja: {loja}, Estado: {oferta['estadoStr']}, "
                    f"Variante: {item.variante})"
                )
                async with ctrl.lock_csv:
                    totais["simulados"] += 1
                campo_resumo = "simulados"
            else:
                # Serializa apenas o clique AJAX no carrinho para evitar race condition na sessão PHP
                async with ctrl.lock_ajax_carrinho:
                    sucesso, msg = await _clicar_adicionar_ao_carrinho(page, int(oferta["id"]))
                if sucesso:
                    print(
                        f"{tag}     -> ADICIONADO! (id={oferta['id']}, Estado: {oferta['estadoStr']})"
                    )
                    async with ctrl.lock_csv:
                        registrar_log(ARQUIVO_LOG, item, "ADICIONADO", msg)
                        ja_adicionados.add(item.chave)
                        totais["adicionados"] += 1
                    campo_resumo = "adicionados"
                else:
                    print(f"{tag}     -> PENDENTE_REVISAO: {msg}")
                    async with ctrl.lock_csv:
                        registrar_log(ARQUIVO_LOG, item, "PENDENTE_REVISAO", msg)
                        totais["pendentes"] += 1

        resumo_fim = await agendador.finalizar_item(loja, campo_resumo)
        if resumo_fim:
            _imprimir_resumo_loja(loja, resumo_fim)

        await asyncio.sleep(random.uniform(DELAY_MIN_SEG, DELAY_MAX_SEG))


def _imprimir_resumo_loja(loja: str, resumo_loja: dict[str, int]) -> None:
    print(
        f"\nResumo '{loja}': "
        f"Adicionados={resumo_loja['adicionados']} | "
        f"Simulados={resumo_loja['simulados']} | "
        f"Já no log={resumo_loja['pulados_log']} | "
        f"Pendentes={resumo_loja['pendentes']}"
    )


async def _executar_assincrono(
    por_loja: dict[str, list[ItemCarrinho]],
    ja_adicionados: set[tuple[str, str, str, str]],
    modo_simulacao: bool,
    qtd_abas: int,
) -> None:
    totais = {"adicionados": 0, "pulados_log": 0, "pendentes": 0, "simulados": 0}
    agendador = _AgendadorLojas(por_loja)
    ctrl = _ControleConcorrencia(qtd_abas)

    async with async_playwright() as p:
        print(f"Conectando ao Chrome via CDP em {CDP_ENDPOINT}...")
        browser = await p.chromium.connect_over_cdp(CDP_ENDPOINT)
        if not browser.contexts:
            raise RuntimeError("Nenhum contexto encontrado no Chrome conectado.")
        context = browser.contexts[0]

        abas = await _obter_abas_dedicadas_liga(context, qtd_abas)
        try:
            workers = [
                _worker_aba(
                    idx + 1,
                    page,
                    agendador,
                    ctrl,
                    ja_adicionados,
                    totais,
                    modo_simulacao,
                )
                for idx, (page, _criada) in enumerate(abas)
            ]
            await asyncio.gather(*workers)

            print("\n" + "#" * 78)
            print("RESUMO GERAL DA MONTAGEM DE CARRINHOS")
            print(
                f"Adicionados={totais['adicionados']} | "
                f"Simulados={totais['simulados']} | "
                f"Já no log={totais['pulados_log']} | "
                f"Pendentes={totais['pendentes']}"
            )
            if not modo_simulacao:
                print(f"Log salvo em: {ARQUIVO_LOG.resolve()}")
            print(f"Revise seus carrinhos e fretes em: {URL_CARRINHO_LIGA}")
            print("#" * 78)
        except UserAbortException as exc:
            print(f"\n{exc}")
            print(f"Progresso preservado em: {ARQUIVO_LOG.resolve()}")
        finally:
            for page, criada in abas:
                if criada:
                    try:
                        await page.close()
                    except Exception:
                        pass


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Monta automaticamente os carrinhos na LigaPokémon a partir do CSV otimizado."
    )
    parser.add_argument(
        "--arquivo",
        type=str,
        default=None,
        help="Caminho do CSV do carrinho (padrão: ./melhor_carrinho_detalhado.csv).",
    )
    parser.add_argument(
        "--loja",
        type=str,
        default=LOJA_FILTRO,
        help="Processar apenas uma loja específica (nome exato).",
    )
    parser.add_argument(
        "--edicao",
        type=str,
        default=EDICAO_FILTRO,
        help="Processar apenas cartas de uma edição específica (ex.: DRI ou 'Destined Rivals').",
    )
    parser.add_argument(
        "--cenario",
        type=int,
        default=None,
        help="Seleciona o cenário de quantidade máxima de lojas (ex.: 3 para usar carrinho_cenario_3_lojas.csv).",
    )
    parser.add_argument(
        "--best",
        action="store_true",
        help="Processa o carrinho inteiro (todas as cartas e todas as lojas, ignorando --loja e --edicao).",
    )
    parser.add_argument(
        "--abas",
        type=int,
        default=ABAS_PADRAO,
        help=f"Quantidade de abas paralelas da LigaPokémon (padrão: {ABAS_PADRAO}).",
    )
    parser.add_argument(
        "--executar",
        action="store_true",
        help="Desativa MODO_SIMULACAO e clica de fato em Comprar na LigaPokémon.",
    )
    args = parser.parse_args()

    qtd_abas = max(1, int(args.abas))
    modo_simulacao = MODO_SIMULACAO and (not args.executar)
    csv_path = _resolver_arquivo_carrinho(args.arquivo, args.cenario)
    loja_filtro = None if args.best else args.loja
    edicao_filtro = None if args.best else args.edicao
    por_loja = carregar_itens_por_loja(csv_path, loja_filtro, edicao_filtro, args.cenario)

    if not por_loja:
        print(f"Nenhum item encontrado em '{csv_path}' para o filtro informado.")
        return

    ja_adicionados = carregar_ja_adicionados(ARQUIVO_LOG)
    print(f"Arquivo de entrada: {csv_path}")
    print(
        f"Modo atual: {'SIMULAÇÃO (nenhum clique real em Comprar)' if modo_simulacao else 'EXECUÇÃO REAL (adicionando aos carrinhos)'}"
    )
    print(
        f"Lojas a processar: {len(por_loja)} | Abas paralelas: {qtd_abas} | "
        f"Itens já no log como ADICIONADO: {len(ja_adicionados)}"
    )

    asyncio.run(_executar_assincrono(por_loja, ja_adicionados, modo_simulacao, qtd_abas))


if __name__ == "__main__":
    main()
