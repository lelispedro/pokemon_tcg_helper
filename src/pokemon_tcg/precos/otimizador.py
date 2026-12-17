#!/usr/bin/env python3
"""Otimizador offline de compras multi-edição para cartas de Pokémon TCG.

Consolida arquivos CSV (top 20 ofertas por carta da LigaPokémon/MYP Cards) de
múltiplas coleções e resolve, via Programação Linear Inteira (MILP) com
fallback heurístico offline, a combinação de lojas que maximiza a cobertura de
cartas únicas usando o menor número de lojas (e, em caso de empate, o menor
subtotal das cartas).
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import shutil
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

from pokemon_tcg.config import (
    COMPRAS_DIR,
    EDICOES_DIR,
    VALUATION_ANALYTICS_DIR,
    get_env_bool,
    get_env_float,
    get_env_int,
)
from pokemon_tcg.precos.ranking_edicoes import (
    RankingEdicao,
    calcular_ranking_edicoes,
    exportar_ranking_edicoes,
    extrair_set_code,
)

# ==============================================================================
# CONFIGURAÇÕES DO USUÁRIO — AJUSTE ESTES PARÂMETROS CONFORME SUA NECESSIDADE
# ==============================================================================

# Pasta onde ficam os CSVs separados por edição (ex.: data/edicoes/liga_*.csv).
PASTA_ENTRADA_CSVS = EDICOES_DIR
PADRAO_CSVS_RAIZ = "liga_*.csv"

# Pasta onde os relatórios consolidados serão salvos.
PASTA_SAIDA = COMPRAS_DIR

# Teto máximo de preço (em BRL) por carta para entrar na otimização (ex.: 20.0, ou None para sem teto).
# Também pode ser sobrescrito via CLI com `--teto 20.0` ou `--teto none` ou via .env.
PRECO_MAX_CARTA: float | None = get_env_float("PRECO_MAX_CARTA", 20.0)

# Limite máximo de lojas para gerar o relatório detalhado ("melhor_carrinho_detalhado.csv").
MAX_LOJAS = get_env_int("MAX_LOJAS", 4)

# Cenários de quantidade máxima de lojas comparados em "resumo_cenarios_lojas.csv".
CENARIOS_LOJAS = (1, 2, 3, 4, 5)

# Quantidade de lojas exibidas no ranking isolado ("ranking_lojas_cobertura.csv").
TOP_LOJAS_RANKING = get_env_int("TOP_LOJAS_RANKING", 15)

# Orçamento alvo total (em BRL) exclusivo para soma das cartas (sem frete).
BUDGET_TARGET: float | None = get_env_float("BUDGET_TARGET", None)

# Edições prioritárias separadas por vírgula (ex.: "SCR,JTG") e modo estrito.
_RAW_PRIORITY_SETS = os.environ.get("PRIORITY_SETS", "").strip()
PRIORITY_SETS: tuple[str, ...] = tuple(
    item.strip() for item in _RAW_PRIORITY_SETS.split(",") if item.strip()
)
STRICT_SETS: bool = get_env_bool("STRICT_SETS", False)

# ==============================================================================

IDIOMAS_ACEITOS = {"portugues", "português", "pt", "pt-br"}
ESTADOS_ACEITOS = {"nm", "sp"}

ALIASES_COLUNAS = {
    "edicao": {"edicao", "edição", "set", "colecao", "coleção"},
    "numero": {"numero", "número", "numero_carta", "num"},
    "nome": {"nome", "nome_carta", "carta"},
    "variante": {"variante", "variante_necessaria", "versao", "versão"},
    "preco_usd": {
        "preco_usd",
        "preco_usd_pkmn_gg",
        "preço usd (pkmn.gg)",
        "preco usd (pkmn.gg)",
        "preco usd",
        "usd",
    },
    "rank": {"rank", "rank_oferta", "posicao", "posição"},
    "loja": {"loja", "nome da loja", "nome_loja", "vendedor"},
    "preco_brl": {"preco_brl", "preço brl", "preco brl", "preco", "preço", "valor"},
    "idioma": {"idioma", "lang", "lingua", "língua"},
    "estado": {"estado", "conservacao", "conservação", "qualidade", "condicao", "condição"},
    "url": {
        "url",
        "url_liga",
        "url da carta na ligapokemon",
        "url da carta na ligapokémon",
        "link",
        "link direto da ligapokemon",
        "link_ligapokemon",
    },
}


@dataclass(frozen=True)
class CartaId:
    """Identificador único de uma carta faltante em uma edição e variante."""

    edicao: str
    numero: str
    variante: str


@dataclass
class Oferta:
    """Oferta válida de uma loja para uma carta específica."""

    carta: CartaId
    nome: str
    preco_usd: float | None
    rank: int | None
    loja: str
    preco_brl: float
    idioma: str
    estado: str
    url: str


@dataclass
class ResultadoOtimizacao:
    """Resultado de um cenário de otimização até `max_lojas`."""

    max_lojas: int
    lojas_selecionadas: list[str]
    atribuicoes: dict[CartaId, Oferta]
    metodo: str

    @property
    def qtd_lojas(self) -> int:
        return len(self.lojas_selecionadas)

    @property
    def qtd_cartas(self) -> int:
        return len(self.atribuicoes)

    @property
    def custo_cartas(self) -> float:
        return sum(o.preco_brl for o in self.atribuicoes.values())


@dataclass(frozen=True)
class OptimizationConfig:
    """Configuração modular do otimizador de compras."""

    pasta_entrada: Path = PASTA_ENTRADA_CSVS
    padrao_raiz: str = PADRAO_CSVS_RAIZ
    pasta_saida: Path = PASTA_SAIDA
    max_card_price: float | None = PRECO_MAX_CARTA
    budget_target: float | None = BUDGET_TARGET
    priority_sets: tuple[str, ...] = PRIORITY_SETS
    strict_sets: bool = STRICT_SETS
    use_ranking_edicoes: bool = False
    max_lojas: int = MAX_LOJAS
    cenarios_lojas: tuple[int, ...] = CENARIOS_LOJAS
    top_lojas_ranking: int = TOP_LOJAS_RANKING
    analytics_dir: Path = VALUATION_ANALYTICS_DIR


def _normalizar_chave_coluna(nome: str) -> str:
    return re.sub(r"\s+", " ", nome.strip().lower())


def _mapear_colunas(fieldnames: Sequence[str] | None) -> dict[str, str]:
    """Mapeia nomes canônicos internos para os cabeçalhos reais do CSV."""
    if not fieldnames:
        return {}
    mapa: dict[str, str] = {}
    normalizados = {_normalizar_chave_coluna(col): col for col in fieldnames}
    for canonico, aliases in ALIASES_COLUNAS.items():
        for alias in aliases:
            if alias in normalizados:
                mapa[canonico] = normalizados[alias]
                break
    return mapa


def _parse_preco(valor: str | None) -> float | None:
    """Converte strings de preço BRL/USD (ex.: 'R$ 1.234,56', '0.81') em float."""
    if not valor:
        return None
    limpo = re.sub(r"[^\d,.\-]", "", valor.strip())
    if not limpo:
        return None
    if "," in limpo and "." in limpo:
        # Formato PT-BR com milhar e vírgula decimal: 1.234,56
        if limpo.rfind(",") > limpo.rfind("."):
            limpo = limpo.replace(".", "").replace(",", ".")
        else:
            limpo = limpo.replace(",", "")
    elif "," in limpo:
        limpo = limpo.replace(",", ".")
    try:
        num = float(limpo)
        return num if num > 0 else None
    except ValueError:
        return None


def _parse_int(valor: str | None) -> int | None:
    if not valor:
        return None
    digitos = re.sub(r"[^\d]", "", valor.strip())
    return int(digitos) if digitos else None


def _detectar_delimitador(amostra: str) -> str:
    return ";" if amostra.count(";") > amostra.count(",") else ","


def _listar_arquivos_entrada(
    pasta_edicoes: Path,
    padrao_raiz: str,
    pasta_raiz: Path,
) -> list[Path]:
    """Descobre todos os CSVs de entrada sem incluir os arquivos de saída gerados."""
    saidas_reservadas = {
        "consolidado_todas_edicoes.csv",
        "cartas_sem_estoque.csv",
        "cartas_acima_teto.csv",
        "resumo_cenarios_lojas.csv",
        "melhor_carrinho_detalhado.csv",
        "ranking_lojas_cobertura.csv",
        "ranking_edicoes.csv",
    }
    encontrados: dict[Path, Path] = {}

    if pasta_edicoes.is_dir():
        for arquivo in sorted(pasta_edicoes.glob("*.csv")):
            if arquivo.name not in saidas_reservadas:
                encontrados[arquivo.resolve()] = arquivo

    for arquivo in sorted(pasta_raiz.glob(padrao_raiz)):
        if arquivo.is_file() and arquivo.name not in saidas_reservadas:
            encontrados[arquivo.resolve()] = arquivo

    return list(encontrados.values())


def _imprimir_barra_progresso(
    atual: int,
    total: int,
    descricao: str,
    inicio: float | None = None,
    largura: int = 24,
) -> None:
    """Exibe barra de progresso no terminal sem dependências externas."""
    total_seguro = max(total, 1)
    atual_clamp = min(max(atual, 0), total_seguro)
    fracao = atual_clamp / total_seguro
    preenchido = int(largura * fracao)
    barra = "█" * preenchido + "░" * (largura - preenchido)
    pct = int(fracao * 100)
    tempo_txt = f" [{time.perf_counter() - inicio:.1f}s]" if inicio is not None else ""
    prefixo = f"[{barra}] {pct:3d}% ({atual_clamp}/{total_seguro}){tempo_txt} "

    cols = shutil.get_terminal_size((120, 24)).columns
    largura_linha = max(cols - 1, 60)
    espaco_desc = max(largura_linha - len(prefixo), 10)
    desc_ajustada = descricao[:espaco_desc]
    linha = (prefixo + desc_ajustada).ljust(largura_linha)

    sys.stdout.write("\r" + linha)
    if atual_clamp >= total_seguro:
        sys.stdout.write("\n")
    sys.stdout.flush()


def carregar_e_consolidar(
    arquivos: Iterable[Path],
) -> tuple[dict[CartaId, list[Oferta]], dict[CartaId, dict[str, str]]]:
    """Lê todos os CSVs, deduplica por loja e separa cartas sem estoque válido.

    Retorna:
        ofertas_por_carta: mapa CartaId -> lista de Oferta (única por loja, menor preço)
        metadados_cartas: mapa CartaId -> metadados básicos (nome, preco_usd, url)
    """
    lista_arquivos = list(arquivos)
    total_arquivos = len(lista_arquivos)
    inicio = time.perf_counter()
    melhor_por_loja: dict[tuple[CartaId, str], Oferta] = {}
    metadados_cartas: dict[CartaId, dict[str, str]] = {}

    for idx, caminho in enumerate(lista_arquivos, start=1):
        _imprimir_barra_progresso(idx - 1, total_arquivos, f"Lendo {caminho.name}...", inicio)
        with caminho.open("r", encoding="utf-8-sig", newline="") as f:
            amostra = f.read(4096)
            f.seek(0)
            if not amostra.strip():
                continue
            delim = _detectar_delimitador(amostra)
            leitor = csv.DictReader(f, delimiter=delim)
            col = _mapear_colunas(leitor.fieldnames)

            for row in leitor:
                edicao = (row.get(col.get("edicao", ""), "") or "").strip()
                numero = (row.get(col.get("numero", ""), "") or "").strip()
                variante = (row.get(col.get("variante", ""), "") or "").strip() or "Normal"
                if not edicao and not numero:
                    continue

                carta = CartaId(edicao=edicao, numero=numero, variante=variante)
                nome = (row.get(col.get("nome", ""), "") or "").strip()
                url = (row.get(col.get("url", ""), "") or "").strip()
                preco_usd_raw = (row.get(col.get("preco_usd", ""), "") or "").strip()

                meta = metadados_cartas.setdefault(
                    carta,
                    {"nome": nome, "preco_usd": preco_usd_raw, "url": url},
                )
                if nome and not meta["nome"]:
                    meta["nome"] = nome
                if url and not meta["url"]:
                    meta["url"] = url
                if preco_usd_raw and not meta["preco_usd"]:
                    meta["preco_usd"] = preco_usd_raw

                loja = (row.get(col.get("loja", ""), "") or "").strip()
                preco_brl = _parse_preco(row.get(col.get("preco_brl", "")))
                idioma = (row.get(col.get("idioma", ""), "") or "").strip()
                estado = (row.get(col.get("estado", ""), "") or "").strip().upper()

                # Descarta linhas de placeholder sem loja/preço ou fora do filtro PT-BR NM/SP
                if (
                    not loja
                    or loja.upper() in {"SEM_ESTOQUE", "APENAS_SPRITE_SEM_PRECO_TEXTO"}
                    or preco_brl is None
                ):
                    continue
                if idioma and idioma.lower() not in IDIOMAS_ACEITOS:
                    continue
                if estado and estado.lower() not in ESTADOS_ACEITOS:
                    continue

                oferta = Oferta(
                    carta=carta,
                    nome=nome or meta["nome"],
                    preco_usd=_parse_preco(preco_usd_raw),
                    rank=_parse_int(row.get(col.get("rank", ""))),
                    loja=loja,
                    preco_brl=preco_brl,
                    idioma=idioma or "Português",
                    estado=estado or "NM",
                    url=url or meta["url"],
                )

                chave = (carta, loja)
                anterior = melhor_por_loja.get(chave)
                if anterior is None or oferta.preco_brl < anterior.preco_brl:
                    melhor_por_loja[chave] = oferta
        _imprimir_barra_progresso(idx, total_arquivos, f"Lido {caminho.name}", inicio)

    ofertas_por_carta: dict[CartaId, list[Oferta]] = defaultdict(list)
    for (carta, _loja), oferta in melhor_por_loja.items():
        ofertas_por_carta[carta].append(oferta)

    for carta in ofertas_por_carta:
        ofertas_por_carta[carta].sort(key=lambda o: (o.preco_brl, o.loja))

    return dict(ofertas_por_carta), metadados_cartas


def _normalizar_token_edicao(texto: str) -> str:
    return re.sub(r"\s+", " ", texto.strip().lower())


def resolver_edicoes_prioritarias(
    edicoes_disponiveis: Iterable[str],
    priority_sets: Sequence[str],
) -> list[str]:
    """Resolve tokens (sigla ou nome) para os nomes exatos de edição disponíveis."""
    if not priority_sets:
        return []

    disponiveis = sorted(set(edicoes_disponiveis))
    resolvidas: list[str] = []
    vistas: set[str] = set()

    for token_raw in priority_sets:
        token = _normalizar_token_edicao(token_raw)
        if not token:
            continue
        for edicao in disponiveis:
            if edicao in vistas:
                continue
            ed_norm = _normalizar_token_edicao(edicao)
            sigla_norm = extrair_set_code(edicao).lower()
            nome_sem_sigla = _normalizar_token_edicao(re.sub(r"\s*\([^)]+\)\s*$", "", edicao))
            if token in {ed_norm, sigla_norm, nome_sem_sigla}:
                resolvidas.append(edicao)
                vistas.add(edicao)
    return resolvidas


def filtrar_por_edicoes(
    ofertas_por_carta: dict[CartaId, list[Oferta]],
    edicoes_permitidas: Sequence[str],
) -> dict[CartaId, list[Oferta]]:
    """Mantém apenas cartas pertencentes às edições permitidas (modo estrito)."""
    conjunto = set(edicoes_permitidas)
    return {
        carta: ofertas
        for carta, ofertas in ofertas_por_carta.items()
        if carta.edicao in conjunto
    }


def _calcular_pesos_objetivo(
    cartas: Sequence[CartaId],
    ofertas_por_carta: dict[CartaId, list[Oferta]],
    max_lojas: int,
    priority_rank_por_edicao: dict[str, int] | None = None,
) -> tuple[dict[CartaId, float], float]:
    """Calcula pesos por carta e penalidade por loja para manter hierarquia lexicográfica."""
    if not cartas:
        return {}, 10.0

    max_soma_precos = sum(max(o.preco_brl for o in ofertas_por_carta[c]) for c in cartas)
    max_preco_unit = max(o.preco_brl for c in cartas for o in ofertas_por_carta[c])

    if not priority_rank_por_edicao:
        peso_loja = max_soma_precos + 10.0
        big_m_carta = max_lojas * peso_loja + max_soma_precos + 10.0
        return {c: big_m_carta for c in cartas}, peso_loja

    # Com prioridade de edições:
    # 1) Maximiza cartas das edições prioritárias (com desempate pela ordem de ranking)
    # 2) Minimiza quantidade de lojas
    # 3) Aproveita orçamento restante com outras edições nas lojas já selecionadas
    # 4) Minimiza subtotal das cartas
    n_cartas = len(cartas)
    peso_carta_extra = max_preco_unit + 10.0
    peso_loja = n_cartas * peso_carta_extra + max_soma_precos + 10.0
    max_rank = max(priority_rank_por_edicao.values())
    delta_rank = max_preco_unit + 10.0
    base_prio = max_lojas * peso_loja + n_cartas * (peso_carta_extra + delta_rank) + max_soma_precos + 10.0

    pesos: dict[CartaId, float] = {}
    for c in cartas:
        rank = priority_rank_por_edicao.get(c.edicao)
        if rank is None:
            pesos[c] = peso_carta_extra
        else:
            pesos[c] = base_prio + (max_rank - rank) * delta_rank
    return pesos, peso_loja


def _extrair_atribuicoes(
    ofertas_por_carta: dict[CartaId, list[Oferta]],
    lojas_escolhidas: set[str],
    budget_target: float | None = None,
    pesos_carta: dict[CartaId, float] | None = None,
) -> dict[CartaId, Oferta]:
    """Para um conjunto de lojas escolhidas, atribui cada carta à oferta mais barata dentro do orçamento."""
    candidatas: list[tuple[CartaId, Oferta]] = []
    for carta, ofertas in ofertas_por_carta.items():
        validas = [o for o in ofertas if o.loja in lojas_escolhidas]
        if validas:
            candidatas.append((carta, min(validas, key=lambda o: o.preco_brl)))

    if budget_target is None:
        return dict(candidatas)

    pesos = pesos_carta or {}
    candidatas.sort(
        key=lambda item: (
            -pesos.get(item[0], 1.0),
            item[1].preco_brl,
            item[0].edicao,
            item[0].numero,
            item[0].variante,
        )
    )
    atribuicoes: dict[CartaId, Oferta] = {}
    acumulado = 0.0
    for carta, oferta in candidatas:
        if acumulado + oferta.preco_brl <= budget_target + 1e-9:
            atribuicoes[carta] = oferta
            acumulado += oferta.preco_brl
    return atribuicoes


def _otimizar_com_scipy(
    cartas: list[CartaId],
    lojas: list[str],
    ofertas_por_carta: dict[CartaId, list[Oferta]],
    max_lojas: int,
    budget_target: float | None = None,
    priority_rank_por_edicao: dict[str, int] | None = None,
) -> ResultadoOtimizacao | None:
    """Resolve exatamente via scipy.optimize.milp (HiGHS) usando matriz esparsa."""
    try:
        import numpy as np
        from scipy import sparse
        from scipy.optimize import Bounds, LinearConstraint, milp
    except ImportError:
        return None

    loja_idx = {loja: idx for idx, loja in enumerate(lojas)}
    n_lojas = len(lojas)

    # Pares (carta_idx, loja_idx, preco)
    pares: list[tuple[int, int, float]] = []
    for c_idx, carta in enumerate(cartas):
        for oferta in ofertas_por_carta[carta]:
            pares.append((c_idx, loja_idx[oferta.loja], oferta.preco_brl))

    n_pares = len(pares)
    n_vars = n_lojas + n_pares
    if n_vars == 0:
        return ResultadoOtimizacao(max_lojas, [], {}, "scipy.optimize.milp")

    pesos_carta, peso_loja = _calcular_pesos_objetivo(
        cartas,
        ofertas_por_carta,
        max_lojas,
        priority_rank_por_edicao,
    )

    c_obj = np.zeros(n_vars, dtype=float)
    c_obj[:n_lojas] = peso_loja
    for p_idx, (c_idx, _s_idx, preco) in enumerate(pares):
        c_obj[n_lojas + p_idx] = preco - pesos_carta[cartas[c_idx]]

    # Restrições:
    # 1) sum(y_s) <= max_lojas
    # 2) para cada carta c: sum_{s in S(c)} x_{c,s} <= 1
    # 3) para cada par (c, s): x_{c,s} - y_s <= 0
    # 4) (opcional) sum(preco * x_{c,s}) <= budget_target
    rows: list[int] = []
    cols: list[int] = []
    vals: list[float] = []
    ub: list[float] = []
    lb: list[float] = []

    # (1) Limite de lojas
    for s_idx in range(n_lojas):
        rows.append(0)
        cols.append(s_idx)
        vals.append(1.0)
    lb.append(-np.inf)
    ub.append(float(max_lojas))

    # (2) No máximo 1 oferta por carta
    pares_por_carta: dict[int, list[int]] = defaultdict(list)
    for p_idx, (c_idx, _s_idx, _preco) in enumerate(pares):
        pares_por_carta[c_idx].append(p_idx)

    row_cursor = 1
    for c_idx in range(len(cartas)):
        for p_idx in pares_por_carta[c_idx]:
            rows.append(row_cursor)
            cols.append(n_lojas + p_idx)
            vals.append(1.0)
        lb.append(-np.inf)
        ub.append(1.0)
        row_cursor += 1

    # (3) Ativação da loja: x_{c,s} - y_s <= 0
    for p_idx, (_c_idx, s_idx, _preco) in enumerate(pares):
        rows.extend([row_cursor, row_cursor])
        cols.extend([n_lojas + p_idx, s_idx])
        vals.extend([1.0, -1.0])
        lb.append(-np.inf)
        ub.append(0.0)
        row_cursor += 1

    # (4) Orçamento alvo (exclusivo para preço das cartas, sem frete)
    if budget_target is not None:
        for p_idx, (_c_idx, _s_idx, preco) in enumerate(pares):
            rows.append(row_cursor)
            cols.append(n_lojas + p_idx)
            vals.append(preco)
        lb.append(-np.inf)
        ub.append(float(budget_target))
        row_cursor += 1

    matriz = sparse.csc_matrix((vals, (rows, cols)), shape=(row_cursor, n_vars))
    integrality = np.ones(n_vars, dtype=int)
    bounds = Bounds(lb=0.0, ub=1.0)
    constraints = LinearConstraint(matriz, lb=lb, ub=ub)

    res = milp(c=c_obj, integrality=integrality, bounds=bounds, constraints=constraints)
    if not res.success or res.x is None:
        return None

    atribuicoes: dict[CartaId, Oferta] = {}
    for p_idx, (c_idx, s_idx, _preco) in enumerate(pares):
        if res.x[n_lojas + p_idx] > 0.5:
            carta = cartas[c_idx]
            loja = lojas[s_idx]
            for oferta in ofertas_por_carta[carta]:
                if oferta.loja == loja:
                    atribuicoes[carta] = oferta
                    break

    lojas_efetivas = sorted({o.loja for o in atribuicoes.values()})
    return ResultadoOtimizacao(max_lojas, lojas_efetivas, atribuicoes, "scipy.optimize.milp")


def _otimizar_com_pulp(
    cartas: list[CartaId],
    lojas: list[str],
    ofertas_por_carta: dict[CartaId, list[Oferta]],
    max_lojas: int,
    budget_target: float | None = None,
    priority_rank_por_edicao: dict[str, int] | None = None,
) -> ResultadoOtimizacao | None:
    """Resolve exatamente via PuLP (CBC) quando disponível."""
    try:
        import pulp
    except ImportError:
        return None

    prob = pulp.LpProblem(f"OtimizarCompras_{max_lojas}", pulp.LpMinimize)
    y = {s: pulp.LpVariable(f"y_{i}", cat="Binary") for i, s in enumerate(lojas)}

    x: dict[tuple[int, str], object] = {}
    pares_info: list[tuple[int, str, float]] = []
    for c_idx, carta in enumerate(cartas):
        for oferta in ofertas_por_carta[carta]:
            var = pulp.LpVariable(f"x_{c_idx}_{len(pares_info)}", cat="Binary")
            x[(c_idx, oferta.loja)] = var
            pares_info.append((c_idx, oferta.loja, oferta.preco_brl))

    pesos_carta, peso_loja = _calcular_pesos_objetivo(
        cartas,
        ofertas_por_carta,
        max_lojas,
        priority_rank_por_edicao,
    )

    prob += (
        pulp.lpSum(peso_loja * y[s] for s in lojas)
        + pulp.lpSum(
            (preco - pesos_carta[cartas[c_idx]]) * x[(c_idx, s)]
            for c_idx, s, preco in pares_info
        )
    )
    prob += pulp.lpSum(y[s] for s in lojas) <= max_lojas

    for c_idx, carta in enumerate(cartas):
        prob += pulp.lpSum(x[(c_idx, o.loja)] for o in ofertas_por_carta[carta]) <= 1

    for c_idx, s, _preco in pares_info:
        prob += x[(c_idx, s)] <= y[s]

    if budget_target is not None:
        prob += pulp.lpSum(preco * x[(c_idx, s)] for c_idx, s, preco in pares_info) <= budget_target

    status = prob.solve(pulp.PULP_CBC_CMD(msg=False))
    if pulp.LpStatus.get(status) != "Optimal":
        return None

    atribuicoes: dict[CartaId, Oferta] = {}
    for c_idx, s, _preco in pares_info:
        if (pulp.value(x[(c_idx, s)]) or 0.0) > 0.5:
            carta = cartas[c_idx]
            for oferta in ofertas_por_carta[carta]:
                if oferta.loja == s:
                    atribuicoes[carta] = oferta
                    break

    lojas_efetivas = sorted({o.loja for o in atribuicoes.values()})
    return ResultadoOtimizacao(max_lojas, lojas_efetivas, atribuicoes, "pulp")


def _avaliar_subconjunto(
    ofertas_por_carta: dict[CartaId, list[Oferta]],
    lojas_escolhidas: set[str],
    budget_target: float | None = None,
    pesos_carta: dict[CartaId, float] | None = None,
    peso_loja: float = 0.0,
) -> float:
    """Avalia o subconjunto usando o mesmo critério objetivo dos solvers MILP (menor é melhor)."""
    atrib = _extrair_atribuicoes(ofertas_por_carta, lojas_escolhidas, budget_target, pesos_carta)
    if not atrib:
        return 0.0
    lojas_usadas = {o.loja for o in atrib.values()}
    pesos = pesos_carta or {}
    return peso_loja * len(lojas_usadas) + sum(
        o.preco_brl - pesos.get(c, 1.0) for c, o in atrib.items()
    )


def _otimizar_heuristica(
    cartas: list[CartaId],
    lojas: list[str],
    ofertas_por_carta: dict[CartaId, list[Oferta]],
    max_lojas: int,
    budget_target: float | None = None,
    priority_rank_por_edicao: dict[str, int] | None = None,
) -> ResultadoOtimizacao:
    """Fallback 100% stdlib: seleção gulosa por cobertura/custo + busca local 1-swap."""
    pesos_carta, peso_loja = _calcular_pesos_objetivo(
        cartas,
        ofertas_por_carta,
        max_lojas,
        priority_rank_por_edicao,
    )
    escolhidas: set[str] = set()
    melhor_score = 0.0

    # Fase 1: construção gulosa (adiciona até max_lojas enquanto melhorar o objetivo)
    for _ in range(max_lojas):
        melhor_candidata: str | None = None
        melhor_score_passo = melhor_score
        for loja in lojas:
            if loja in escolhidas:
                continue
            score = _avaliar_subconjunto(
                ofertas_por_carta,
                escolhidas | {loja},
                budget_target,
                pesos_carta,
                peso_loja,
            )
            if score < melhor_score_passo:
                melhor_score_passo = score
                melhor_candidata = loja
        if melhor_candidata is None:
            break
        escolhidas.add(melhor_candidata)
        melhor_score = melhor_score_passo

    # Fase 2: busca local 1-swap para refinar a combinação
    houve_melhora = True
    while houve_melhora and escolhidas:
        houve_melhora = False
        for loja_atual in list(escolhidas):
            base = escolhidas - {loja_atual}
            score_rem = _avaliar_subconjunto(
                ofertas_por_carta, base, budget_target, pesos_carta, peso_loja
            )
            if score_rem < melhor_score:
                escolhidas = base
                melhor_score = score_rem
                houve_melhora = True
                break
            for loja_nova in lojas:
                if loja_nova in escolhidas:
                    continue
                candidato = base | {loja_nova}
                score_troca = _avaliar_subconjunto(
                    ofertas_por_carta, candidato, budget_target, pesos_carta, peso_loja
                )
                if score_troca < melhor_score:
                    escolhidas = candidato
                    melhor_score = score_troca
                    houve_melhora = True
                    break
            if houve_melhora:
                break

    atribuicoes = _extrair_atribuicoes(
        ofertas_por_carta, escolhidas, budget_target, pesos_carta
    )
    lojas_efetivas = sorted({o.loja for o in atribuicoes.values()})
    return ResultadoOtimizacao(
        max_lojas,
        lojas_efetivas,
        atribuicoes,
        "heuristica_gulosa_busca_local",
    )


def resolver_cenario(
    ofertas_por_carta: dict[CartaId, list[Oferta]],
    max_lojas: int,
    budget_target: float | None = None,
    priority_rank_por_edicao: dict[str, int] | None = None,
) -> ResultadoOtimizacao:
    """Seleciona automaticamente MILP (SciPy/PuLP) ou fallback heurístico."""
    cartas = sorted(ofertas_por_carta.keys(), key=lambda c: (c.edicao, c.numero, c.variante))
    lojas = sorted({o.loja for ofertas in ofertas_por_carta.values() for o in ofertas})

    solvers: tuple[Callable[..., ResultadoOtimizacao | None], ...] = (
        _otimizar_com_scipy,
        _otimizar_com_pulp,
    )
    for solver in solvers:
        res = solver(
            cartas,
            lojas,
            ofertas_por_carta,
            max_lojas,
            budget_target=budget_target,
            priority_rank_por_edicao=priority_rank_por_edicao,
        )
        if res is not None:
            return res

    return _otimizar_heuristica(
        cartas,
        lojas,
        ofertas_por_carta,
        max_lojas,
        budget_target=budget_target,
        priority_rank_por_edicao=priority_rank_por_edicao,
    )


def _fmt_brl(valor: float | None) -> str:
    return f"{valor:.2f}" if valor is not None else ""


def _escrever_csv(caminho: Path, cabecalho: list[str], linhas: Iterable[Sequence[object]]) -> None:
    caminho.parent.mkdir(parents=True, exist_ok=True)
    with caminho.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(cabecalho)
        writer.writerows(linhas)


def exportar_consolidado_e_sem_estoque(
    pasta_saida: Path,
    ofertas_por_carta: dict[CartaId, list[Oferta]],
    metadados_cartas: dict[CartaId, dict[str, str]],
) -> None:
    """Exporta `consolidado_todas_edicoes.csv` e `cartas_sem_estoque.csv`."""
    linhas_consolidado: list[list[object]] = []
    for carta in sorted(ofertas_por_carta.keys(), key=lambda c: (c.edicao, c.numero, c.variante)):
        for rank_idx, o in enumerate(ofertas_por_carta[carta], start=1):
            linhas_consolidado.append([
                o.carta.edicao,
                o.carta.numero,
                o.nome,
                o.carta.variante,
                _fmt_brl(o.preco_usd),
                rank_idx,
                o.loja,
                _fmt_brl(o.preco_brl),
                o.idioma,
                o.estado,
                o.url,
            ])

    _escrever_csv(
        pasta_saida / "consolidado_todas_edicoes.csv",
        [
            "Edição",
            "Número",
            "Nome",
            "Variante",
            "Preço USD (pkmn.gg)",
            "Rank",
            "Nome da Loja",
            "Preço BRL",
            "Idioma",
            "Estado",
            "URL da carta na LigaPokémon",
        ],
        linhas_consolidado,
    )

    sem_estoque = sorted(
        set(metadados_cartas.keys()) - set(ofertas_por_carta.keys()),
        key=lambda c: (c.edicao, c.numero, c.variante),
    )
    linhas_sem_estoque = [
        [
            c.edicao,
            c.numero,
            metadados_cartas[c]["nome"],
            c.variante,
            metadados_cartas[c]["preco_usd"],
            metadados_cartas[c]["url"],
        ]
        for c in sem_estoque
    ]
    _escrever_csv(
        pasta_saida / "cartas_sem_estoque.csv",
        ["Edição", "Número", "Nome", "Variante", "Preço USD (pkmn.gg)", "URL da carta na LigaPokémon"],
        linhas_sem_estoque,
    )


def aplicar_teto_preco(
    ofertas_por_carta: dict[CartaId, list[Oferta]],
    preco_max_carta: float | None,
) -> tuple[dict[CartaId, list[Oferta]], list[tuple[CartaId, Oferta]]]:
    """Filtra ofertas <= `preco_max_carta` e separa cartas com todas as ofertas acima do teto."""
    if preco_max_carta is None:
        return dict(ofertas_por_carta), []

    elegiveis: dict[CartaId, list[Oferta]] = {}
    acima_teto: list[tuple[CartaId, Oferta]] = []

    for carta, ofertas in ofertas_por_carta.items():
        dentro = [o for o in ofertas if o.preco_brl <= preco_max_carta]
        if dentro:
            elegiveis[carta] = dentro
        elif ofertas:
            menor = min(ofertas, key=lambda o: o.preco_brl)
            acima_teto.append((carta, menor))

    acima_teto.sort(key=lambda par: (par[0].edicao, par[0].numero, par[0].variante))
    return elegiveis, acima_teto


def exportar_cartas_acima_teto(
    pasta_saida: Path,
    acima_teto: list[tuple[CartaId, Oferta]],
    preco_max_carta: float | None,
) -> None:
    """Exporta `cartas_acima_teto.csv` com cartas cujas ofertas excederam `PRECO_MAX_CARTA`."""
    teto_str = _fmt_brl(preco_max_carta) if preco_max_carta is not None else "Sem teto"
    linhas = [
        [
            carta.edicao,
            carta.numero,
            menor.nome,
            carta.variante,
            _fmt_brl(menor.preco_usd),
            _fmt_brl(menor.preco_brl),
            menor.loja,
            teto_str,
            menor.url,
        ]
        for carta, menor in acima_teto
    ]
    _escrever_csv(
        pasta_saida / "cartas_acima_teto.csv",
        [
            "Edição",
            "Número",
            "Nome",
            "Variante",
            "Preço USD (pkmn.gg)",
            "Menor_Preco_Encontrado_BRL",
            "Loja_Menor_Preco",
            "Teto_BRL",
            "URL da carta na LigaPokémon",
        ],
        linhas,
    )


def exportar_resumo_cenarios(
    pasta_saida: Path,
    resultados: list[ResultadoOtimizacao],
    total_cartas_disponiveis: int,
) -> None:
    """Exporta `resumo_cenarios_lojas.csv` comparando 1 a 5 lojas."""
    linhas = []
    for res in resultados:
        pct = (res.qtd_cartas / total_cartas_disponiveis * 100.0) if total_cartas_disponiveis else 0.0
        linhas.append([
            res.max_lojas,
            res.qtd_lojas,
            res.qtd_cartas,
            total_cartas_disponiveis,
            f"{pct:.2f}%",
            _fmt_brl(res.custo_cartas),
            " | ".join(res.lojas_selecionadas),
            res.metodo,
        ])

    _escrever_csv(
        pasta_saida / "resumo_cenarios_lojas.csv",
        [
            "Cenario_Max_Lojas",
            "Lojas_Usadas",
            "Cartas_Cobertas",
            "Total_Cartas_Disponiveis",
            "Cobertura_Pct",
            "Custo_Cartas_BRL",
            "Lojas_Selecionadas",
            "Metodo_Otimizacao",
        ],
        linhas,
    )


def exportar_carrinho_detalhado(
    pasta_saida: Path,
    resultado: ResultadoOtimizacao,
    ofertas_por_carta: dict[CartaId, list[Oferta]],
    nome_arquivo: str = "melhor_carrinho_detalhado.csv",
) -> list[list[object]]:
    """Exporta um CSV detalhado agrupado por loja e retorna as linhas geradas."""
    por_loja: dict[str, list[Oferta]] = defaultdict(list)
    for oferta in resultado.atribuicoes.values():
        por_loja[oferta.loja].append(oferta)

    medias_mercado = {
        carta: sum(o.preco_brl for o in ofertas) / len(ofertas)
        for carta, ofertas in ofertas_por_carta.items()
        if ofertas
    }

    lojas_ordenadas = sorted(
        por_loja.keys(),
        key=lambda loja: (-len(por_loja[loja]), sum(o.preco_brl for o in por_loja[loja]), loja),
    )

    linhas: list[list[object]] = []
    for loja in lojas_ordenadas:
        itens = sorted(por_loja[loja], key=lambda o: (o.carta.edicao, o.carta.numero, o.carta.variante))
        qtd = len(itens)
        subtotal = sum(o.preco_brl for o in itens)

        for o in itens:
            media_mercado = medias_mercado[o.carta]
            economia = media_mercado - o.preco_brl
            linhas.append([
                loja,
                qtd,
                _fmt_brl(subtotal),
                o.carta.edicao,
                o.carta.numero,
                o.nome,
                o.carta.variante,
                _fmt_brl(o.preco_brl),
                o.estado,
                _fmt_brl(media_mercado),
                _fmt_brl(economia),
                o.url,
            ])

    _escrever_csv(
        pasta_saida / nome_arquivo,
        [
            "Loja",
            "Qtd_Cartas_Loja",
            "Subtotal_Loja_BRL",
            "Edição",
            "Número",
            "Nome",
            "Variante",
            "Preço BRL",
            "Estado",
            "Média Mercado BRL",
            "Economia vs Média BRL",
            "Link direto da LigaPokémon",
        ],
        linhas,
    )
    return linhas


def exportar_todos_cenarios_detalhados(
    pasta_saida: Path,
    resultados: Sequence[ResultadoOtimizacao],
    ofertas_por_carta: dict[CartaId, list[Oferta]],
) -> None:
    """Exporta CSV individual por cenário (`carrinho_cenario_<k>_lojas.csv`) e consolidado."""
    linhas_consolidadas: list[list[object]] = []
    for res in resultados:
        linhas_cen = exportar_carrinho_detalhado(
            pasta_saida,
            res,
            ofertas_por_carta,
            nome_arquivo=f"carrinho_cenario_{res.max_lojas}_lojas.csv",
        )
        for linha in linhas_cen:
            linhas_consolidadas.append([res.max_lojas, *linha])

    _escrever_csv(
        pasta_saida / "todos_cenarios_detalhado.csv",
        [
            "Cenario_Max_Lojas",
            "Loja",
            "Qtd_Cartas_Loja",
            "Subtotal_Loja_BRL",
            "Edição",
            "Número",
            "Nome",
            "Variante",
            "Preço BRL",
            "Estado",
            "Média Mercado BRL",
            "Economia vs Média BRL",
            "Link direto da LigaPokémon",
        ],
        linhas_consolidadas,
    )


def exportar_ranking_lojas(
    pasta_saida: Path,
    ofertas_por_carta: dict[CartaId, list[Oferta]],
    top_n: int,
) -> None:
    """Exporta `ranking_lojas_cobertura.csv` com as top N lojas isoladas por cobertura."""
    total_cartas = len(ofertas_por_carta)
    por_loja: dict[str, dict[CartaId, float]] = defaultdict(dict)
    for carta, ofertas in ofertas_por_carta.items():
        for o in ofertas:
            atual = por_loja[o.loja].get(carta)
            if atual is None or o.preco_brl < atual:
                por_loja[o.loja][carta] = o.preco_brl

    ordenadas = sorted(
        por_loja.items(),
        key=lambda kv: (-len(kv[1]), sum(kv[1].values()), kv[0]),
    )[:top_n]

    linhas = []
    for rank, (loja, mapa_cartas) in enumerate(ordenadas, start=1):
        qtd = len(mapa_cartas)
        subtotal = sum(mapa_cartas.values())
        pct = (qtd / total_cartas * 100.0) if total_cartas else 0.0
        linhas.append([
            rank,
            loja,
            qtd,
            total_cartas,
            f"{pct:.2f}%",
            _fmt_brl(subtotal),
        ])

    _escrever_csv(
        pasta_saida / "ranking_lojas_cobertura.csv",
        [
            "Rank_Loja",
            "Loja",
            "Cartas_Distintas_Cobertas",
            "Total_Cartas_Disponiveis",
            "Cobertura_Pct",
            "Subtotal_BRL",
        ],
        linhas,
    )


def exportar_excel_opcional(
    pasta_saida: Path,
    cenarios_disponiveis: Sequence[int] = (),
) -> Path | None:
    """Gera também `relatorio_otimizacao.xlsx` consolidado se `openpyxl` existir."""
    try:
        import openpyxl
    except ImportError:
        return None

    wb = openpyxl.Workbook()
    if wb.active is not None:
        wb.remove(wb.active)

    abas: list[tuple[str, Path]] = [
        ("Resumo_Cenarios", pasta_saida / "resumo_cenarios_lojas.csv"),
        ("Melhor_Carrinho", pasta_saida / "melhor_carrinho_detalhado.csv"),
    ]
    for k in cenarios_disponiveis:
        abas.append((f"Cenario_{k}_Lojas", pasta_saida / f"carrinho_cenario_{k}_lojas.csv"))
    abas.extend([
        ("Ranking_Lojas", pasta_saida / "ranking_lojas_cobertura.csv"),
        ("Ranking_Edicoes", pasta_saida / "ranking_edicoes.csv"),
        ("Acima_Teto", pasta_saida / "cartas_acima_teto.csv"),
        ("Consolidado", pasta_saida / "consolidado_todas_edicoes.csv"),
        ("Sem_Estoque", pasta_saida / "cartas_sem_estoque.csv"),
    ])
    for titulo, csv_path in abas:
        if not csv_path.exists():
            continue
        ws = wb.create_sheet(title=titulo)
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for linha in csv.reader(f):
                ws.append(linha)

    xlsx_path = pasta_saida / "relatorio_otimizacao.xlsx"
    wb.save(xlsx_path)
    return xlsx_path


def _imprimir_resumo_execucao(
    cfg: OptimizationConfig,
    resultado_detalhado: ResultadoOtimizacao,
    total_disp: int,
    total_sem_estoque: int,
    total_acima_teto: int,
    edicoes_prioritarias: Sequence[str],
    ranking_edicoes: Sequence[RankingEdicao],
    xlsx_path: Path | None,
) -> None:
    """Exibe resumo claro com orçamento, lojas e distribuição por edição."""
    teto_desc = f"R$ {cfg.max_card_price:.2f}" if cfg.max_card_price is not None else "Sem teto"
    orc_desc = f"R$ {cfg.budget_target:.2f}" if cfg.budget_target is not None else "Sem orçamento alvo"
    if cfg.use_ranking_edicoes and ranking_edicoes:
        modo_ed = f"Ranking de edições (mais baratas primeiro; topo: {ranking_edicoes[0].set_code})"
    elif edicoes_prioritarias:
        modo_str = "Estrito" if cfg.strict_sets else "Prioridade"
        modo_ed = f"{modo_str} ({', '.join(extrair_set_code(e) for e in edicoes_prioritarias)})"
    else:
        modo_ed = "Todas (padrão)"

    print(f"\nTeto por carta aplicado: {teto_desc}")
    print(f"Orçamento alvo (cartas, sem frete): {orc_desc}")
    print(f"Estratégia de edições: {modo_ed}")
    print(f"Cartas únicas elegíveis na otimização: {total_disp}")
    print(f"Cartas sem estoque válido: {total_sem_estoque}")
    print(f"Cartas apenas acima do teto: {total_acima_teto}")
    print(f"Método usado: {resultado_detalhado.metodo}")

    custo = resultado_detalhado.custo_cartas
    if cfg.budget_target is not None and cfg.budget_target > 0:
        pct_uso = (custo / cfg.budget_target) * 100.0
        saldo = cfg.budget_target - custo
        orc_resumo = (
            f"R$ {custo:.2f} / R$ {cfg.budget_target:.2f} "
            f"({pct_uso:.1f}% utilizado, saldo R$ {saldo:.2f})"
        )
    else:
        orc_resumo = f"R$ {custo:.2f}"

    print(
        f"\nMelhor carrinho (até {cfg.max_lojas} lojas): "
        f"{resultado_detalhado.qtd_lojas} loja(s), "
        f"{resultado_detalhado.qtd_cartas}/{total_disp} cartas, "
        f"Valor das cartas: {orc_resumo}"
    )

    if resultado_detalhado.atribuicoes:
        por_loja: dict[str, list[Oferta]] = defaultdict(list)
        por_edicao: dict[str, list[Oferta]] = defaultdict(list)
        for oferta in resultado_detalhado.atribuicoes.values():
            por_loja[oferta.loja].append(oferta)
            por_edicao[oferta.carta.edicao].append(oferta)

        print("\nDistribuição por loja:")
        for loja, itens in sorted(
            por_loja.items(),
            key=lambda kv: (-len(kv[1]), sum(o.preco_brl for o in kv[1]), kv[0]),
        ):
            sub = sum(o.preco_brl for o in itens)
            print(f"  - {loja}: {len(itens)} carta(s) (R$ {sub:.2f})")

        prio_set = set(edicoes_prioritarias)
        print("\nDistribuição por edição:")
        for edicao, itens in sorted(
            por_edicao.items(),
            key=lambda kv: (kv[0] not in prio_set, -len(kv[1]), -sum(o.preco_brl for o in kv[1]), kv[0]),
        ):
            sub = sum(o.preco_brl for o in itens)
            tag = " [PRIORIDADE]" if edicao in prio_set else ""
            print(f"  - {edicao}{tag}: {len(itens)} carta(s) (R$ {sub:.2f})")

    if xlsx_path:
        print(f"\nPlanilha Excel gerada: {xlsx_path}")


def executar_pipeline(
    pasta_entrada: Path = PASTA_ENTRADA_CSVS,
    padrao_raiz: str = PADRAO_CSVS_RAIZ,
    pasta_saida: Path = PASTA_SAIDA,
    preco_max_carta: float | None = PRECO_MAX_CARTA,
    max_lojas_escolhido: int = MAX_LOJAS,
    cenarios: Sequence[int] = CENARIOS_LOJAS,
    top_ranking: int = TOP_LOJAS_RANKING,
    config: OptimizationConfig | None = None,
) -> list[ResultadoOtimizacao]:
    """Executa todo o fluxo offline: consolidação, teto, ranking, otimização e relatórios."""
    cfg = config or OptimizationConfig(
        pasta_entrada=pasta_entrada,
        padrao_raiz=padrao_raiz,
        pasta_saida=pasta_saida,
        max_card_price=preco_max_carta,
        max_lojas=max_lojas_escolhido,
        cenarios_lojas=tuple(cenarios),
        top_lojas_ranking=top_ranking,
    )

    arquivos = _listar_arquivos_entrada(cfg.pasta_entrada, cfg.padrao_raiz, Path("."))
    if not arquivos:
        print(
            f"Nenhum CSV encontrado em '{cfg.pasta_entrada}' nem no padrão '{cfg.padrao_raiz}'. "
            "Coloque os CSVs extraídos por edição nessa pasta e execute novamente."
        )
        return []

    print(f"Lendo {len(arquivos)} arquivo(s) CSV...")
    ofertas_por_carta, metadados_cartas = carregar_e_consolidar(arquivos)
    exportar_consolidado_e_sem_estoque(cfg.pasta_saida, ofertas_por_carta, metadados_cartas)

    ranking_edicoes = calcular_ranking_edicoes(
        arquivos_edicoes=arquivos,
        pasta_edicoes=cfg.pasta_entrada,
        analytics_dir=cfg.analytics_dir,
    )
    if ranking_edicoes:
        exportar_ranking_edicoes(cfg.pasta_saida, ranking_edicoes)

    ofertas_elegiveis, acima_teto = aplicar_teto_preco(ofertas_por_carta, cfg.max_card_price)
    exportar_cartas_acima_teto(cfg.pasta_saida, acima_teto, cfg.max_card_price)

    if not ofertas_elegiveis:
        print("Nenhuma oferta elegível encontrada após filtragem (Português + NM/SP + teto).")
        return []

    edicoes_disponiveis = sorted({c.edicao for c in ofertas_elegiveis})
    edicoes_prioritarias = resolver_edicoes_prioritarias(edicoes_disponiveis, cfg.priority_sets)

    if cfg.strict_sets:
        if not cfg.priority_sets:
            print("Modo estrito (--estrito) exige informar ao menos uma edição em --edicao.")
            return []
        if not edicoes_prioritarias:
            print(f"Nenhuma das edições informadas ({', '.join(cfg.priority_sets)}) possui cartas elegíveis.")
            return []
        ofertas_elegiveis = filtrar_por_edicoes(ofertas_elegiveis, edicoes_prioritarias)
        if not ofertas_elegiveis:
            print("Nenhuma oferta elegível restante após filtrar pelas edições estritas.")
            return []

    priority_rank_por_edicao: dict[str, int] | None = None
    if cfg.use_ranking_edicoes and ranking_edicoes:
        ordem_tokens = list(cfg.priority_sets) + [item.edicao for item in ranking_edicoes]
        edicoes_ordenadas = resolver_edicoes_prioritarias(edicoes_disponiveis, ordem_tokens)
        priority_rank_por_edicao = {ed: idx for idx, ed in enumerate(edicoes_ordenadas)}
        if not edicoes_prioritarias and edicoes_ordenadas:
            edicoes_prioritarias = [edicoes_ordenadas[0]]
    elif edicoes_prioritarias and not cfg.strict_sets:
        priority_rank_por_edicao = {ed: 0 for ed in edicoes_prioritarias}

    todos_cenarios = sorted(set(cfg.cenarios_lojas) | {cfg.max_lojas})
    total_cenarios = len(todos_cenarios)
    lojas_unicas = len({o.loja for ofertas in ofertas_elegiveis.values() for o in ofertas})
    print(
        f"Otimizando {len(ofertas_elegiveis)} carta(s) em {lojas_unicas} loja(s) "
        f"para {total_cenarios} cenário(s)..."
    )
    inicio_otim = time.perf_counter()
    resultados: list[ResultadoOtimizacao] = []
    for idx_cen, k in enumerate(todos_cenarios, start=1):
        _imprimir_barra_progresso(
            idx_cen - 1,
            total_cenarios,
            f"Resolvendo cenário até {k} loja(s)...",
            inicio_otim,
        )
        res = resolver_cenario(
            ofertas_elegiveis,
            k,
            budget_target=cfg.budget_target,
            priority_rank_por_edicao=priority_rank_por_edicao,
        )
        resultados.append(res)
        _imprimir_barra_progresso(
            idx_cen,
            total_cenarios,
            f"Cenário até {k} loja(s): {res.qtd_cartas} carta(s), R$ {res.custo_cartas:.2f}",
            inicio_otim,
        )

    resultados_resumo = [r for r in resultados if r.max_lojas in set(cfg.cenarios_lojas)]
    resultado_detalhado = next(r for r in resultados if r.max_lojas == cfg.max_lojas)

    total_disp = len(ofertas_elegiveis)
    inicio_exp = time.perf_counter()
    _imprimir_barra_progresso(0, 5, "Exportando resumo_cenarios_lojas.csv...", inicio_exp)
    exportar_resumo_cenarios(cfg.pasta_saida, resultados_resumo, total_disp)
    _imprimir_barra_progresso(1, 5, "Exportando melhor_carrinho_detalhado.csv...", inicio_exp)
    exportar_carrinho_detalhado(cfg.pasta_saida, resultado_detalhado, ofertas_elegiveis)
    _imprimir_barra_progresso(2, 5, "Exportando todos os cenários detalhados...", inicio_exp)
    exportar_todos_cenarios_detalhados(cfg.pasta_saida, resultados, ofertas_elegiveis)
    _imprimir_barra_progresso(3, 5, "Exportando ranking_lojas_cobertura.csv...", inicio_exp)
    exportar_ranking_lojas(cfg.pasta_saida, ofertas_elegiveis, cfg.top_lojas_ranking)
    _imprimir_barra_progresso(4, 5, "Exportando relatorio_otimizacao.xlsx...", inicio_exp)
    xlsx_path = exportar_excel_opcional(cfg.pasta_saida, todos_cenarios)
    _imprimir_barra_progresso(5, 5, "Arquivos gerados com sucesso!", inicio_exp)

    _imprimir_resumo_execucao(
        cfg=cfg,
        resultado_detalhado=resultado_detalhado,
        total_disp=total_disp,
        total_sem_estoque=len(metadados_cartas) - len(ofertas_por_carta),
        total_acima_teto=len(acima_teto),
        edicoes_prioritarias=edicoes_prioritarias,
        ranking_edicoes=ranking_edicoes,
        xlsx_path=xlsx_path,
    )
    return resultados


def _parse_teto_cli(valor: str) -> float | None:
    if valor.strip().lower() in {"none", "null", "sem", "ilimitado"}:
        return None
    num = float(valor.replace(",", "."))
    if num <= 0:
        raise argparse.ArgumentTypeError("O valor deve ser maior que zero ou 'none'.")
    return num


def _parse_edicoes_cli(valores: Sequence[str] | None) -> tuple[str, ...]:
    if not valores:
        return ()
    itens: list[str] = []
    for bruto in valores:
        for parte in bruto.split(","):
            limpo = parte.strip()
            if limpo:
                itens.append(limpo)
    return tuple(itens)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Otimizador offline de combinação de lojas Pokémon TCG (sem frete simulado)."
    )
    parser.add_argument(
        "--teto",
        type=_parse_teto_cli,
        default=PRECO_MAX_CARTA,
        help="Teto máximo em BRL por carta (ex.: 20.0, ou 'none' para sem teto).",
    )
    parser.add_argument(
        "--orcamento",
        "--budget",
        dest="orcamento",
        type=_parse_teto_cli,
        default=BUDGET_TARGET,
        help="Orçamento alvo total em BRL para soma das cartas, sem frete (ex.: 200.0 ou 'none').",
    )
    parser.add_argument(
        "--edicao",
        "--set",
        dest="edicoes",
        action="append",
        help="Edição(ões) prioritária(s) por sigla ou nome (ex.: --edicao SCR ou --edicao SCR,JTG).",
    )
    parser.add_argument(
        "--estrito",
        "--strict-sets",
        dest="estrito",
        action="store_true",
        default=STRICT_SETS,
        help="Considera apenas cartas das edições informadas em --edicao.",
    )
    parser.add_argument(
        "--ranking-edicoes",
        dest="ranking_edicoes",
        action="store_true",
        help="Prioriza automaticamente as coleções mais baratas para completar segundo o ranking de edições.",
    )
    parser.add_argument(
        "--max-lojas",
        type=int,
        default=MAX_LOJAS,
        help="Quantidade máxima de lojas para o carrinho detalhado (padrão: 4).",
    )
    args = parser.parse_args()
    edicoes = _parse_edicoes_cli(args.edicoes) or PRIORITY_SETS
    cfg = OptimizationConfig(
        max_card_price=args.teto,
        budget_target=args.orcamento,
        priority_sets=edicoes,
        strict_sets=args.estrito,
        use_ranking_edicoes=args.ranking_edicoes,
        max_lojas=args.max_lojas,
    )
    executar_pipeline(config=cfg)


if __name__ == "__main__":
    main()
