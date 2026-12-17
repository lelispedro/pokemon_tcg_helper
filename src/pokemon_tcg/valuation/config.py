"""Configurações centralizadas do módulo de Valuation."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pokemon_tcg.config import (
    CDP_ENDPOINT,
    EDICOES_DIR,
    VALUATION_ANALYTICS_DIR,
    VALUATION_CACHE_DIR,
    VALUATION_DATA_DIR,
)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = VALUATION_DATA_DIR
CACHE_DIR = VALUATION_CACHE_DIR
ANALYTICS_DIR = VALUATION_ANALYTICS_DIR


@dataclass(frozen=True)
class ValuationConfig:
    """Parâmetros de execução do pipeline de valuation."""

    db_path: Path = CACHE_DIR / "valuation_cache.db"
    parquet_path: Path = ANALYTICS_DIR / "historico_granular.parquet"
    consolidated_csv_path: Path = ANALYTICS_DIR / "historico_consolidado.csv"

    # Controle de cache e resiliência (72h = 3 dias)
    cache_ttl_hours: int = 72
    batch_size: int = 10

    # Controle de scraping (anti-bloqueio balanceado)
    delay_min_sec: float = 1.8
    delay_max_sec: float = 3.6
    max_retries: int = 3
    retry_backoff_base_sec: float = 2.0
    pause_timeout_sec: float = 30.0

    # Integração com Chrome CDP / Sprite Cache existente (rastreador)
    cdp_endpoint: str = CDP_ENDPOINT
    sprite_cache_path: Path = EDICOES_DIR / "sprite_cache.json"
