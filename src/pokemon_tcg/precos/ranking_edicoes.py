"""Ranking de edições/coleções com base no custo médio para completar e último snapshot."""

from __future__ import annotations

import csv
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from pokemon_tcg.config import EDICOES_DIR, VALUATION_ANALYTICS_DIR

IDIOMAS_ACEITOS = {"portugues", "português", "pt", "pt-br"}
ESTADOS_ACEITOS = {"nm", "sp"}


@dataclass(frozen=True)
class RankingEdicao:
    """Métricas consolidadas de custo e progresso de uma coleção."""

    rank: int
    edicao: str
    set_code: str
    qtd_possuidas: int
    qtd_faltantes: int
    qtd_com_estoque: int
    qtd_sem_estoque: int
    pct_completo: float
    custo_medio_completar: float
    custo_minimo_completar: float
    custo_medio_por_carta: float
    valor_possuido_medio: float
    snapshot_data: str | None


def extrair_set_code(edicao: str) -> str:
    """Extrai a sigla entre parênteses (ex.: 'Stellar Crown (SCR)' -> 'SCR')."""
    match = re.search(r"\(([^)]+)\)", edicao)
    if match:
        return match.group(1).strip().upper()
    return edicao.strip().upper()


def _normalizar_numero(numero: str) -> str:
    limpo = numero.strip()
    if limpo.isdigit():
        return limpo.zfill(3)
    return limpo.upper()


def _normalizar_variante(variante: str) -> str:
    v = variante.strip()
    mapa = {
        "holofoil": "Foil",
        "reverse holofoil": "Reverse Foil",
        "reverse foil": "Reverse Foil",
        "normal": "Normal",
    }
    return mapa.get(v.lower(), v or "Normal")


def _parse_preco(valor: str | None) -> float | None:
    if not valor:
        return None
    limpo = re.sub(r"[^\d,.\-]", "", valor.strip())
    if not limpo:
        return None
    if "," in limpo and "." in limpo:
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


def _normalizar_chave_coluna(nome: str) -> str:
    return re.sub(r"\s+", " ", nome.strip().lower())


def _mapear_colunas(fieldnames: Sequence[str] | None) -> dict[str, str]:
    if not fieldnames:
        return {}
    aliases = {
        "edicao": {"edicao", "edição", "set", "colecao", "coleção"},
        "numero": {"numero", "número", "numero_carta", "num"},
        "variante": {"variante", "variante_necessaria", "versao", "versão"},
        "loja": {"loja", "nome da loja", "nome_loja", "vendedor"},
        "preco_brl": {"preco_brl", "preço brl", "preco brl", "preco", "preço", "valor"},
        "idioma": {"idioma", "lang", "lingua", "língua"},
        "estado": {"estado", "conservacao", "conservação", "qualidade", "condicao", "condição"},
    }
    normalizados = {_normalizar_chave_coluna(col): col for col in fieldnames}
    mapa: dict[str, str] = {}
    for canonico, conjunto in aliases.items():
        for alias in conjunto:
            if alias in normalizados:
                mapa[canonico] = normalizados[alias]
                break
    return mapa


def carregar_ultimo_snapshot(
    analytics_dir: Path = VALUATION_ANALYTICS_DIR,
) -> tuple[str | None, set[tuple[str, str, str]], dict[str, tuple[int, float]]]:
    """Lê o último snapshot em `historico_granular.parquet` (se existir).

    Retorna:
        (data_snapshot, chaves_possuidas, resumo_por_set)
        onde chaves_possuidas = {(set_code, numero_norm, variante_norm)}
        e resumo_por_set = {set_code: (qtd_possuidas, valor_total_medio)}.
    """
    parquet_path = analytics_dir / "historico_granular.parquet"
    if not parquet_path.exists():
        return None, set(), {}

    try:
        import pandas as pd
    except ImportError:
        return None, set(), {}

    df = pd.read_parquet(parquet_path)
    if df.empty or "data_coleta" not in df.columns:
        return None, set(), {}

    latest_date = str(df["data_coleta"].max())
    df_latest = df[df["data_coleta"] == latest_date]

    chaves_possuidas: set[tuple[str, str, str]] = set()
    resumo_qtd: dict[str, int] = defaultdict(int)
    resumo_valor: dict[str, float] = defaultdict(float)

    for row in df_latest.itertuples(index=False):
        set_code = str(getattr(row, "set_code", "")).strip().upper()
        numero = _normalizar_numero(str(getattr(row, "numero", "")))
        variante = _normalizar_variante(str(getattr(row, "variante_liga", "")))
        valor = float(getattr(row, "valor_total_medio", 0.0) or 0.0)
        if set_code:
            chaves_possuidas.add((set_code, numero, variante))
            resumo_qtd[set_code] += 1
            resumo_valor[set_code] += valor

    resumo_por_set = {
        sc: (resumo_qtd[sc], round(resumo_valor[sc], 2)) for sc in resumo_qtd
    }
    return latest_date, chaves_possuidas, resumo_por_set


def calcular_ranking_edicoes(
    arquivos_edicoes: Iterable[Path] | None = None,
    pasta_edicoes: Path = EDICOES_DIR,
    analytics_dir: Path = VALUATION_ANALYTICS_DIR,
) -> list[RankingEdicao]:
    """Calcula o ranking das edições ordenadas pelo menor custo médio para completar."""
    if arquivos_edicoes is None:
        arquivos = sorted(pasta_edicoes.glob("*.csv")) if pasta_edicoes.is_dir() else []
    else:
        arquivos = list(arquivos_edicoes)

    if not arquivos:
        return []

    snapshot_data, possuidas_keys, resumo_snapshot = carregar_ultimo_snapshot(analytics_dir)

    # Mapeia (edicao, num_norm, var_norm) -> lista de preços válidos em BRL
    precos_por_carta: dict[tuple[str, str, str], list[float]] = {}
    edicao_por_set_code: dict[str, str] = {}

    for caminho in arquivos:
        if not caminho.is_file():
            continue
        with caminho.open("r", encoding="utf-8-sig", newline="") as f:
            amostra = f.read(4096)
            f.seek(0)
            if not amostra.strip():
                continue
            delim = ";" if amostra.count(";") > amostra.count(",") else ","
            leitor = csv.DictReader(f, delimiter=delim)
            col = _mapear_colunas(leitor.fieldnames)

            for row in leitor:
                edicao = (row.get(col.get("edicao", ""), "") or "").strip()
                numero = (row.get(col.get("numero", ""), "") or "").strip()
                variante = (row.get(col.get("variante", ""), "") or "").strip() or "Normal"
                if not edicao and not numero:
                    continue

                set_code = extrair_set_code(edicao)
                edicao_por_set_code.setdefault(set_code, edicao)
                num_norm = _normalizar_numero(numero)
                var_norm = _normalizar_variante(variante)

                # Se a carta já consta no último snapshot como possuída, não conta como faltante
                if (set_code, num_norm, var_norm) in possuidas_keys:
                    continue

                chave = (edicao, num_norm, var_norm)
                precos_por_carta.setdefault(chave, [])

                loja = (row.get(col.get("loja", ""), "") or "").strip()
                preco_brl = _parse_preco(row.get(col.get("preco_brl", "")))
                idioma = (row.get(col.get("idioma", ""), "") or "").strip()
                estado = (row.get(col.get("estado", ""), "") or "").strip().upper()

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

                precos_por_carta[chave].append(preco_brl)

    # Agrega por edição
    stats: dict[str, dict[str, float | int]] = {}
    for (edicao, _num, _var), precos in precos_por_carta.items():
        st = stats.setdefault(
            edicao,
            {
                "faltantes": 0,
                "com_estoque": 0,
                "sem_estoque": 0,
                "custo_medio": 0.0,
                "custo_minimo": 0.0,
            },
        )
        st["faltantes"] += 1
        if precos:
            st["com_estoque"] += 1
            st["custo_medio"] += sum(precos) / len(precos)
            st["custo_minimo"] += min(precos)
        else:
            st["sem_estoque"] += 1

    itens_sem_rank: list[RankingEdicao] = []
    for edicao, st in stats.items():
        set_code = extrair_set_code(edicao)
        qtd_possuidas, valor_possuido = resumo_snapshot.get(set_code, (0, 0.0))
        qtd_faltantes = int(st["faltantes"])
        qtd_com_estoque = int(st["com_estoque"])
        qtd_sem_estoque = int(st["sem_estoque"])
        custo_medio = float(st["custo_medio"])
        custo_minimo = float(st["custo_minimo"])
        total_mapeado = qtd_possuidas + qtd_faltantes
        pct_completo = (qtd_possuidas / total_mapeado * 100.0) if total_mapeado > 0 else 0.0
        custo_medio_carta = (custo_medio / qtd_com_estoque) if qtd_com_estoque > 0 else 0.0

        itens_sem_rank.append(
            RankingEdicao(
                rank=0,
                edicao=edicao,
                set_code=set_code,
                qtd_possuidas=qtd_possuidas,
                qtd_faltantes=qtd_faltantes,
                qtd_com_estoque=qtd_com_estoque,
                qtd_sem_estoque=qtd_sem_estoque,
                pct_completo=round(pct_completo, 1),
                custo_medio_completar=round(custo_medio, 2),
                custo_minimo_completar=round(custo_minimo, 2),
                custo_medio_por_carta=round(custo_medio_carta, 2),
                valor_possuido_medio=round(valor_possuido, 2),
                snapshot_data=snapshot_data,
            )
        )

    itens_sem_rank.sort(
        key=lambda r: (
            r.qtd_com_estoque == 0,
            r.custo_medio_completar,
            r.qtd_faltantes,
            r.edicao,
        )
    )

    return [
        RankingEdicao(
            rank=idx,
            edicao=item.edicao,
            set_code=item.set_code,
            qtd_possuidas=item.qtd_possuidas,
            qtd_faltantes=item.qtd_faltantes,
            qtd_com_estoque=item.qtd_com_estoque,
            qtd_sem_estoque=item.qtd_sem_estoque,
            pct_completo=item.pct_completo,
            custo_medio_completar=item.custo_medio_completar,
            custo_minimo_completar=item.custo_minimo_completar,
            custo_medio_por_carta=item.custo_medio_por_carta,
            valor_possuido_medio=item.valor_possuido_medio,
            snapshot_data=item.snapshot_data,
        )
        for idx, item in enumerate(itens_sem_rank, start=1)
    ]


def exportar_ranking_edicoes(pasta_saida: Path, ranking: Sequence[RankingEdicao]) -> Path:
    """Exporta `ranking_edicoes.csv` na pasta de saída."""
    pasta_saida.mkdir(parents=True, exist_ok=True)
    caminho = pasta_saida / "ranking_edicoes.csv"
    with caminho.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "Rank_Edicao",
            "Sigla",
            "Edicao",
            "Possuidas_Snapshot",
            "Faltantes",
            "Com_Estoque",
            "Sem_Estoque",
            "Pct_Completo",
            "Custo_Medio_Completar_BRL",
            "Custo_Minimo_Completar_BRL",
            "Custo_Medio_Por_Carta_BRL",
            "Valor_Possuido_Medio_BRL",
            "Data_Snapshot",
        ])
        for item in ranking:
            writer.writerow([
                item.rank,
                item.set_code,
                item.edicao,
                item.qtd_possuidas,
                item.qtd_faltantes,
                item.qtd_com_estoque,
                item.qtd_sem_estoque,
                f"{item.pct_completo:.1f}%",
                f"{item.custo_medio_completar:.2f}",
                f"{item.custo_minimo_completar:.2f}",
                f"{item.custo_medio_por_carta:.2f}",
                f"{item.valor_possuido_medio:.2f}",
                item.snapshot_data or "",
            ])
    return caminho
