#!/usr/bin/env python3
"""
Gerador de Dashboard HTML Interativo para Valuation de Coleção Pokémon TCG.

Lê `historico_granular.parquet` e `historico_consolidado.csv` de forma segura
enquanto o script de scraping roda em paralelo, utilizando cópia isolada em
diretório temporário (`tmp_dashboard_src/`) com política de retry e limpeza.

Gera um arquivo único `dashboard_colecao.html` autocontido (JSON embutido +
Chart.js via CDN + filtros dinâmicos em JavaScript).
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from pokemon_tcg.config import (
    DASHBOARD_HTML_PATH,
    DASHBOARD_TMP_DIR,
    EDICOES_DIR,
    VALUATION_ANALYTICS_DIR,
)
from pokemon_tcg.energia import prevenir_suspensao_windows, reforcar_anti_suspensao
from pokemon_tcg.valuation.rarity_lookup import enrich_granular_rarities
from pokemon_tcg.normalizacao import (
    canonical_set_code,
    extrair_set_code,
    mapear_colunas_csv,
    normalizar_numero_carta,
    normalizar_variante_liga,
    parse_preco,
)
from pokemon_tcg.precos.ranking_edicoes import (
    ESTADOS_ACEITOS,
    IDIOMAS_ACEITOS,
    calcular_ranking_edicoes,
    carregar_ultimo_snapshot,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("build_dashboard_html")

# Caminhos padrão centralizados em data/valuation/
DEFAULT_ANALYTICS_DIR = VALUATION_ANALYTICS_DIR
DEFAULT_OUTPUT_HTML = DASHBOARD_HTML_PATH
DEFAULT_TMP_DIR = DASHBOARD_TMP_DIR

# Mapeamento de aliases para normalização segura de colunas
GRANULAR_COLUMN_ALIASES: dict[str, list[str]] = {
    "data_coleta": ["data_coleta", "data", "date", "dt_coleta"],
    "card_uid": ["card_uid", "uid", "id_carta", "id"],
    "set_code": ["set_code", "codigo_set", "edicao_codigo", "set_id"],
    "set_name": ["set_name", "colecao", "edicao", "set"],
    "numero": ["numero", "card_number", "number", "num"],
    "nome": ["nome", "card_name", "name", "carta"],
    "raridade": ["raridade", "rarity"],
    "variante_pkmn": ["variante_pkmn", "variant_pkmn"],
    "variante_liga": ["variante_liga", "variante", "variant"],
    "quantidade_possuida": ["quantidade_possuida", "quantidade", "qtd", "qty"],
    "preco_unitario_medio": ["preco_unitario_medio", "preco_medio", "unit_avg_price"],
    "preco_unitario_minimo": ["preco_unitario_minimo", "preco_minimo", "unit_min_price"],
    "valor_total_medio": ["valor_total_medio", "total_medio", "total_avg_value"],
    "valor_total_minimo": ["valor_total_minimo", "total_minimo", "total_min_value"],
    "faixa_valor": ["faixa_valor", "faixa", "price_tier"],
    "status_coleta": ["status_coleta", "status", "coleta_status"],
}

CONSOLIDATED_COLUMN_ALIASES: dict[str, list[str]] = {
    "data_coleta": ["data_coleta", "data", "date"],
    "dimensao": ["dimensao", "dimension", "tipo"],
    "categoria": ["categoria", "category", "grupo"],
    "qtd_cartas_unicas": ["qtd_cartas_unicas", "cartas_unicas"],
    "qtd_total_unidades": ["qtd_total_unidades", "total_unidades", "qtd_unidades"],
    "qtd_precificadas": ["qtd_precificadas", "precificadas"],
    "qtd_fallback_normal": ["qtd_fallback_normal", "fallback_normal"],
    "qtd_sem_estoque": ["qtd_sem_estoque", "sem_estoque"],
    "cobertura_pct": ["cobertura_pct", "cobertura"],
    "valor_total_medio": ["valor_total_medio", "total_medio"],
    "valor_total_minimo": ["valor_total_minimo", "total_minimo"],
}


def resolve_source_path(explicit_path: Path | None, filename: str) -> Path:
    """Resolve o caminho do arquivo de origem priorizando `valuation/data/analytics/`."""
    if explicit_path is not None:
        return explicit_path
    analytics_candidate = DEFAULT_ANALYTICS_DIR / filename
    if analytics_candidate.exists():
        return analytics_candidate
    root_candidate = BASE_DIR / filename
    if root_candidate.exists():
        return root_candidate
    return analytics_candidate


def copy_with_retry(
    src: Path,
    dst_dir: Path,
    max_retries: int = 5,
    sleep_sec: float = 0.6,
) -> Path | None:
    """
    Copia um arquivo para `dst_dir` com `shutil.copy2` usando retry + sleep
    para evitar falhas de lock/escrita concorrente durante o scraping.
    Retorna `None` se o arquivo não existir.
    """
    if not src.exists():
        logger.warning("Arquivo de origem ainda não existe: %s", src)
        return None

    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / src.name

    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            shutil.copy2(src, dst)
            return dst
        except (PermissionError, OSError) as exc:
            last_exc = exc
            logger.warning(
                "Bloqueio momentâneo ao copiar %s (tentativa %d/%d): %s",
                src.name,
                attempt,
                max_retries,
                exc,
            )
            time.sleep(sleep_sec * attempt)

    logger.error("Falha ao copiar %s após %d tentativas: %s", src, max_retries, last_exc)
    return None


def safe_load_sources(
    parquet_src: Path,
    csv_src: Path,
    tmp_dir: Path,
    max_retries: int = 5,
    sleep_sec: float = 0.6,
) -> tuple[pd.DataFrame | None, pd.DataFrame | None, dict[str, Any]]:
    """
    Realiza cópia isolada dos arquivos de dados para `tmp_dir`, carrega em memória
    e remove os arquivos temporários ao final. Nunca lê os arquivos originais diretamente.
    """
    meta: dict[str, Any] = {
        "parquet_encontrado": parquet_src.exists(),
        "csv_encontrado": csv_src.exists(),
        "parquet_lido": False,
        "csv_lido": False,
        "avisos": [],
    }
    df_granular: pd.DataFrame | None = None
    df_consolidated: pd.DataFrame | None = None

    try:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)

        # Leitura segura do Parquet com retry (cópia + parse)
        for attempt in range(1, max_retries + 1):
            copied_pq = copy_with_retry(parquet_src, tmp_dir, max_retries=max_retries, sleep_sec=sleep_sec)
            if copied_pq is None:
                break
            if copied_pq.stat().st_size == 0:
                meta["avisos"].append("Arquivo Parquet existe, mas está vazio no momento.")
                break
            try:
                df_granular = pd.read_parquet(copied_pq)
                meta["parquet_lido"] = True
                break
            except Exception as exc:
                logger.warning(
                    "Erro ao ler cópia do Parquet (tentativa %d/%d): %s",
                    attempt,
                    max_retries,
                    exc,
                )
                if attempt < max_retries:
                    time.sleep(sleep_sec)
                else:
                    meta["avisos"].append(f"Parquet indisponível durante escrita concorrente: {exc}")

        # Leitura segura do CSV consolidado com retry (cópia + parse)
        for attempt in range(1, max_retries + 1):
            copied_csv = copy_with_retry(csv_src, tmp_dir, max_retries=max_retries, sleep_sec=sleep_sec)
            if copied_csv is None:
                break
            if copied_csv.stat().st_size == 0:
                meta["avisos"].append("Arquivo CSV consolidado existe, mas está vazio no momento.")
                break
            try:
                df_consolidated = pd.read_csv(copied_csv, dtype={"data_coleta": str})
                meta["csv_lido"] = True
                break
            except pd.errors.EmptyDataError:
                meta["avisos"].append("Arquivo CSV consolidado sem registros ainda.")
                break
            except Exception as exc:
                logger.warning(
                    "Erro ao ler cópia do CSV (tentativa %d/%d): %s",
                    attempt,
                    max_retries,
                    exc,
                )
                if attempt < max_retries:
                    time.sleep(sleep_sec)
                else:
                    meta["avisos"].append(f"CSV indisponível durante escrita concorrente: {exc}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return df_granular, df_consolidated, meta


def normalize_columns(df: pd.DataFrame, aliases: dict[str, list[str]]) -> pd.DataFrame:
    """Normaliza nomes de colunas usando mapa de aliases (case-insensitive)."""
    df = df.copy()
    lower_to_actual = {str(c).strip().lower(): c for c in df.columns}
    rename_map: dict[str, str] = {}

    for canonical, candidates in aliases.items():
        if canonical in df.columns:
            continue
        for cand in candidates:
            actual = lower_to_actual.get(cand.lower())
            if actual is not None and actual not in rename_map:
                rename_map[actual] = canonical
                break

    if rename_map:
        df = df.rename(columns=rename_map)
    return df


def classify_price_tier(unit_price: float) -> str:
    """Fallback para calcular faixa_valor caso a coluna não esteja presente."""
    if unit_price < 2.0:
        return "< R$ 2"
    if unit_price <= 20.0:
        return "R$ 2 - R$ 20"
    if unit_price <= 100.0:
        return "R$ 20 - R$ 100"
    return "> R$ 100"


def prepare_granular_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Garante schema consistente, tipos numéricos e preenchimento de fallbacks."""
    df = normalize_columns(df, GRANULAR_COLUMN_ALIASES)

    str_defaults = {
        "data_coleta": datetime.now().strftime("%Y-%m-%d"),
        "card_uid": "",
        "set_code": "",
        "set_name": "Não Informado",
        "numero": "",
        "nome": "Carta Sem Nome",
        "raridade": "Não Informado",
        "variante_pkmn": "Normal",
        "variante_liga": "Normal",
        "status_coleta": "OK",
    }
    for col, default_val in str_defaults.items():
        if col not in df.columns:
            df[col] = default_val
        df[col] = df[col].fillna(default_val).astype(str).str.strip()
        df.loc[df[col] == "", col] = default_val

    df, _ = enrich_granular_rarities(df)

    num_cols = [
        "quantidade_possuida",
        "preco_unitario_medio",
        "preco_unitario_minimo",
        "valor_total_medio",
        "valor_total_minimo",
    ]
    for col in num_cols:
        if col not in df.columns:
            df[col] = 0.0
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)

    df["quantidade_possuida"] = df["quantidade_possuida"].astype(int)

    # Recalcula totais se vieram zerados mas há preço unitário e quantidade
    mask_calc_med = (df["valor_total_medio"] == 0) & (df["preco_unitario_medio"] > 0) & (df["quantidade_possuida"] > 0)
    df.loc[mask_calc_med, "valor_total_medio"] = (
        df.loc[mask_calc_med, "preco_unitario_medio"] * df.loc[mask_calc_med, "quantidade_possuida"]
    )
    mask_calc_min = (df["valor_total_minimo"] == 0) & (df["preco_unitario_minimo"] > 0) & (df["quantidade_possuida"] > 0)
    df.loc[mask_calc_min, "valor_total_minimo"] = (
        df.loc[mask_calc_min, "preco_unitario_minimo"] * df.loc[mask_calc_min, "quantidade_possuida"]
    )

    if "faixa_valor" not in df.columns:
        df["faixa_valor"] = df["preco_unitario_medio"].apply(classify_price_tier)
    else:
        df["faixa_valor"] = df["faixa_valor"].fillna("").astype(str).str.strip()
        empty_tier = df["faixa_valor"] == ""
        if empty_tier.any():
            df.loc[empty_tier, "faixa_valor"] = df.loc[empty_tier, "preco_unitario_medio"].apply(classify_price_tier)

    # Garante card_uid único caso ausente
    empty_uid = df["card_uid"] == ""
    if empty_uid.any():
        df.loc[empty_uid, "card_uid"] = (
            df.loc[empty_uid, "set_code"]
            + "|"
            + df.loc[empty_uid, "numero"]
            + "|"
            + df.loc[empty_uid, "variante_liga"]
        )

    return df


def _carregar_cartas_faltantes_por_edicao() -> dict[str, list[dict[str, Any]]]:
    """Carrega a relação de cartas faltantes por edição a partir de `EDICOES_DIR`."""
    if not EDICOES_DIR.is_dir():
        return {}

    _, possuidas_keys, _ = carregar_ultimo_snapshot(DEFAULT_ANALYTICS_DIR)
    agregado: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    for caminho in sorted(EDICOES_DIR.glob("*.csv")):
        if not caminho.is_file():
            continue
        with caminho.open("r", encoding="utf-8-sig", newline="") as f:
            amostra = f.read(4096)
            f.seek(0)
            if not amostra.strip():
                continue
            delim = ";" if amostra.count(";") > amostra.count(",") else ","
            leitor = csv.DictReader(f, delimiter=delim)
            col = mapear_colunas_csv(leitor.fieldnames)

            for row in leitor:
                edicao = (row.get(col.get("edicao", ""), "") or "").strip()
                numero = (row.get(col.get("numero", ""), "") or "").strip()
                nome_raw = (row.get(col.get("nome", ""), "") or "").strip()
                nome_norm = " ".join(nome_raw.lower().split())
                variante = (row.get(col.get("variante", ""), "") or "").strip() or "Normal"
                if not edicao and not numero:
                    continue

                set_code = canonical_set_code(extrair_set_code(edicao))
                num_norm = normalizar_numero_carta(numero)
                var_norm = normalizar_variante_liga(variante)
                if (set_code, num_norm, nome_norm, var_norm) in possuidas_keys:
                    continue

                chave = (edicao, num_norm, nome_norm, var_norm)
                entry = agregado.setdefault(
                    chave,
                    {
                        "numero": num_norm,
                        "nome": nome_raw or f"Carta #{num_norm}",
                        "variante": var_norm,
                        "precos": [],
                        "url": "",
                    },
                )
                url = (row.get(col.get("url", ""), "") or "").strip()
                if url and not entry["url"]:
                    entry["url"] = url

                loja = (row.get(col.get("loja", ""), "") or "").strip()
                preco_brl = parse_preco(row.get(col.get("preco_brl", "")))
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
                entry["precos"].append(preco_brl)

    por_edicao: dict[str, list[dict[str, Any]]] = {}
    for (edicao, _num, _nome, _var), entry in agregado.items():
        precos = entry["precos"]
        custo_med = round(sum(precos) / len(precos), 2) if precos else None
        custo_min = round(min(precos), 2) if precos else None
        por_edicao.setdefault(edicao, []).append(
            {
                "numero": entry["numero"],
                "nome": entry["nome"],
                "variante": entry["variante"],
                "qtd_ofertas": len(precos),
                "custo_medio": custo_med,
                "custo_minimo": custo_min,
                "url": entry["url"],
            }
        )

    for cartas in por_edicao.values():
        cartas.sort(
            key=lambda c: (
                c["custo_medio"] is None,
                -(c["custo_medio"] or 0.0),
                c["numero"],
            )
        )
    return por_edicao


def build_ranking_edicoes_payload() -> list[dict[str, Any]]:
    """Calcula e serializa o ranking das edições para o payload do dashboard."""
    try:
        ranking = calcular_ranking_edicoes()
        cartas_por_edicao = _carregar_cartas_faltantes_por_edicao()
    except Exception as exc:
        logger.warning("Não foi possível calcular ranking das edições: %s", exc)
        return []

    return [
        {
            "rank": item.rank,
            "edicao": item.edicao,
            "set_code": item.set_code,
            "qtd_possuidas": item.qtd_possuidas,
            "qtd_faltantes": item.qtd_faltantes,
            "qtd_com_estoque": item.qtd_com_estoque,
            "qtd_sem_estoque": item.qtd_sem_estoque,
            "pct_completo": item.pct_completo,
            "pct_faltante": round(max(0.0, 100.0 - item.pct_completo), 1),
            "custo_medio_completar": item.custo_medio_completar,
            "custo_minimo_completar": item.custo_minimo_completar,
            "custo_medio_por_carta": item.custo_medio_por_carta,
            "valor_possuido_medio": item.valor_possuido_medio,
            "snapshot_data": item.snapshot_data,
            "cartas_faltantes": cartas_por_edicao.get(item.edicao, []),
        }
        for item in ranking
    ]


def build_payload(
    df_granular: pd.DataFrame | None,
    df_consolidated: pd.DataFrame | None,
    meta: dict[str, Any],
) -> dict[str, Any]:
    """Prepara o payload JSON estruturado para embutir no HTML."""
    generated_at = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
    ranking_edicoes = build_ranking_edicoes_payload()

    has_granular = df_granular is not None and not df_granular.empty
    has_consolidated = df_consolidated is not None and not df_consolidated.empty

    if not has_granular and not has_consolidated:
        return {
            "has_data": bool(ranking_edicoes),
            "generated_at": generated_at,
            "latest_date": None,
            "prev_date": None,
            "meta": meta,
            "cards": [],
            "timeline": [],
            "movers": {"gainers": [], "losers": []},
            "prev_snapshot_summary": None,
            "ranking_edicoes": ranking_edicoes,
        }

    timeline: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    movers: dict[str, list[dict[str, Any]]] = {"gainers": [], "losers": []}
    latest_date: str | None = None
    prev_date: str | None = None
    prev_snapshot_summary: dict[str, Any] | None = None

    if has_granular:
        df_g = prepare_granular_dataframe(df_granular)
        dates = sorted(df_g["data_coleta"].unique().tolist())
        latest_date = dates[-1]
        prev_date = dates[-2] if len(dates) >= 2 else None

        # Série temporal agregada por data_coleta
        grouped = (
            df_g.groupby("data_coleta", as_index=False)
            .agg(
                valor_total_medio=("valor_total_medio", "sum"),
                valor_total_minimo=("valor_total_minimo", "sum"),
                qtd_unicas=("card_uid", "count"),
                qtd_unidades=("quantidade_possuida", "sum"),
                qtd_sem_estoque=("status_coleta", lambda s: int((s == "SEM_ESTOQUE").sum())),
            )
            .sort_values("data_coleta")
        )
        for row in grouped.to_dict(orient="records"):
            unicas = int(row["qtd_unicas"])
            sem_est = int(row["qtd_sem_estoque"])
            cobertura = round(((unicas - sem_est) / unicas * 100.0), 2) if unicas > 0 else 0.0
            timeline.append(
                {
                    "data_coleta": row["data_coleta"],
                    "valor_total_medio": round(float(row["valor_total_medio"]), 2),
                    "valor_total_minimo": round(float(row["valor_total_minimo"]), 2),
                    "qtd_unicas": unicas,
                    "qtd_unidades": int(row["qtd_unidades"]),
                    "cobertura_pct": cobertura,
                }
            )

        # Snapshot atual para exploração e filtros
        df_curr = df_g[df_g["data_coleta"] == latest_date].copy()
        cards_cols = [
            "card_uid",
            "set_code",
            "set_name",
            "numero",
            "nome",
            "raridade",
            "variante_liga",
            "quantidade_possuida",
            "preco_unitario_medio",
            "preco_unitario_minimo",
            "valor_total_medio",
            "valor_total_minimo",
            "faixa_valor",
            "status_coleta",
        ]
        for col in ["preco_unitario_medio", "preco_unitario_minimo", "valor_total_medio", "valor_total_minimo"]:
            df_curr[col] = df_curr[col].round(2)
        cards = df_curr[cards_cols].to_dict(orient="records")

        # Comparativo com snapshot anterior (Top Movers + delta global)
        if prev_date is not None:
            df_prev = df_g[df_g["data_coleta"] == prev_date].copy()
            prev_total_med = round(float(df_prev["valor_total_medio"].sum()), 2)
            prev_total_min = round(float(df_prev["valor_total_minimo"].sum()), 2)
            prev_snapshot_summary = {
                "data_coleta": prev_date,
                "valor_total_medio": prev_total_med,
                "valor_total_minimo": prev_total_min,
            }

            merged = df_curr.merge(
                df_prev[["card_uid", "preco_unitario_medio", "valor_total_medio"]],
                on="card_uid",
                how="inner",
                suffixes=("_curr", "_prev"),
            )
            if not merged.empty:
                merged["delta_brl"] = (merged["valor_total_medio_curr"] - merged["valor_total_medio_prev"]).round(2)
                merged["delta_pct"] = merged.apply(
                    lambda r: round(
                        (
                            (r["preco_unitario_medio_curr"] - r["preco_unitario_medio_prev"])
                            / r["preco_unitario_medio_prev"]
                            * 100.0
                        ),
                        2,
                    )
                    if r["preco_unitario_medio_prev"] > 0
                    else 0.0,
                    axis=1,
                )

                mover_cols = [
                    "card_uid",
                    "nome",
                    "set_code",
                    "set_name",
                    "numero",
                    "variante_liga",
                    "preco_unitario_medio_prev",
                    "preco_unitario_medio_curr",
                    "delta_brl",
                    "delta_pct",
                ]
                gainers = merged[merged["delta_brl"] > 0].sort_values("delta_brl", ascending=False).head(15)
                losers = merged[merged["delta_brl"] < 0].sort_values("delta_brl", ascending=True).head(15)
                movers["gainers"] = gainers[mover_cols].to_dict(orient="records")
                movers["losers"] = losers[mover_cols].to_dict(orient="records")

    elif has_consolidated:
        # Fallback caso apenas o CSV consolidado esteja disponível no início da coleta
        df_c = normalize_columns(df_consolidated, CONSOLIDATED_COLUMN_ALIASES)
        if "dimensao" in df_c.columns and "data_coleta" in df_c.columns:
            df_geral = df_c[df_c["dimensao"].astype(str).str.upper() == "GERAL"].sort_values("data_coleta")
            if not df_geral.empty:
                latest_date = str(df_geral["data_coleta"].iloc[-1])
                for row in df_geral.to_dict(orient="records"):
                    timeline.append(
                        {
                            "data_coleta": str(row.get("data_coleta", "")),
                            "valor_total_medio": round(float(row.get("valor_total_medio", 0.0) or 0.0), 2),
                            "valor_total_minimo": round(float(row.get("valor_total_minimo", 0.0) or 0.0), 2),
                            "qtd_unicas": int(row.get("qtd_cartas_unicas", 0) or 0),
                            "qtd_unidades": int(row.get("qtd_total_unidades", 0) or 0),
                            "cobertura_pct": round(float(row.get("cobertura_pct", 0.0) or 0.0), 2),
                        }
                    )

    return {
        "has_data": bool(cards or timeline or ranking_edicoes),
        "generated_at": generated_at,
        "latest_date": latest_date,
        "prev_date": prev_date,
        "meta": meta,
        "cards": cards,
        "timeline": timeline,
        "movers": movers,
        "prev_snapshot_summary": prev_snapshot_summary,
        "ranking_edicoes": ranking_edicoes,
    }


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Kanto Trainer Lab — Pokémon TCG Valuation</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.3/dist/chart.umd.min.js"></script>
  <style>
    :root {
      --bg: #f4f6fa;
      --surface: #ffffff;
      --surface-2: #f8fafc;
      --border: #e2e8f0;
      --text: #0f172a;
      --muted: #64748b;
      --poke-red: #e11d48;
      --accent: #0284c7;
      --accent-2: #6366f1;
      --gold: #eab308;
      --green: #16a34a;
      --green-bg: #dcfce7;
      --red: #e11d48;
      --red-bg: #ffe4e6;
      --amber: #d97706;
      --amber-bg: #fef3c7;
      --radius: 12px;
      --shadow: 0 1px 3px rgba(15, 23, 42, 0.06), 0 1px 2px rgba(15, 23, 42, 0.04);
    }

    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }

    .container {
      max-width: 1480px;
      margin: 0 auto;
      padding: 20px 24px 48px;
      position: relative;
      z-index: 1;
    }

    .pokeball-watermark {
      position: fixed;
      right: -90px;
      bottom: -90px;
      width: 440px;
      height: 440px;
      opacity: 0.055;
      pointer-events: none;
      z-index: 0;
      transform: rotate(-18deg);
    }

    /* Header */
    .header {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      box-shadow: var(--shadow);
      padding: 16px 20px;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 16px;
      margin-bottom: 18px;
      border-top: 4px solid var(--poke-red);
    }
    .brand-row {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .pokeball-icon {
      width: 34px;
      height: 34px;
      flex-shrink: 0;
    }
    .header h1 {
      margin: 0 0 4px;
      font-size: 1.45rem;
      font-weight: 700;
      letter-spacing: -0.02em;
      color: var(--text);
    }
    .header-meta {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      font-size: 0.83rem;
      color: var(--muted);
    }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 0.76rem;
      font-weight: 600;
      border: 1px solid transparent;
    }
    .badge-safe {
      background: #e0f2fe;
      color: #0369a1;
      border-color: #bae6fd;
    }
    .badge-ok {
      background: var(--green-bg);
      color: #15803d;
      border-color: #bbf7d0;
    }
    .badge-warn {
      background: var(--amber-bg);
      color: #b45309;
      border-color: #fde68a;
    }
    .badge-err {
      background: var(--red-bg);
      color: #be123c;
      border-color: #fecdd3;
    }

    /* Banner aviso */
    .notice {
      background: var(--amber-bg);
      border: 1px solid #fcd34d;
      color: #92400e;
      padding: 16px 20px;
      border-radius: var(--radius);
      margin-bottom: 18px;
    }
    .notice h2 { margin: 0 0 6px; font-size: 1.05rem; }
    .notice p { margin: 0; font-size: 0.9rem; }

    /* KPIs */
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(210px, 1fr));
      gap: 14px;
      margin-bottom: 18px;
    }
    @media (max-width: 1024px) {
      .kpi-grid { grid-template-columns: repeat(2, 1fr); }
    }
    @media (max-width: 600px) {
      .kpi-grid { grid-template-columns: 1fr; }
    }
    .kpi-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      box-shadow: var(--shadow);
      padding: 16px 18px;
      border-top: 3px solid var(--accent);
    }
    .kpi-card.kpi-green { border-top-color: var(--green); }
    .kpi-card.kpi-gold { border-top-color: var(--gold); }
    .kpi-card.kpi-red { border-top-color: var(--poke-red); }
    .kpi-label {
      font-size: 0.76rem;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--muted);
      margin-bottom: 8px;
    }
    .kpi-value {
      font-size: 1.65rem;
      font-weight: 700;
      letter-spacing: -0.02em;
      margin-bottom: 6px;
      color: var(--text);
    }
    .kpi-sub {
      font-size: 0.82rem;
      color: var(--muted);
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    .delta-pos { color: #15803d; font-weight: 600; }
    .delta-neg { color: #be123c; font-weight: 600; }

    /* Filter bar */
    .filter-panel {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      box-shadow: var(--shadow);
      padding: 16px 18px;
      margin-bottom: 18px;
    }
    .filter-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 12px;
      gap: 12px;
      flex-wrap: wrap;
    }
    .filter-title {
      font-size: 0.95rem;
      font-weight: 600;
    }
    .filter-grid {
      display: grid;
      grid-template-columns: 1.4fr repeat(5, 1fr);
      gap: 10px;
    }
    @media (max-width: 1200px) {
      .filter-grid { grid-template-columns: repeat(3, 1fr); }
    }
    @media (max-width: 700px) {
      .filter-grid { grid-template-columns: 1fr; }
    }
    .filter-group label {
      display: block;
      font-size: 0.75rem;
      font-weight: 500;
      color: var(--muted);
      margin-bottom: 4px;
    }
    .input-text {
      width: 100%;
      background: var(--surface-2);
      border: 1px solid var(--border);
      color: var(--text);
      padding: 8px 10px;
      border-radius: 8px;
      font-size: 0.85rem;
      outline: none;
    }
    .input-text:focus { border-color: var(--accent); background: var(--surface); }

    /* Multi-select dropdown */
    .ms-wrap { position: relative; }
    .ms-btn {
      width: 100%;
      background: var(--surface-2);
      border: 1px solid var(--border);
      color: var(--text);
      padding: 8px 10px;
      border-radius: 8px;
      font-size: 0.84rem;
      text-align: left;
      cursor: pointer;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 6px;
    }
    .ms-btn span {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .ms-menu {
      display: none;
      position: absolute;
      top: calc(100% + 4px);
      left: 0;
      right: 0;
      min-width: 210px;
      max-height: 260px;
      overflow-y: auto;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px;
      z-index: 50;
      box-shadow: 0 10px 25px rgba(15, 23, 42, 0.12);
    }
    .ms-wrap.open .ms-menu { display: block; }
    .ms-option {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 5px 6px;
      border-radius: 6px;
      font-size: 0.82rem;
      cursor: pointer;
    }
    .ms-option:hover { background: var(--surface-2); }
    .ms-option input { accent-color: var(--accent); cursor: pointer; }

    .btn {
      background: var(--surface-2);
      border: 1px solid var(--border);
      color: var(--text);
      padding: 7px 12px;
      border-radius: 8px;
      font-size: 0.82rem;
      font-weight: 500;
      cursor: pointer;
    }
    .btn:hover { border-color: var(--accent); color: var(--accent); background: #f0f9ff; }
    .btn.active {
      background: #e0f2fe;
      border-color: var(--accent);
      color: #0369a1;
      font-weight: 600;
    }

    /* Sections & Charts */
    .grid-2 {
      display: grid;
      grid-template-columns: 1.5fr 1fr;
      gap: 16px;
      margin-bottom: 18px;
    }
    .grid-equal {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 16px;
      margin-bottom: 18px;
    }
    @media (max-width: 1100px) {
      .grid-2, .grid-equal { grid-template-columns: 1fr; }
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      box-shadow: var(--shadow);
      padding: 16px 18px;
    }
    .card-full {
      margin-bottom: 18px;
    }
    .card-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      margin-bottom: 12px;
      flex-wrap: wrap;
    }
    .card-title {
      font-size: 0.96rem;
      font-weight: 600;
      margin: 0;
      color: var(--text);
    }
    .chart-box {
      position: relative;
      height: 270px;
      width: 100%;
    }
    .chart-box-tall {
      position: relative;
      height: 330px;
      width: 100%;
    }

    /* Tier summary pills */
    .tier-list {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 8px;
      margin-top: 12px;
    }
    @media (max-width: 900px) {
      .tier-list { grid-template-columns: repeat(2, 1fr); }
    }
    .tier-item {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 0.79rem;
    }
    .tier-item strong { display: block; font-size: 0.9rem; margin-top: 2px; color: var(--text); }

    /* Tables */
    .table-wrap {
      overflow-x: auto;
      border: 1px solid var(--border);
      border-radius: 10px;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.84rem;
    }
    th, td {
      padding: 9px 10px;
      text-align: left;
      border-bottom: 1px solid var(--border);
      white-space: nowrap;
    }
    th {
      background: var(--surface-2);
      color: var(--muted);
      font-weight: 600;
      font-size: 0.76rem;
      text-transform: uppercase;
      letter-spacing: 0.03em;
      user-select: none;
    }
    th.sortable { cursor: pointer; }
    th.sortable:hover { color: var(--text); }
    td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
    tr:hover td { background: #f8fafc; }
    tr.row-warn td { background: #fffbeb; }
    tr.row-err td { background: #fff1f2; }

    .pagination {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-top: 12px;
      font-size: 0.82rem;
      color: var(--muted);
      flex-wrap: wrap;
      gap: 10px;
    }
    .tab-group { display: flex; gap: 6px; }
    .page-tabs {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    .page-tab-btn {
      padding: 8px 14px;
      border-radius: 8px;
      font-size: 0.84rem;
      font-weight: 600;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--muted);
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .page-tab-btn:hover { color: var(--text); border-color: #cbd5e1; }
    .page-tab-btn.active {
      background: var(--accent);
      color: #ffffff;
      border-color: var(--accent);
    }
    .kpi-label-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 8px;
    }
    .kpi-label-row .kpi-label { margin-bottom: 0; }
    .kpi-icon { width: 17px; height: 17px; flex-shrink: 0; }
    .svg-chart-wrap { width: 100%; overflow-x: auto; }
    .svg-chart-wrap svg { width: 100%; height: auto; display: block; }
    .svg-tooltip {
      position: fixed;
      pointer-events: none;
      background: #0f172a;
      color: #f8fafc;
      padding: 8px 11px;
      border-radius: 8px;
      font-size: 12px;
      line-height: 1.4;
      box-shadow: 0 8px 20px rgba(15, 23, 42, 0.25);
      z-index: 60;
      display: none;
      max-width: 260px;
    }
    .rank-list-row {
      display: grid;
      grid-template-columns: minmax(260px, 1.35fr) minmax(220px, 1fr) minmax(180px, 0.85fr);
      align-items: center;
      gap: 16px;
      padding: 10px 0;
      border-bottom: 1px solid var(--border);
    }
    @media (max-width: 820px) {
      .rank-list-row {
        grid-template-columns: 1fr;
        gap: 10px;
      }
      .rank-cost-col { text-align: left; }
    }
    .rank-list-row:last-child { border-bottom: 0; }
    .rank-set-col {
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
    }
    .rank-badge {
      width: 30px;
      height: 30px;
      border-radius: 8px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      font-size: 0.78rem;
      font-weight: 700;
      background: #f1f5f9;
      color: #475569;
      flex-shrink: 0;
    }
    .rank-badge.top3 {
      background: var(--green-bg);
      color: #15803d;
    }
    .rank-progress-col {
      width: 100%;
      min-width: 0;
    }
    .rank-progress-meta {
      display: flex;
      justify-content: space-between;
      font-size: 0.78rem;
      margin-bottom: 4px;
      font-variant-numeric: tabular-nums;
    }
    .rank-progress-track {
      width: 100%;
      height: 9px;
      background: var(--border);
      border-radius: 999px;
      overflow: hidden;
    }
    .rank-progress-fill {
      height: 100%;
      background: var(--green);
      border-radius: 999px;
    }
    .rank-cost-col {
      text-align: right;
      min-width: 165px;
      font-variant-numeric: tabular-nums;
    }
    .rank-row-item {
      border-bottom: 1px solid var(--border);
    }
    .rank-row-item:last-child { border-bottom: 0; }
    .rank-list-row.rank-toggle {
      cursor: pointer;
      border-bottom: 0;
      padding: 10px 6px;
      border-radius: 8px;
      transition: background 0.15s ease;
    }
    .rank-list-row.rank-toggle:hover { background: var(--surface-2); }
    .rank-chevron {
      width: 18px;
      height: 18px;
      color: var(--muted);
      transition: transform 0.18s ease;
      flex-shrink: 0;
    }
    .rank-row-item.open .rank-chevron {
      transform: rotate(90deg);
      color: var(--accent);
    }
    .rank-dropdown {
      display: none;
      margin: 2px 0 12px;
      padding: 12px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 10px;
    }
    .rank-row-item.open .rank-dropdown { display: block; }
    .rank-dropdown-toolbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 10px;
    }
    .rank-dropdown-scroll {
      max-height: 320px;
      overflow-y: auto;
      background: var(--surface);
    }
    .rank-card-link {
      color: var(--accent);
      text-decoration: none;
      font-weight: 600;
    }
    .rank-card-link:hover { text-decoration: underline; }
    .empty-msg {
      color: var(--muted);
      font-size: 0.88rem;
      padding: 20px 0;
      text-align: center;
    }
  </style>
</head>
<body>
  <svg class="pokeball-watermark" viewBox="0 0 100 100" aria-hidden="true">
    <circle cx="50" cy="50" r="46" fill="none" stroke="#0f172a" stroke-width="5"/>
    <path d="M4,50 A46,46 0 0,1 96,50 Z" fill="#e11d48"/>
    <line x1="4" y1="50" x2="36" y2="50" stroke="#0f172a" stroke-width="5"/>
    <line x1="64" y1="50" x2="96" y2="50" stroke="#0f172a" stroke-width="5"/>
    <circle cx="50" cy="50" r="14" fill="none" stroke="#0f172a" stroke-width="5"/>
    <circle cx="50" cy="50" r="6" fill="#0f172a"/>
  </svg>
  <div class="container">
    <header class="header">
      <div class="brand-row">
        <svg class="pokeball-icon" viewBox="0 0 100 100" aria-hidden="true">
          <circle cx="50" cy="50" r="46" fill="#ffffff" stroke="#0f172a" stroke-width="6"/>
          <path d="M4,50 A46,46 0 0,1 96,50 Z" fill="#e11d48" stroke="#0f172a" stroke-width="6"/>
          <line x1="4" y1="50" x2="96" y2="50" stroke="#0f172a" stroke-width="6"/>
          <circle cx="50" cy="50" r="14" fill="#ffffff" stroke="#0f172a" stroke-width="6"/>
          <circle cx="50" cy="50" r="6" fill="#0f172a"/>
        </svg>
        <div>
          <h1>Kanto Trainer Lab — Pokémon TCG Valuation</h1>
          <div class="header-meta">
            <span>Gerado em: <strong id="meta-generated">-</strong></span>
            <span>Snapshot atual: <strong id="meta-latest-date">-</strong></span>
            <span id="meta-prev-wrap" style="display:none;">Snapshot anterior: <strong id="meta-prev-date">-</strong></span>
          </div>
        </div>
      </div>
      <div class="header-meta">
        <div class="page-tabs" id="page-tabs" role="tablist" aria-label="Páginas do Dashboard">
          <button class="page-tab-btn active" data-page="valuation" type="button">Valuation da Coleção</button>
          <button class="page-tab-btn" data-page="ranking" type="button">Ranking das Edições</button>
        </div>
        <span class="badge badge-safe" title="Arquivos copiados para pasta temporária com retry antes da leitura">
          Leitura Segura: Cópia Isolada em Paralelo
        </span>
        <span id="status-badge" class="badge badge-ok">Carregando...</span>
      </div>
    </header>

    <div id="no-data-banner" class="notice" style="display:none;">
      <h2>Coleta em andamento / sem dados consolidados ainda</h2>
      <p id="no-data-detail">
        Os arquivos de valuation ainda estão sendo inicializados pelo scraper. Execute novamente o gerador em alguns instantes.
      </p>
    </div>

    <div id="page-valuation">
    <!-- KPIs -->
    <section class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">Valor Total Médio</div>
        <div class="kpi-value" id="kpi-total-medio">R$ 0,00</div>
        <div class="kpi-sub" id="kpi-delta-medio">Sem comparativo anterior</div>
      </div>
      <div class="kpi-card kpi-green">
        <div class="kpi-label">Valor Total Mínimo / Liquidez</div>
        <div class="kpi-value" id="kpi-total-minimo">R$ 0,00</div>
        <div class="kpi-sub" id="kpi-spread">Spread vs. Médio: -</div>
      </div>
      <div class="kpi-card kpi-gold">
        <div class="kpi-label">Cartas Físicas / Únicas</div>
        <div class="kpi-value" id="kpi-cartas">0 / 0</div>
        <div class="kpi-sub" id="kpi-cartas-sub">Unidades totais / SKUs únicos</div>
      </div>
      <div class="kpi-card kpi-red">
        <div class="kpi-label">Taxa de Cobertura de Preço</div>
        <div class="kpi-value" id="kpi-cobertura">0,0%</div>
        <div class="kpi-sub" id="kpi-cobertura-sub">0 OK • 0 Fallback • 0 Sem Estoque</div>
      </div>
    </section>

    <!-- Filtros -->
    <section class="filter-panel">
      <div class="filter-header">
        <div class="filter-title">Filtros Interativos em Tempo Real</div>
        <div style="display:flex; gap:10px; align-items:center;">
          <span id="filter-count" style="font-size:0.82rem; color:var(--muted);">0 cartas exibidas</span>
          <button class="btn" id="btn-clear-filters" type="button">Limpar Filtros</button>
        </div>
      </div>
      <div class="filter-grid">
        <div class="filter-group">
          <label for="filter-search">Buscar (Nome ou Número)</label>
          <input id="filter-search" class="input-text" type="text" placeholder="Ex: Charizard, 006/165..." />
        </div>
        <div class="filter-group">
          <label>Coleção (set_name)</label>
          <div class="ms-wrap" id="ms-set"></div>
        </div>
        <div class="filter-group">
          <label>Raridade</label>
          <div class="ms-wrap" id="ms-rarity"></div>
        </div>
        <div class="filter-group">
          <label>Variante</label>
          <div class="ms-wrap" id="ms-variant"></div>
        </div>
        <div class="filter-group">
          <label>Faixa de Valor</label>
          <div class="ms-wrap" id="ms-tier"></div>
        </div>
        <div class="filter-group">
          <label>Status da Coleta</label>
          <div class="ms-wrap" id="ms-status"></div>
        </div>
      </div>
    </section>

    <!-- Evolução + Top Movers -->
    <section class="grid-2">
      <div class="card">
        <div class="card-header">
          <h2 class="card-title">Evolução Patrimonial (Médio vs. Mínimo)</h2>
          <div class="tab-group" id="period-tabs">
            <button class="btn" data-days="7" type="button">7d</button>
            <button class="btn" data-days="30" type="button">30d</button>
            <button class="btn" data-days="90" type="button">90d</button>
            <button class="btn active" data-days="all" type="button">Tudo</button>
          </div>
        </div>
        <div class="chart-box">
          <canvas id="chart-timeline"></canvas>
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <h2 class="card-title">Top Movers (vs. Coleta Anterior)</h2>
          <div class="tab-group" id="mover-tabs">
            <button class="btn active" data-mover="gainers" type="button">Maiores Altas</button>
            <button class="btn" data-mover="losers" type="button">Maiores Quedas</button>
          </div>
        </div>
        <div id="movers-container"></div>
      </div>
    </section>

    <!-- Composição Estrutural -->
    <section class="card card-full">
      <div class="card-header">
        <h2 class="card-title">Valor Médio por Coleção (Top 15 sets filtrados)</h2>
      </div>
      <div class="chart-box-tall">
        <canvas id="chart-sets"></canvas>
      </div>
    </section>

    <section class="card card-full">
      <div class="grid-equal" style="margin-bottom:0;">
        <div>
          <div class="card-header">
            <h2 class="card-title">Faixa de Valor — Valor Total Médio (R$)</h2>
          </div>
          <div class="chart-box" style="height:230px;">
            <canvas id="chart-tiers"></canvas>
          </div>
        </div>
        <div>
          <div class="card-header">
            <h2 class="card-title">Faixa de Valor — Quantidade de Cartas</h2>
          </div>
          <div class="chart-box" style="height:230px;">
            <canvas id="chart-tiers-qty"></canvas>
          </div>
        </div>
      </div>
      <div class="tier-list" id="tier-summary"></div>
    </section>

    <section class="grid-equal">
      <div class="card">
        <div class="card-header">
          <h2 class="card-title">Distribuição por Raridade</h2>
        </div>
        <div class="chart-box">
          <canvas id="chart-rarity"></canvas>
        </div>
      </div>
      <div class="card">
        <div class="card-header">
          <h2 class="card-title">Distribuição por Variante</h2>
        </div>
        <div class="chart-box">
          <canvas id="chart-variant"></canvas>
        </div>
      </div>
    </section>

    <!-- Tabela Exploratória -->
    <section class="card">
      <div class="card-header">
        <h2 class="card-title">Tabela Exploratória e Auditoria</h2>
        <div style="display:flex; gap:8px; align-items:center;">
          <label for="page-size" style="font-size:0.8rem; color:var(--muted);">Linhas:</label>
          <select id="page-size" class="input-text" style="width:auto; padding:5px 8px;">
            <option value="25">25</option>
            <option value="50" selected>50</option>
            <option value="100">100</option>
            <option value="250">250</option>
          </select>
        </div>
      </div>
      <div class="table-wrap">
        <table id="cards-table">
          <thead>
            <tr>
              <th class="sortable" data-key="nome">Carta</th>
              <th class="sortable" data-key="set_name">Coleção</th>
              <th class="sortable" data-key="numero">Número</th>
              <th class="sortable" data-key="variante_liga">Variante</th>
              <th class="sortable" data-key="raridade">Raridade</th>
              <th class="sortable num" data-key="quantidade_possuida">Qtd</th>
              <th class="sortable num" data-key="preco_unitario_medio">Unit. Médio</th>
              <th class="sortable num" data-key="preco_unitario_minimo">Unit. Mínimo</th>
              <th class="sortable num" data-key="valor_total_medio">Total Médio</th>
              <th class="sortable num" data-key="valor_total_minimo">Total Mínimo</th>
              <th class="sortable" data-key="faixa_valor">Faixa</th>
              <th class="sortable" data-key="status_coleta">Status</th>
            </tr>
          </thead>
          <tbody id="cards-tbody"></tbody>
        </table>
      </div>
      <div class="pagination">
        <div id="page-info">Página 1 de 1</div>
        <div style="display:flex; gap:8px;">
          <button class="btn" id="btn-prev-page" type="button">Anterior</button>
          <button class="btn" id="btn-next-page" type="button">Próxima</button>
        </div>
      </div>
    </section>
    </div>

    <div id="page-ranking" style="display:none;"></div>
  </div>

  <div id="svg-tooltip" class="svg-tooltip"></div>

  <script id="dashboard-data" type="application/json">__DASHBOARD_DATA_JSON__</script>
  <script>
    const DATA = JSON.parse(document.getElementById("dashboard-data").textContent);

    const fmtBRL = (v) => new Intl.NumberFormat("pt-BR", { style: "currency", currency: "BRL" }).format(Number(v || 0));
    const fmtInt = (v) => new Intl.NumberFormat("pt-BR").format(Number(v || 0));
    const fmtPct = (v) => `${Number(v || 0).toFixed(2).replace(".", ",")}%`;

    const TIER_ORDER = ["< R$ 2", "R$ 2 - R$ 20", "R$ 20 - R$ 100", "> R$ 100"];
    const PALETTE = ["#0284c7", "#e11d48", "#eab308", "#16a34a", "#6366f1", "#0d9488", "#f97316", "#8b5cf6"];

    const state = {
      search: "",
      sets: new Set(),
      rarities: new Set(),
      variants: new Set(),
      tiers: new Set(),
      statuses: new Set(),
      periodDays: "all",
      moverTab: "gainers",
      sortKey: "valor_total_medio",
      sortDir: "desc",
      page: 1,
      pageSize: 50,
    };

    const charts = {};

    function escapeHtml(str) {
      return String(str ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }

    function createMultiSelect(containerId, labelAll, options, targetSet, onChange) {
      const wrap = document.getElementById(containerId);
      wrap.innerHTML = "";

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "ms-btn";
      const btnText = document.createElement("span");
      btn.appendChild(btnText);
      btn.insertAdjacentHTML("beforeend", "<small>▾</small>");

      const menu = document.createElement("div");
      menu.className = "ms-menu";

      const updateLabel = () => {
        if (targetSet.size === 0) btnText.textContent = labelAll;
        else if (targetSet.size === 1) btnText.textContent = [...targetSet][0];
        else btnText.textContent = `${targetSet.size} selecionados`;
      };

      options.forEach((opt) => {
        const row = document.createElement("label");
        row.className = "ms-option";
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.value = opt;
        cb.checked = targetSet.has(opt);
        cb.addEventListener("change", () => {
          if (cb.checked) targetSet.add(opt);
          else targetSet.delete(opt);
          updateLabel();
          onChange();
        });
        const span = document.createElement("span");
        span.textContent = opt;
        row.appendChild(cb);
        row.appendChild(span);
        menu.appendChild(row);
      });

      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        document.querySelectorAll(".ms-wrap.open").forEach((el) => {
          if (el !== wrap) el.classList.remove("open");
        });
        wrap.classList.toggle("open");
      });

      wrap.appendChild(btn);
      wrap.appendChild(menu);
      updateLabel();
    }

    document.addEventListener("click", (e) => {
      if (!e.target.closest(".ms-wrap")) {
        document.querySelectorAll(".ms-wrap.open").forEach((el) => el.classList.remove("open"));
      }
    });

    function getFilteredCards() {
      const q = state.search.trim().toLowerCase();
      return (DATA.cards || []).filter((c) => {
        if (q) {
          const hay = `${c.nome} ${c.numero} ${c.set_code}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        if (state.sets.size && !state.sets.has(c.set_name)) return false;
        if (state.rarities.size && !state.rarities.has(c.raridade)) return false;
        if (state.variants.size && !state.variants.has(c.variante_liga)) return false;
        if (state.tiers.size && !state.tiers.has(c.faixa_valor)) return false;
        if (state.statuses.size && !state.statuses.has(c.status_coleta)) return false;
        return true;
      });
    }

    function hasActiveFilters() {
      return (
        state.search.trim() !== "" ||
        state.sets.size > 0 ||
        state.rarities.size > 0 ||
        state.variants.size > 0 ||
        state.tiers.size > 0 ||
        state.statuses.size > 0
      );
    }

    function updateKPIs(filtered) {
      let totalMed = 0, totalMin = 0, totalUnidades = 0;
      let okCount = 0, fbCount = 0, semEstCount = 0;

      if (filtered.length > 0) {
        filtered.forEach((c) => {
          totalMed += Number(c.valor_total_medio || 0);
          totalMin += Number(c.valor_total_minimo || 0);
          totalUnidades += Number(c.quantidade_possuida || 0);
          if (c.status_coleta === "SEM_ESTOQUE") semEstCount++;
          else if (c.status_coleta === "FALLBACK_NORMAL") fbCount++;
          else okCount++;
        });
      } else if (!hasActiveFilters() && DATA.timeline && DATA.timeline.length > 0) {
        // Fallback caso só o CSV consolidado esteja disponível
        const last = DATA.timeline[DATA.timeline.length - 1];
        totalMed = last.valor_total_medio;
        totalMin = last.valor_total_minimo;
        totalUnidades = last.qtd_unidades;
      }

      const unicas = filtered.length || (hasActiveFilters() ? 0 : (DATA.timeline?.at(-1)?.qtd_unicas || 0));
      const cobertura = unicas > 0 ? ((unicas - semEstCount) / unicas) * 100 : (DATA.timeline?.at(-1)?.cobertura_pct || 0);

      document.getElementById("kpi-total-medio").textContent = fmtBRL(totalMed);
      document.getElementById("kpi-total-minimo").textContent = fmtBRL(totalMin);
      document.getElementById("kpi-cartas").textContent = `${fmtInt(totalUnidades)} / ${fmtInt(unicas)}`;
      document.getElementById("kpi-cobertura").textContent = fmtPct(cobertura);
      document.getElementById("kpi-cobertura-sub").textContent =
        `${fmtInt(okCount)} OK • ${fmtInt(fbCount)} Fallback • ${fmtInt(semEstCount)} Sem Estoque`;

      const spread = totalMed - totalMin;
      const spreadPct = totalMed > 0 ? (spread / totalMed) * 100 : 0;
      document.getElementById("kpi-spread").textContent =
        `Spread vs. Médio: ${fmtBRL(spread)} (${fmtPct(spreadPct)})`;

      const deltaEl = document.getElementById("kpi-delta-medio");
      if (!hasActiveFilters() && DATA.prev_snapshot_summary) {
        const prevMed = Number(DATA.prev_snapshot_summary.valor_total_medio || 0);
        const diff = totalMed - prevMed;
        const pct = prevMed > 0 ? (diff / prevMed) * 100 : 0;
        const cls = diff >= 0 ? "delta-pos" : "delta-neg";
        const sign = diff >= 0 ? "+" : "";
        deltaEl.innerHTML = `<span class="${cls}">${sign}${fmtBRL(diff)} (${sign}${fmtPct(pct)})</span> vs. ${escapeHtml(DATA.prev_snapshot_summary.data_coleta)}`;
      } else if (hasActiveFilters()) {
        deltaEl.textContent = "Recalculado com filtros ativos";
      } else {
        deltaEl.textContent = "Sem snapshot anterior para comparação";
      }
    }

    function upsertChart(id, config) {
      if (charts[id]) charts[id].destroy();
      const ctx = document.getElementById(id).getContext("2d");
      charts[id] = new Chart(ctx, config);
    }

    function renderTimelineChart() {
      let rows = DATA.timeline || [];
      if (state.periodDays !== "all" && rows.length > 0) {
        const days = Number(state.periodDays);
        const lastDate = new Date(rows[rows.length - 1].data_coleta + "T00:00:00");
        const cutoff = new Date(lastDate.getTime() - days * 86400000);
        rows = rows.filter((r) => new Date(r.data_coleta + "T00:00:00") >= cutoff);
      }

      upsertChart("chart-timeline", {
        type: "line",
        data: {
          labels: rows.map((r) => r.data_coleta),
          datasets: [
            {
              label: "Valor Total Médio (R$)",
              data: rows.map((r) => r.valor_total_medio),
              borderColor: "#0284c7",
              backgroundColor: "rgba(2, 132, 199, 0.12)",
              fill: true,
              tension: 0.25,
              pointRadius: 4,
            },
            {
              label: "Valor Total Mínimo (R$)",
              data: rows.map((r) => r.valor_total_minimo),
              borderColor: "#16a34a",
              backgroundColor: "rgba(22, 163, 74, 0.08)",
              fill: false,
              tension: 0.25,
              pointRadius: 4,
            },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: { labels: { color: "#334155" } },
            tooltip: { callbacks: { label: (ctx) => `${ctx.dataset.label}: ${fmtBRL(ctx.parsed.y)}` } },
          },
          scales: {
            x: { ticks: { color: "#64748b" }, grid: { color: "rgba(15, 23, 42, 0.07)" } },
            y: {
              ticks: { color: "#64748b", callback: (v) => fmtBRL(v) },
              grid: { color: "rgba(15, 23, 42, 0.07)" },
            },
          },
        },
      });
    }

    function renderCompositionCharts(filtered) {
      // 1. Por Coleção (Top 15)
      const bySet = {};
      filtered.forEach((c) => {
        bySet[c.set_name] = (bySet[c.set_name] || 0) + Number(c.valor_total_medio || 0);
      });
      const topSets = Object.entries(bySet).sort((a, b) => b[1] - a[1]).slice(0, 15);

      upsertChart("chart-sets", {
        type: "bar",
        data: {
          labels: topSets.map((x) => x[0]),
          datasets: [{
            label: "Valor Total Médio (R$)",
            data: topSets.map((x) => Number(x[1].toFixed(2))),
            backgroundColor: "#0284c7",
            borderRadius: 6,
          }],
        },
        options: {
          indexAxis: "y",
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: { display: false },
            tooltip: { callbacks: { label: (ctx) => fmtBRL(ctx.parsed.x) } },
          },
          scales: {
            x: { ticks: { color: "#64748b", callback: (v) => fmtBRL(v) }, grid: { color: "rgba(15, 23, 42, 0.07)" } },
            y: { ticks: { color: "#334155" }, grid: { display: false } },
          },
        },
      });

      // 2. Por Faixa de Valor (Valor R$ + Quantidade de Cartas)
      const byTier = {};
      TIER_ORDER.forEach((t) => { byTier[t] = { val: 0, skus: 0, units: 0 }; });
      filtered.forEach((c) => {
        const k = byTier[c.faixa_valor] ? c.faixa_valor : TIER_ORDER[0];
        byTier[k].val += Number(c.valor_total_medio || 0);
        byTier[k].skus += 1;
        byTier[k].units += Number(c.quantidade_possuida || 0);
      });

      const totalTierVal = TIER_ORDER.reduce((acc, t) => acc + byTier[t].val, 0);
      const totalTierUnits = TIER_ORDER.reduce((acc, t) => acc + byTier[t].units, 0);
      const totalTierSkus = TIER_ORDER.reduce((acc, t) => acc + byTier[t].skus, 0);

      upsertChart("chart-tiers", {
        type: "bar",
        data: {
          labels: TIER_ORDER,
          datasets: [{
            label: "Valor Médio (R$)",
            data: TIER_ORDER.map((t) => Number(byTier[t].val.toFixed(2))),
            backgroundColor: ["#94a3b8", "#0284c7", "#eab308", "#e11d48"],
            borderRadius: 6,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: { display: false },
            tooltip: {
              callbacks: {
                label: (ctx) => {
                  const val = Number(ctx.parsed.y || 0);
                  const pct = totalTierVal > 0 ? (val / totalTierVal) * 100 : 0;
                  return `${fmtBRL(val)} (${fmtPct(pct)} do total)`;
                },
              },
            },
          },
          scales: {
            x: { ticks: { color: "#334155" }, grid: { display: false } },
            y: { ticks: { color: "#64748b", callback: (v) => fmtBRL(v) }, grid: { color: "rgba(15, 23, 42, 0.07)" } },
          },
        },
      });

      upsertChart("chart-tiers-qty", {
        type: "bar",
        data: {
          labels: TIER_ORDER,
          datasets: [
            {
              label: "Cartas Físicas (Unidades)",
              data: TIER_ORDER.map((t) => byTier[t].units),
              backgroundColor: "#0284c7",
              borderRadius: 6,
            },
            {
              label: "Cartas Únicas (SKUs)",
              data: TIER_ORDER.map((t) => byTier[t].skus),
              backgroundColor: "#eab308",
              borderRadius: 6,
            },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: { labels: { color: "#334155", boxWidth: 12 } },
            tooltip: {
              callbacks: {
                label: (ctx) => {
                  const qty = Number(ctx.parsed.y || 0);
                  const denom = ctx.datasetIndex === 0 ? totalTierUnits : totalTierSkus;
                  const pct = denom > 0 ? (qty / denom) * 100 : 0;
                  return `${ctx.dataset.label}: ${fmtInt(qty)} (${fmtPct(pct)} do total)`;
                },
              },
            },
          },
          scales: {
            x: { ticks: { color: "#334155" }, grid: { display: false } },
            y: { ticks: { color: "#64748b", callback: (v) => fmtInt(v) }, grid: { color: "rgba(15, 23, 42, 0.07)" } },
          },
        },
      });

      document.getElementById("tier-summary").innerHTML = TIER_ORDER.map((t) => `
        <div class="tier-item">
          <span style="color:var(--muted);">${escapeHtml(t)} • ${fmtInt(byTier[t].units)} unid. (${fmtInt(byTier[t].skus)} SKUs)</span>
          <strong>${fmtBRL(byTier[t].val)}</strong>
        </div>
      `).join("");

      // 3. Por Raridade
      const byRarity = {};
      filtered.forEach((c) => {
        byRarity[c.raridade] = (byRarity[c.raridade] || 0) + Number(c.valor_total_medio || 0);
      });
      const rarEntries = Object.entries(byRarity).sort((a, b) => b[1] - a[1]);

      upsertChart("chart-rarity", {
        type: "doughnut",
        data: {
          labels: rarEntries.map((x) => x[0]),
          datasets: [{
            data: rarEntries.map((x) => Number(x[1].toFixed(2))),
            backgroundColor: rarEntries.map((_, i) => PALETTE[i % PALETTE.length]),
            borderColor: "#ffffff",
            borderWidth: 2,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: { position: "right", labels: { color: "#334155", boxWidth: 12 } },
            tooltip: { callbacks: { label: (ctx) => `${ctx.label}: ${fmtBRL(ctx.parsed)}` } },
          },
        },
      });

      // 4. Por Variante
      const byVar = {};
      filtered.forEach((c) => {
        byVar[c.variante_liga] = (byVar[c.variante_liga] || 0) + Number(c.valor_total_medio || 0);
      });
      const varEntries = Object.entries(byVar).sort((a, b) => b[1] - a[1]);

      upsertChart("chart-variant", {
        type: "doughnut",
        data: {
          labels: varEntries.map((x) => x[0]),
          datasets: [{
            data: varEntries.map((x) => Number(x[1].toFixed(2))),
            backgroundColor: varEntries.map((_, i) => PALETTE[(i + 2) % PALETTE.length]),
            borderColor: "#ffffff",
            borderWidth: 2,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: { position: "right", labels: { color: "#334155", boxWidth: 12 } },
            tooltip: { callbacks: { label: (ctx) => `${ctx.label}: ${fmtBRL(ctx.parsed)}` } },
          },
        },
      });
    }

    function renderMovers() {
      const container = document.getElementById("movers-container");
      const list = (DATA.movers && DATA.movers[state.moverTab]) || [];
      if (!DATA.prev_date) {
        container.innerHTML = `<div class="empty-msg">São necessárias pelo menos 2 datas de coleta para calcular Top Movers.</div>`;
        return;
      }
      if (list.length === 0) {
        container.innerHTML = `<div class="empty-msg">Nenhuma variação registrada nesta categoria entre ${escapeHtml(DATA.prev_date)} e ${escapeHtml(DATA.latest_date)}.</div>`;
        return;
      }

      const rowsHtml = list.slice(0, 8).map((m) => {
        const cls = m.delta_brl >= 0 ? "delta-pos" : "delta-neg";
        const sign = m.delta_brl >= 0 ? "+" : "";
        return `
          <tr>
            <td><strong>${escapeHtml(m.nome)}</strong><br><small style="color:var(--muted);">${escapeHtml(m.set_code)} #${escapeHtml(m.numero)} (${escapeHtml(m.variante_liga)})</small></td>
            <td class="num">${fmtBRL(m.preco_unitario_medio_prev)} → ${fmtBRL(m.preco_unitario_medio_curr)}</td>
            <td class="num ${cls}">${sign}${fmtBRL(m.delta_brl)}<br><small>${sign}${fmtPct(m.delta_pct)}</small></td>
          </tr>
        `;
      }).join("");

      container.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>Carta</th><th class="num">Unit. Médio</th><th class="num">Variação Total</th></tr>
            </thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>
      `;
    }

    function renderTable(filtered) {
      const sorted = [...filtered].sort((a, b) => {
        const va = a[state.sortKey];
        const vb = b[state.sortKey];
        let cmp = 0;
        if (typeof va === "number" || typeof vb === "number") {
          cmp = Number(va || 0) - Number(vb || 0);
        } else {
          cmp = String(va ?? "").localeCompare(String(vb ?? ""), "pt-BR", { numeric: true });
        }
        return state.sortDir === "asc" ? cmp : -cmp;
      });

      const totalPages = Math.max(1, Math.ceil(sorted.length / state.pageSize));
      if (state.page > totalPages) state.page = totalPages;
      const start = (state.page - 1) * state.pageSize;
      const slice = sorted.slice(start, start + state.pageSize);

      const tbody = document.getElementById("cards-tbody");
      if (slice.length === 0) {
        tbody.innerHTML = `<tr><td colspan="12" class="empty-msg">Nenhuma carta encontrada para os filtros atuais.</td></tr>`;
      } else {
        tbody.innerHTML = slice.map((c) => {
          const rowCls = c.status_coleta === "SEM_ESTOQUE" ? "row-err" : (c.status_coleta === "FALLBACK_NORMAL" ? "row-warn" : "");
          const badgeCls = c.status_coleta === "SEM_ESTOQUE" ? "badge-err" : (c.status_coleta === "FALLBACK_NORMAL" ? "badge-warn" : "badge-ok");
          return `
            <tr class="${rowCls}">
              <td><strong>${escapeHtml(c.nome)}</strong></td>
              <td>${escapeHtml(c.set_name)}</td>
              <td>${escapeHtml(c.numero)}</td>
              <td>${escapeHtml(c.variante_liga)}</td>
              <td>${escapeHtml(c.raridade)}</td>
              <td class="num">${fmtInt(c.quantidade_possuida)}</td>
              <td class="num">${fmtBRL(c.preco_unitario_medio)}</td>
              <td class="num">${fmtBRL(c.preco_unitario_minimo)}</td>
              <td class="num"><strong>${fmtBRL(c.valor_total_medio)}</strong></td>
              <td class="num">${fmtBRL(c.valor_total_minimo)}</td>
              <td>${escapeHtml(c.faixa_valor)}</td>
              <td><span class="badge ${badgeCls}">${escapeHtml(c.status_coleta)}</span></td>
            </tr>
          `;
        }).join("");
      }

      document.getElementById("filter-count").textContent = `${fmtInt(filtered.length)} cartas exibidas`;
      document.getElementById("page-info").textContent = `Página ${state.page} de ${totalPages} (${fmtInt(sorted.length)} registros)`;
      document.getElementById("btn-prev-page").disabled = state.page <= 1;
      document.getElementById("btn-next-page").disabled = state.page >= totalPages;
    }

    function refreshAll() {
      const filtered = getFilteredCards();
      updateKPIs(filtered);
      renderCompositionCharts(filtered);
      renderTable(filtered);
    }

    function init() {
      document.getElementById("meta-generated").textContent = DATA.generated_at || "-";
      document.getElementById("meta-latest-date").textContent = DATA.latest_date || "N/A";
      if (DATA.prev_date) {
        document.getElementById("meta-prev-wrap").style.display = "inline";
        document.getElementById("meta-prev-date").textContent = DATA.prev_date;
      }

      const statusBadge = document.getElementById("status-badge");
      if (!DATA.has_data) {
        statusBadge.className = "badge badge-warn";
        statusBadge.textContent = "Coleta em andamento (sem dados)";
        document.getElementById("no-data-banner").style.display = "block";
        const avisos = DATA.meta?.avisos || [];
        if (avisos.length > 0) {
          document.getElementById("no-data-detail").textContent = avisos.join(" | ");
        }
      } else {
        statusBadge.className = "badge badge-ok";
        statusBadge.textContent = `${fmtInt((DATA.cards || []).length)} cartas carregadas`;
      }

      const uniqSorted = (key) => [...new Set((DATA.cards || []).map((c) => c[key]).filter(Boolean))].sort((a, b) => a.localeCompare(b, "pt-BR"));
      const onFilterChange = () => { state.page = 1; refreshAll(); };

      createMultiSelect("ms-set", "Todas as Coleções", uniqSorted("set_name"), state.sets, onFilterChange);
      createMultiSelect("ms-rarity", "Todas as Raridades", uniqSorted("raridade"), state.rarities, onFilterChange);
      createMultiSelect("ms-variant", "Todas as Variantes", uniqSorted("variante_liga"), state.variants, onFilterChange);
      createMultiSelect("ms-tier", "Todas as Faixas", TIER_ORDER, state.tiers, onFilterChange);
      createMultiSelect("ms-status", "Todos os Status", ["OK", "FALLBACK_NORMAL", "SEM_ESTOQUE"], state.statuses, onFilterChange);

      document.getElementById("filter-search").addEventListener("input", (e) => {
        state.search = e.target.value;
        onFilterChange();
      });

      document.getElementById("btn-clear-filters").addEventListener("click", () => {
        state.search = "";
        document.getElementById("filter-search").value = "";
        state.sets.clear();
        state.rarities.clear();
        state.variants.clear();
        state.tiers.clear();
        state.statuses.clear();
        createMultiSelect("ms-set", "Todas as Coleções", uniqSorted("set_name"), state.sets, onFilterChange);
        createMultiSelect("ms-rarity", "Todas as Raridades", uniqSorted("raridade"), state.rarities, onFilterChange);
        createMultiSelect("ms-variant", "Todas as Variantes", uniqSorted("variante_liga"), state.variants, onFilterChange);
        createMultiSelect("ms-tier", "Todas as Faixas", TIER_ORDER, state.tiers, onFilterChange);
        createMultiSelect("ms-status", "Todos os Status", ["OK", "FALLBACK_NORMAL", "SEM_ESTOQUE"], state.statuses, onFilterChange);
        onFilterChange();
      });

      document.querySelectorAll("#period-tabs button").forEach((btn) => {
        btn.addEventListener("click", () => {
          document.querySelectorAll("#period-tabs button").forEach((b) => b.classList.remove("active"));
          btn.classList.add("active");
          state.periodDays = btn.dataset.days;
          renderTimelineChart();
        });
      });

      document.querySelectorAll("#mover-tabs button").forEach((btn) => {
        btn.addEventListener("click", () => {
          document.querySelectorAll("#mover-tabs button").forEach((b) => b.classList.remove("active"));
          btn.classList.add("active");
          state.moverTab = btn.dataset.mover;
          renderMovers();
        });
      });

      document.querySelectorAll("#cards-table th.sortable").forEach((th) => {
        th.addEventListener("click", () => {
          const key = th.dataset.key;
          if (state.sortKey === key) state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
          else { state.sortKey = key; state.sortDir = "desc"; }
          renderTable(getFilteredCards());
        });
      });

      document.getElementById("page-size").addEventListener("change", (e) => {
        state.pageSize = Number(e.target.value);
        state.page = 1;
        renderTable(getFilteredCards());
      });
      document.getElementById("btn-prev-page").addEventListener("click", () => {
        if (state.page > 1) { state.page--; renderTable(getFilteredCards()); }
      });
      document.getElementById("btn-next-page").addEventListener("click", () => {
        state.page++; renderTable(getFilteredCards());
      });

      renderTimelineChart();
      renderMovers();
      refreshAll();
      initPageTabs();
    }

    const escHtml = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

    const RANKING_ICONS = {
      trophy: `<svg class="kpi-icon" style="color:var(--gold);" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M8 21h8m-4-4v4m-5-9a5 5 0 0010 0V4H7v8zm-2-6H3a1 1 0 00-1 1v2a3 3 0 003 3h2m12-6h2a1 1 0 011 1v2a3 3 0 01-3 3h-2"/></svg>`,
      wallet: `<svg class="kpi-icon" style="color:var(--accent);" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M3 7a2 2 0 012-2h14a2 2 0 012 2v10a2 2 0 01-2 2H5a2 2 0 01-2-2V7zm13 5h5"/></svg>`,
      pie: `<svg class="kpi-icon" style="color:var(--green);" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M11 3.055A9.001 9.001 0 1020.945 13H11V3.055z"/><path stroke-linecap="round" stroke-linejoin="round" d="M20.488 9H15V3.512A9.025 9.025 0 0120.488 9z"/></svg>`,
      alert: `<svg class="kpi-icon" style="color:var(--poke-red);" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M12 9v2m0 4h.01M10.29 3.86l-7.5 13A1 1 0 003.65 18.5h16.7a1 1 0 00.86-1.5l-7.5-13a1 1 0 00-1.72 0z"/></svg>`,
    };

    const fmtBRLShort = (v) => v >= 1000 ? `R$ ${(v / 1000).toFixed(1).replace(".", ",")}k` : fmtBRL(v);
    const fmtPct1 = (v) => `${Number(v || 0).toFixed(1).replace(".", ",")}%`;

    function bindSvgTooltips(root) {
      const tt = document.getElementById("svg-tooltip");
      if (!tt) return;
      root.querySelectorAll("[data-tip]").forEach((el) => {
        el.addEventListener("mousemove", (e) => {
          tt.innerHTML = el.getAttribute("data-tip");
          tt.style.display = "block";
          const x = Math.min(window.innerWidth - tt.offsetWidth - 12, e.clientX + 14);
          const y = Math.min(window.innerHeight - tt.offsetHeight - 12, e.clientY + 14);
          tt.style.left = `${x}px`;
          tt.style.top = `${y}px`;
        });
        el.addEventListener("mouseleave", () => {
          tt.style.display = "none";
        });
      });
    }

    function renderRankingPage() {
      const container = document.getElementById("page-ranking");
      const list = DATA.ranking_edicoes || [];
      if (list.length === 0) {
        container.innerHTML = `<section class="card"><div class="empty-msg">Nenhum dado de ranking de edições disponível (verifique os CSVs em data/edicoes).</div></section>`;
        return;
      }

      const totPossuidas = list.reduce((s, d) => s + Number(d.qtd_possuidas || 0), 0);
      const totFaltantes = list.reduce((s, d) => s + Number(d.qtd_faltantes || 0), 0);
      const totCartas = totPossuidas + totFaltantes;
      const totPctComp = totCartas > 0 ? (totPossuidas / totCartas) * 100 : 0;
      const totCustoMed = list.reduce((s, d) => s + Number(d.custo_medio_completar || 0), 0);
      const totCustoMin = list.reduce((s, d) => s + Number(d.custo_minimo_completar || 0), 0);
      const totSemEst = list.reduce((s, d) => s + Number(d.qtd_sem_estoque || 0), 0);
      const semEstSets = list.filter((d) => d.qtd_sem_estoque > 0).map((d) => `${d.set_code} (${d.qtd_sem_estoque})`);
      const top1 = list[0];

      const rawMax = Math.max(...list.map((d) => Number(d.custo_medio_completar || 0)), 1000);
      const maxCost = Math.ceil(rawMax / 5000) * 5000;
      const yStep = Math.max(1000, Math.round(maxCost / 5));
      const yTicks = [];
      for (let v = 0; v <= maxCost; v += yStep) yTicks.push(v);

      // Scatter / Bubble Chart (Matriz de Oportunidade)
      const W = 640, H = 340, padL = 64, padR = 24, padT = 22, padB = 42;
      const plotW = W - padL - padR, plotH = H - padT - padB;
      const xScale = (pctFalta) => padL + (Math.min(100, Math.max(0, pctFalta)) / 100) * plotW;
      const yScale = (cost) => padT + plotH - (Math.min(maxCost, Math.max(0, cost)) / maxCost) * plotH;
      const qCost = Math.min(6000, maxCost * 0.4);

      const scatterDots = list.map((d) => {
        const cx = xScale(d.pct_faltante);
        const cy = yScale(d.custo_medio_completar);
        const r = Math.max(6, Math.min(20, Math.sqrt(d.qtd_faltantes || 1) * 1.15));
        const fill = d.rank <= 3 ? "#16a34a" : (d.qtd_sem_estoque > 0 ? "#e11d48" : (d.custo_medio_completar <= 9000 ? "#0284c7" : "#6366f1"));
        const tip = `<strong>#${d.rank} ${escHtml(d.edicao)}</strong><br>Falta: <b>${fmtPct1(d.pct_faltante)}</b> (${fmtInt(d.qtd_faltantes)} cartas)<br>Custo Médio: <b>${fmtBRL(d.custo_medio_completar)}</b><br>Custo Mínimo: ${fmtBRL(d.custo_minimo_completar)}`;
        return `<g style="cursor:pointer;" data-tip="${escHtml(tip)}">
          <circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="${r.toFixed(1)}" fill="${fill}" fill-opacity="0.22" stroke="${fill}" stroke-width="2"/>
          <text x="${cx.toFixed(1)}" y="${(cy + 4).toFixed(1)}" text-anchor="middle" font-size="12" font-weight="700" fill="#0f172a">${escHtml(d.set_code)}</text>
        </g>`;
      }).join("");

      const scatterSvg = `<svg viewBox="0 0 ${W} ${H}">
        <rect x="${padL}" y="${yScale(qCost)}" width="${xScale(35) - padL}" height="${yScale(0) - yScale(qCost)}" fill="#dcfce7" fill-opacity="0.35"/>
        <text x="${padL + 8}" y="${yScale(qCost) + 16}" font-size="12" font-weight="600" fill="#15803d">Alvo Rápido (Falta &lt;35% e &lt;${fmtBRLShort(qCost)})</text>
        <line x1="${xScale(35)}" y1="${padT}" x2="${xScale(35)}" y2="${padT + plotH}" stroke="#cbd5e1" stroke-dasharray="4 4"/>
        <line x1="${padL}" y1="${yScale(qCost)}" x2="${padL + plotW}" y2="${yScale(qCost)}" stroke="#cbd5e1" stroke-dasharray="4 4"/>
        ${yTicks.map((v) => `
          <line x1="${padL}" y1="${yScale(v)}" x2="${padL + plotW}" y2="${yScale(v)}" stroke="#e2e8f0"/>
          <text x="${padL - 8}" y="${yScale(v) + 4}" text-anchor="end" font-size="12" fill="#64748b">${fmtBRLShort(v)}</text>
        `).join("")}
        ${[0, 25, 50, 75, 100].map((v) => `
          <text x="${xScale(v)}" y="${H - 18}" text-anchor="middle" font-size="12" fill="#64748b">${v}%</text>
        `).join("")}
        <text x="${padL + plotW / 2}" y="${H - 2}" text-anchor="middle" font-size="12" font-weight="600" fill="#475569">% Falta para Completar (tamanho da bolha = qtd. faltantes)</text>
        ${scatterDots}
      </svg>`;

      // Dumbbell / Range Chart (Amplitude Mínimo vs Médio)
      const dW = 600, dH = Math.max(300, list.length * 24 + 42), dL = 78, dR = 78, dT = 16, dB = 26;
      const dPlotW = dW - dL - dR;
      const rowH = (dH - dT - dB) / list.length;
      const dx = (v) => dL + (Math.min(maxCost, Math.max(0, v)) / maxCost) * dPlotW;

      const dumbbellRows = list.map((d, i) => {
        const y = dT + i * rowH + rowH / 2;
        const x1 = dx(d.custo_minimo_completar);
        const x2 = dx(d.custo_medio_completar);
        const spreadPct = d.custo_medio_completar > 0 ? ((d.custo_medio_completar - d.custo_minimo_completar) / d.custo_medio_completar) * 100 : 0;
        const tip = `<strong>#${d.rank} ${escHtml(d.edicao)}</strong><br>Mínimo: <b>${fmtBRL(d.custo_minimo_completar)}</b><br>Médio: <b>${fmtBRL(d.custo_medio_completar)}</b><br>Economia potencial: ${fmtPct1(spreadPct)}`;
        return `<g style="cursor:pointer;" data-tip="${escHtml(tip)}">
          <line x1="${dL}" y1="${y}" x2="${dL + dPlotW}" y2="${y}" stroke="#f1f5f9" stroke-width="1"/>
          <text x="${dL - 8}" y="${y + 4}" text-anchor="end" font-size="12" font-weight="600" fill="#0f172a">#${d.rank} ${escHtml(d.set_code)}</text>
          <line x1="${x1}" y1="${y}" x2="${x2}" y2="${y}" stroke="#94a3b8" stroke-width="3" stroke-linecap="round"/>
          <circle cx="${x1}" cy="${y}" r="4.5" fill="#16a34a"/>
          <circle cx="${x2}" cy="${y}" r="4.5" fill="#0284c7"/>
          <text x="${x2 + 8}" y="${y + 4}" font-size="12" fill="#475569">${fmtBRLShort(d.custo_medio_completar)}</text>
        </g>`;
      }).join("");

      const dumbbellSvg = `<svg viewBox="0 0 ${dW} ${dH}">
        ${dumbbellRows}
        <circle cx="${dL + 10}" cy="${dH - 10}" r="4.5" fill="#16a34a"/>
        <text x="${dL + 20}" y="${dH - 6}" font-size="12" fill="#475569">Custo Mínimo</text>
        <circle cx="${dL + 130}" cy="${dH - 10}" r="4.5" fill="#0284c7"/>
        <text x="${dL + 140}" y="${dH - 6}" font-size="12" fill="#475569">Custo Médio</text>
      </svg>`;

      const ownedBySet = {};
      (DATA.cards || []).forEach((c) => {
        const sc = String(c.set_code || "").trim().toUpperCase();
        if (!sc) return;
        if (!ownedBySet[sc]) ownedBySet[sc] = [];
        ownedBySet[sc].push(c);
      });

      const listItems = list.map((d, idx) => {
        const total = d.qtd_possuidas + d.qtd_faltantes;
        const semEstHtml = d.qtd_sem_estoque > 0 ? ` (<span style="color:var(--poke-red);font-weight:600;">${d.qtd_sem_estoque} s/ estoque</span>)` : "";
        const faltantes = d.cartas_faltantes || [];
        const possuidas = ownedBySet[String(d.set_code || "").trim().toUpperCase()] || [];
        return `<div class="rank-row-item" data-rank-idx="${idx}">
          <div class="rank-list-row rank-toggle" role="button" tabindex="0" aria-expanded="false">
            <div class="rank-set-col">
              <svg class="rank-chevron" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true"><path fill-rule="evenodd" d="M7.21 14.77a.75.75 0 01.02-1.06L11.168 10 7.23 6.29a.75.75 0 111.04-1.08l4.5 4.25a.75.75 0 010 1.08l-4.5 4.25a.75.75 0 01-1.06-.02z" clip-rule="evenodd"/></svg>
              <span class="rank-badge ${d.rank <= 3 ? "top3" : ""}">#${d.rank}</span>
              <div>
                <div style="font-weight:600;color:var(--text);">${escHtml(d.edicao)}</div>
                <div style="font-size:0.78rem;color:var(--muted);font-variant-numeric:tabular-nums;">${fmtInt(d.qtd_possuidas)}/${fmtInt(total)} cartas • faltam ${fmtInt(d.qtd_faltantes)}${semEstHtml}</div>
              </div>
            </div>
            <div class="rank-progress-col">
              <div class="rank-progress-meta">
                <span style="color:var(--green);font-weight:600;">${fmtPct1(d.pct_completo)} completo</span>
                <span style="color:var(--muted);">falta ${fmtPct1(d.pct_faltante)}</span>
              </div>
              <div class="rank-progress-track">
                <div class="rank-progress-fill" style="width:${Math.min(100, Math.max(0, d.pct_completo))}%"></div>
              </div>
            </div>
            <div class="rank-cost-col">
              <div style="font-weight:700;color:var(--text);">${fmtBRL(d.custo_medio_completar)}</div>
              <div style="font-size:0.78rem;color:var(--muted);">Mín: ${fmtBRL(d.custo_minimo_completar)} • ${fmtBRL(d.custo_medio_por_carta)}/un</div>
            </div>
          </div>
          <div class="rank-dropdown" id="rank-dd-${idx}">
            <div class="rank-dropdown-toolbar">
              <div class="tab-group" data-dd-tabs="${idx}">
                <button class="btn active" data-dd-mode="faltantes" type="button">Faltantes (${fmtInt(faltantes.length)})</button>
                <button class="btn" data-dd-mode="possuidas" type="button">Possuídas (${fmtInt(possuidas.length)})</button>
              </div>
              <input class="input-text" data-dd-search="${idx}" type="text" placeholder="Filtrar carta ou número..." style="max-width:260px;" />
            </div>
            <div class="table-wrap rank-dropdown-scroll" id="rank-dd-body-${idx}"></div>
          </div>
        </div>`;
      }).join("");

      container.innerHTML = `
        <section class="kpi-grid">
          <div class="kpi-card kpi-green">
            <div class="kpi-label-row"><div class="kpi-label">#1 Mais Barata p/ Fechar</div>${RANKING_ICONS.trophy}</div>
            <div class="kpi-value">${escHtml(top1.set_code)} • ${fmtBRL(top1.custo_medio_completar)}</div>
            <div class="kpi-sub">Falta ${fmtPct1(top1.pct_faltante)} (${fmtInt(top1.qtd_faltantes)} cartas) • Mín ${fmtBRL(top1.custo_minimo_completar)}</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label-row"><div class="kpi-label">Custo Total (${list.length} Edições)</div>${RANKING_ICONS.wallet}</div>
            <div class="kpi-value">${fmtBRL(totCustoMed)}</div>
            <div class="kpi-sub">No Mínimo: ${fmtBRL(totCustoMin)}</div>
          </div>
          <div class="kpi-card kpi-gold">
            <div class="kpi-label-row"><div class="kpi-label">Progresso Global</div>${RANKING_ICONS.pie}</div>
            <div class="kpi-value">${fmtPct1(totPctComp)}</div>
            <div class="kpi-sub">Falta ${fmtPct1(100 - totPctComp)} (${fmtInt(totFaltantes)} de ${fmtInt(totCartas)})</div>
          </div>
          <div class="kpi-card kpi-red">
            <div class="kpi-label-row"><div class="kpi-label">Gargalos de Estoque</div>${RANKING_ICONS.alert}</div>
            <div class="kpi-value">${fmtInt(totSemEst)} cartas</div>
            <div class="kpi-sub">${semEstSets.length ? `${escHtml(semEstSets.join(" e "))} sem oferta` : "Todas com estoque disponível"}</div>
          </div>
        </section>

        <section class="grid-equal">
          <div class="card">
            <div class="card-header">
              <h2 class="card-title">Matriz de Oportunidade: % Falta × Custo Médio</h2>
              <span style="font-size:0.78rem;color:var(--muted);">Verde = Top 3 • Vermelho = c/ sem estoque</span>
            </div>
            <div class="svg-chart-wrap">${scatterSvg}</div>
          </div>
          <div class="card">
            <div class="card-header">
              <h2 class="card-title">Amplitude de Preço: Mínimo vs. Médio (por Rank)</h2>
              <span style="font-size:0.78rem;color:var(--muted);">Distância = margem de economia</span>
            </div>
            <div class="svg-chart-wrap">${dumbbellSvg}</div>
          </div>
        </section>

        <section class="card card-full">
          <div class="card-header">
            <h2 class="card-title">Ranking Detalhado com Barras de Completude</h2>
            <span style="font-size:0.78rem;color:var(--muted);">Ordenado pelo menor custo médio para completar</span>
          </div>
          <div>${listItems}</div>
        </section>
      `;

      bindSvgTooltips(container);

      const renderDropdownBody = (idx, mode, query) => {
        const d = list[idx];
        const bodyEl = document.getElementById(`rank-dd-body-${idx}`);
        if (!d || !bodyEl) return;
        const q = (query || "").trim().toLowerCase();

        if (mode === "possuidas") {
          const rows = (ownedBySet[String(d.set_code || "").trim().toUpperCase()] || [])
            .filter((c) => !q || String(c.nome || "").toLowerCase().includes(q) || String(c.numero || "").toLowerCase().includes(q));
          if (!rows.length) {
            bodyEl.innerHTML = `<div class="empty-msg">Nenhuma carta possuída encontrada.</div>`;
            return;
          }
          bodyEl.innerHTML = `<table>
            <thead><tr><th>Nº</th><th>Carta</th><th>Variante</th><th class="num">Qtd</th><th class="num">Unit. Médio</th><th class="num">Total Médio</th></tr></thead>
            <tbody>${rows.map((c) => `<tr>
              <td class="num">${escHtml(c.numero)}</td>
              <td>${escHtml(c.nome)}</td>
              <td>${escHtml(c.variante_liga)}</td>
              <td class="num">${fmtInt(c.quantidade_possuida)}</td>
              <td class="num">${fmtBRL(c.preco_unitario_medio)}</td>
              <td class="num" style="font-weight:600;">${fmtBRL(c.valor_total_medio)}</td>
            </tr>`).join("")}</tbody>
          </table>`;
          return;
        }

        const rows = (d.cartas_faltantes || [])
          .filter((c) => !q || String(c.nome || "").toLowerCase().includes(q) || String(c.numero || "").toLowerCase().includes(q));
        if (!rows.length) {
          bodyEl.innerHTML = `<div class="empty-msg">Nenhuma carta faltante encontrada.</div>`;
          return;
        }
        bodyEl.innerHTML = `<table>
          <thead><tr><th>Nº</th><th>Carta</th><th>Variante</th><th class="num">Ofertas</th><th class="num">Mínimo</th><th class="num">Médio</th></tr></thead>
          <tbody>${rows.map((c) => {
            const nomeHtml = c.url
              ? `<a class="rank-card-link" href="${escHtml(c.url)}" target="_blank" rel="noopener noreferrer">${escHtml(c.nome)}</a>`
              : escHtml(c.nome);
            const ofertasBadge = c.qtd_ofertas > 0
              ? `<span class="badge badge-ok">${fmtInt(c.qtd_ofertas)}</span>`
              : `<span class="badge badge-err">Sem Estoque</span>`;
            return `<tr>
              <td class="num">${escHtml(c.numero)}</td>
              <td>${nomeHtml}</td>
              <td>${escHtml(c.variante)}</td>
              <td class="num">${ofertasBadge}</td>
              <td class="num">${c.custo_minimo !== null ? fmtBRL(c.custo_minimo) : "-"}</td>
              <td class="num" style="font-weight:600;">${c.custo_medio !== null ? fmtBRL(c.custo_medio) : "-"}</td>
            </tr>`;
          }).join("")}</tbody>
        </table>`;
      };

      const ddState = {};
      container.querySelectorAll(".rank-row-item").forEach((itemEl) => {
        const idx = Number(itemEl.dataset.rankIdx);
        ddState[idx] = { mode: "faltantes", query: "" };
        const toggleBtn = itemEl.querySelector(".rank-toggle");
        const toggle = () => {
          const isOpen = itemEl.classList.toggle("open");
          toggleBtn.setAttribute("aria-expanded", String(isOpen));
          if (isOpen) {
            renderDropdownBody(idx, ddState[idx].mode, ddState[idx].query);
          }
        };
        toggleBtn.addEventListener("click", toggle);
        toggleBtn.addEventListener("keydown", (e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            toggle();
          }
        });

        itemEl.querySelectorAll(`[data-dd-tabs="${idx}"] button`).forEach((btn) => {
          btn.addEventListener("click", () => {
            itemEl.querySelectorAll(`[data-dd-tabs="${idx}"] button`).forEach((b) => b.classList.remove("active"));
            btn.classList.add("active");
            ddState[idx].mode = btn.dataset.ddMode;
            renderDropdownBody(idx, ddState[idx].mode, ddState[idx].query);
          });
        });

        const searchEl = itemEl.querySelector(`[data-dd-search="${idx}"]`);
        if (searchEl) {
          searchEl.addEventListener("input", (e) => {
            ddState[idx].query = e.target.value;
            renderDropdownBody(idx, ddState[idx].mode, ddState[idx].query);
          });
        }
      });
    }

    function initPageTabs() {
      let rankingRendered = false;
      const pageVal = document.getElementById("page-valuation");
      const pageRank = document.getElementById("page-ranking");
      const buttons = document.querySelectorAll("#page-tabs .page-tab-btn");

      const setPage = (page) => {
        buttons.forEach((b) => b.classList.toggle("active", b.dataset.page === page));
        if (page === "ranking") {
          pageVal.style.display = "none";
          pageRank.style.display = "block";
          if (!rankingRendered) {
            renderRankingPage();
            rankingRendered = true;
          }
        } else {
          pageRank.style.display = "none";
          pageVal.style.display = "block";
        }
      };

      buttons.forEach((btn) => {
        btn.addEventListener("click", () => setPage(btn.dataset.page));
      });
    }

    init();
  </script>
</body>
</html>
"""


def generate_dashboard(
    parquet_path: Path,
    csv_path: Path,
    output_path: Path,
    tmp_dir: Path,
) -> Path:
    """Executa leitura segura, consolida métricas e grava `dashboard_colecao.html`."""
    df_granular, df_consolidated, meta = safe_load_sources(
        parquet_src=parquet_path,
        csv_src=csv_path,
        tmp_dir=tmp_dir,
    )
    payload = build_payload(df_granular, df_consolidated, meta)
    # Escapa `</` para evitar quebra de tag <script> em nomes de cartas incomuns
    payload_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html_content = HTML_TEMPLATE.replace("__DASHBOARD_DATA_JSON__", payload_json)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_html = output_path.with_suffix(".html.tmp")
    tmp_html.write_text(html_content, encoding="utf-8")
    tmp_html.replace(output_path)

    logger.info(
        "Dashboard gerado em %s (has_data=%s, cartas=%d, datas=%d).",
        output_path,
        payload["has_data"],
        len(payload["cards"]),
        len(payload["timeline"]),
    )
    return output_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Gera dashboard HTML interativo a partir dos arquivos de valuation (leitura segura em paralelo)."
    )
    parser.add_argument("--parquet", type=Path, default=None, help="Caminho para historico_granular.parquet")
    parser.add_argument("--csv", type=Path, default=None, help="Caminho para historico_consolidado.csv")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_HTML, help="Arquivo HTML de saída")
    parser.add_argument("--tmp-dir", type=Path, default=DEFAULT_TMP_DIR, help="Pasta temporária isolada")
    parser.add_argument(
        "--watch-interval",
        type=int,
        default=0,
        help="Se > 0, regenera o dashboard em loop a cada N segundos enquanto o scraper roda.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    parquet_path = resolve_source_path(args.parquet, "historico_granular.parquet")
    csv_path = resolve_source_path(args.csv, "historico_consolidado.csv")

    logger.info("Origem Parquet: %s", parquet_path)
    logger.info("Origem CSV:     %s", csv_path)

    if args.watch_interval > 0:
        logger.info("Modo loop ativo: atualizando a cada %d segundos. Pressione Ctrl+C para parar.", args.watch_interval)
        try:
            with prevenir_suspensao_windows(logger):
                while True:
                    reforcar_anti_suspensao()
                    generate_dashboard(parquet_path, csv_path, args.output, args.tmp_dir)
                    time.sleep(args.watch_interval)
        except KeyboardInterrupt:
            logger.info("Atualização contínua encerrada pelo usuário.")
    else:
        with prevenir_suspensao_windows(logger):
            generate_dashboard(parquet_path, csv_path, args.output, args.tmp_dir)


if __name__ == "__main__":
    main()
