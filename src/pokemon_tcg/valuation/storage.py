"""Camada de persistência: Cache SQLite com TTL e históricos analíticos (Parquet + CSV)."""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CachedPrice:
    """Registro de preço armazenado no cache SQLite."""

    cache_key: str
    set_code: str
    card_number: str
    variante_liga: str
    preco_medio: float
    preco_minimo: float
    status_coleta: str
    is_fallback: bool
    updated_at: str


class ValuationCacheDB:
    """Gerenciador de cache local em SQLite com controle de TTL e escrita em lotes."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS price_cache (
                        cache_key     TEXT PRIMARY KEY,
                        set_code      TEXT NOT NULL,
                        card_number   TEXT NOT NULL,
                        variante_liga TEXT NOT NULL,
                        preco_medio   REAL NOT NULL,
                        preco_minimo  REAL NOT NULL,
                        status_coleta TEXT NOT NULL,
                        is_fallback   INTEGER NOT NULL DEFAULT 0,
                        updated_at    TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_price_cache_updated ON price_cache(updated_at)"
                )

    def get_valid_prices(
        self,
        cache_keys: Iterable[str],
        ttl_hours: int = 24,
        now_utc: datetime | None = None,
    ) -> dict[str, CachedPrice]:
        """Retorna apenas os registros cujo `updated_at` ainda está dentro do TTL."""
        keys = list(dict.fromkeys(cache_keys))
        if not keys:
            return {}

        ref_now = now_utc or datetime.now(timezone.utc)
        cutoff = ref_now - timedelta(hours=ttl_hours)

        valid: dict[str, CachedPrice] = {}
        chunk_size = 500
        with closing(self._connect()) as conn:
            for i in range(0, len(keys), chunk_size):
                chunk = keys[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM price_cache WHERE cache_key IN ({placeholders})",
                    chunk,
                ).fetchall()

                for row in rows:
                    try:
                        updated_dt = datetime.fromisoformat(row["updated_at"])
                        if updated_dt.tzinfo is None:
                            updated_dt = updated_dt.replace(tzinfo=timezone.utc)
                    except ValueError:
                        continue

                    if updated_dt >= cutoff:
                        valid[row["cache_key"]] = CachedPrice(
                            cache_key=row["cache_key"],
                            set_code=row["set_code"],
                            card_number=row["card_number"],
                            variante_liga=row["variante_liga"],
                            preco_medio=float(row["preco_medio"]),
                            preco_minimo=float(row["preco_minimo"]),
                            status_coleta=row["status_coleta"],
                            is_fallback=bool(row["is_fallback"]),
                            updated_at=row["updated_at"],
                        )
        return valid

    def upsert_batch(self, records: list[CachedPrice]) -> None:
        """Persiste um lote de preços de forma atômica no SQLite."""
        if not records:
            return

        sql = """
            INSERT INTO price_cache (
                cache_key, set_code, card_number, variante_liga,
                preco_medio, preco_minimo, status_coleta, is_fallback, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                preco_medio   = excluded.preco_medio,
                preco_minimo  = excluded.preco_minimo,
                status_coleta = excluded.status_coleta,
                is_fallback   = excluded.is_fallback,
                updated_at    = excluded.updated_at
        """
        payload = [
            (
                r.cache_key,
                r.set_code,
                r.card_number,
                r.variante_liga,
                float(r.preco_medio),
                float(r.preco_minimo),
                r.status_coleta,
                1 if r.is_fallback else 0,
                r.updated_at,
            )
            for r in records
        ]
        with closing(self._connect()) as conn:
            with conn:
                conn.executemany(sql, payload)


def _require_pandas() -> Any:
    """Importa pandas sob demanda com mensagem clara de dependência."""
    try:
        import pandas as pd
        return pd
    except ImportError as exc:
        raise RuntimeError(
            "Dependência ausente: instale 'pandas' e 'pyarrow' (pip install pandas pyarrow) "
            "para gerar os arquivos Parquet e CSV."
        ) from exc


GRANULAR_COLUMNS = [
    "data_coleta",
    "card_uid",
    "set_code",
    "set_name",
    "numero",
    "nome",
    "raridade",
    "variante_pkmn",
    "variante_liga",
    "quantidade_possuida",
    "preco_unitario_medio",
    "preco_unitario_minimo",
    "valor_total_medio",
    "valor_total_minimo",
    "faixa_valor",
    "status_coleta",
]


def save_granular_parquet(
    rows: list[dict[str, Any]],
    parquet_path: Path,
    data_coleta: str,
) -> Any:
    """
    Salva/atualiza `historico_granular.parquet` de forma idempotente por `data_coleta`.
    Se já houver registros da mesma data, substitui apenas essa data.
    """
    pd = _require_pandas()
    parquet_path = Path(parquet_path)
    parquet_path.parent.mkdir(parents=True, exist_ok=True)

    df_today = pd.DataFrame(rows, columns=GRANULAR_COLUMNS)

    if parquet_path.exists():
        df_existing = pd.read_parquet(parquet_path)
        df_existing = df_existing[df_existing["data_coleta"] != data_coleta]
        df_final = pd.concat([df_existing, df_today], ignore_index=True)
    else:
        df_final = df_today

    df_final = df_final.sort_values(["data_coleta", "set_code", "numero", "variante_pkmn"]).reset_index(drop=True)

    tmp_path = parquet_path.with_suffix(".parquet.tmp")
    df_final.to_parquet(tmp_path, index=False, engine="pyarrow")
    os.replace(tmp_path, parquet_path)
    logger.info("Parquet granular atualizado em %s (%d linhas totais).", parquet_path, len(df_final))
    return df_today


def _aggregate_dimension(df_today: Any, data_coleta: str, dimensao: str, group_col: str | None) -> list[dict[str, Any]]:
    """Agrega métricas financeiras e de cobertura para uma dimensão específica."""
    def _summarize(sub: Any, categoria: str) -> dict[str, Any]:
        qtd_unicas = int(len(sub))
        qtd_unidades = int(sub["quantidade_possuida"].sum())
        qtd_sem_estoque = int((sub["status_coleta"] == "SEM_ESTOQUE").sum())
        qtd_fallback = int((sub["status_coleta"] == "FALLBACK_NORMAL").sum())
        qtd_precificadas = qtd_unicas - qtd_sem_estoque
        cobertura = round((qtd_precificadas / qtd_unicas * 100.0), 2) if qtd_unicas > 0 else 0.0

        return {
            "data_coleta": data_coleta,
            "dimensao": dimensao,
            "categoria": str(categoria),
            "qtd_cartas_unicas": qtd_unicas,
            "qtd_total_unidades": qtd_unidades,
            "qtd_precificadas": qtd_precificadas,
            "qtd_fallback_normal": qtd_fallback,
            "qtd_sem_estoque": qtd_sem_estoque,
            "cobertura_pct": cobertura,
            "valor_total_medio": round(float(sub["valor_total_medio"].sum()), 2),
            "valor_total_minimo": round(float(sub["valor_total_minimo"].sum()), 2),
        }

    if group_col is None:
        return [_summarize(df_today, "Todas")]

    out: list[dict[str, Any]] = []
    for cat, group_df in df_today.groupby(group_col, dropna=False):
        label = str(cat) if str(cat).strip() else "Não Informado"
        out.append(_summarize(group_df, label))
    return out


def save_consolidated_csv(
    df_today: Any,
    csv_path: Path,
    data_coleta: str,
) -> Any:
    """
    Gera/atualiza `historico_consolidado.csv` com visões por GERAL, COLECAO, RARIDADE e VARIANTE.
    Idempotente por `data_coleta`.
    """
    pd = _require_pandas()
    csv_path = Path(csv_path)
    csv_path.parent.mkdir(parents=True, exist_ok=True)

    summary_rows: list[dict[str, Any]] = []
    summary_rows.extend(_aggregate_dimension(df_today, data_coleta, "GERAL", None))
    summary_rows.extend(_aggregate_dimension(df_today, data_coleta, "COLECAO", "set_name"))
    summary_rows.extend(_aggregate_dimension(df_today, data_coleta, "RARIDADE", "raridade"))
    summary_rows.extend(_aggregate_dimension(df_today, data_coleta, "VARIANTE", "variante_liga"))

    df_summary_today = pd.DataFrame(summary_rows)

    if csv_path.exists():
        df_existing = pd.read_csv(csv_path, dtype={"data_coleta": str})
        df_existing = df_existing[df_existing["data_coleta"] != data_coleta]
        df_final = pd.concat([df_existing, df_summary_today], ignore_index=True)
    else:
        df_final = df_summary_today

    df_final = df_final.sort_values(["data_coleta", "dimensao", "valor_total_medio"], ascending=[True, True, False])

    tmp_path = csv_path.with_suffix(".csv.tmp")
    df_final.to_csv(tmp_path, index=False, encoding="utf-8-sig")
    os.replace(tmp_path, csv_path)
    logger.info("CSV consolidado atualizado em %s.", csv_path)
    return df_summary_today


def compute_historical_comparison(
    parquet_path: Path,
    df_today: Any,
    data_coleta: str,
    top_n: int = 5,
) -> dict[str, Any] | None:
    """
    Compara a coleta atual com a coleta imediatamente anterior no Parquet
    e retorna variação total (R$ e %) + Top N cartas que mais valorizaram.
    """
    pd = _require_pandas()
    parquet_path = Path(parquet_path)
    if not parquet_path.exists():
        return None

    df_hist = pd.read_parquet(parquet_path)
    prev_dates = sorted(d for d in df_hist["data_coleta"].unique() if d < data_coleta)
    if not prev_dates:
        return None

    prev_date = prev_dates[-1]
    df_prev = df_hist[df_hist["data_coleta"] == prev_date].copy()

    curr_total = float(df_today["valor_total_medio"].sum())
    prev_total = float(df_prev["valor_total_medio"].sum())
    diff_brl = curr_total - prev_total
    diff_pct = (diff_brl / prev_total * 100.0) if prev_total > 0 else 0.0

    merged = df_today.merge(
        df_prev[["card_uid", "preco_unitario_medio", "valor_total_medio"]],
        on="card_uid",
        how="inner",
        suffixes=("_curr", "_prev"),
    )
    merged["delta_unitario"] = merged["preco_unitario_medio_curr"] - merged["preco_unitario_medio_prev"]
    merged["delta_total"] = merged["valor_total_medio_curr"] - merged["valor_total_medio_prev"]
    merged["delta_pct"] = merged.apply(
        lambda r: (r["delta_unitario"] / r["preco_unitario_medio_prev"] * 100.0)
        if r["preco_unitario_medio_prev"] > 0
        else 0.0,
        axis=1,
    )

    top_gainers = (
        merged[merged["delta_total"] > 0]
        .sort_values("delta_total", ascending=False)
        .head(top_n)
    )

    return {
        "prev_date": prev_date,
        "prev_total_medio": round(prev_total, 2),
        "curr_total_medio": round(curr_total, 2),
        "diff_brl": round(diff_brl, 2),
        "diff_pct": round(diff_pct, 2),
        "top_gainers": top_gainers[
            [
                "card_uid",
                "nome",
                "set_code",
                "numero",
                "variante_liga",
                "preco_unitario_medio_prev",
                "preco_unitario_medio_curr",
                "delta_total",
                "delta_pct",
            ]
        ].to_dict(orient="records"),
    }
