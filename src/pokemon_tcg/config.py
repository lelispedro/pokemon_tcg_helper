"""Configuração centralizada de caminhos e variáveis de ambiente do projeto."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

# Raiz do repositório (src/pokemon_tcg/config.py -> parents[2] = raiz)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = PROJECT_ROOT / "config"
COLECOES_CONFIG_PATH = CONFIG_DIR / "colecoes.json"


def _load_dotenv(env_path: Path) -> None:
    """Carrega variáveis simples de um arquivo .env sem sobrescrever o ambiente atual."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(PROJECT_ROOT / ".env")


def _resolve_data_dir() -> Path:
    raw = os.environ.get("POKEMON_DATA_DIR", "data").strip() or "data"
    path = Path(raw)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


DATA_DIR = _resolve_data_dir()
EDICOES_DIR = DATA_DIR / "edicoes"
COMPRAS_DIR = DATA_DIR / "compras"
AUDITORIA_DIR = DATA_DIR / "auditoria"
SNAPSHOTS_DIR = AUDITORIA_DIR / "snapshots"
PEDIDOS_DIR = AUDITORIA_DIR / "pedidos"
RELATORIOS_DIR = AUDITORIA_DIR / "relatorios"
VALUATION_DATA_DIR = DATA_DIR / "valuation"
VALUATION_CACHE_DIR = VALUATION_DATA_DIR / "cache"
VALUATION_ANALYTICS_DIR = VALUATION_DATA_DIR / "analytics"
DASHBOARD_HTML_PATH = VALUATION_DATA_DIR / "dashboard_colecao.html"
DASHBOARD_TMP_DIR = VALUATION_DATA_DIR / "tmp_dashboard_src"

CDP_ENDPOINT = os.environ.get("CDP_ENDPOINT", "http://127.0.0.1:9222").strip()


def get_env_float(name: str, default: float | None) -> float | None:
    """Lê uma variável de ambiente numérica (ou 'none' para None)."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    if raw.strip().lower() in {"none", "null", "sem_limite"}:
        return None
    return float(raw.strip())


def get_env_int(name: str, default: int) -> int:
    """Lê uma variável de ambiente inteira."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw.strip())


def get_env_bool(name: str, default: bool) -> bool:
    """Lê uma variável de ambiente booleana."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "sim", "yes", "on"}


def load_colecoes_config() -> dict[str, Any]:
    """Carrega a configuração de coleções e overrides de siglas de config/colecoes.json."""
    if not COLECOES_CONFIG_PATH.exists():
        return {
            "colecoes_rastreador": [],
            "colecoes_snapshot": [],
            "mapa_siglas_override": {},
        }
    return json.loads(COLECOES_CONFIG_PATH.read_text(encoding="utf-8"))
