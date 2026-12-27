"""Lookup e cache local de raridades a partir das coleções do pkmn.gg."""

from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path
from typing import Any

import pandas as pd

from pokemon_tcg import config

DEFAULT_RARITY_CACHE_PATH = config.VALUATION_DATA_DIR / "raridades_cache.json"
_NEXT_DATA_RE = re.compile(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE)
_MISSING_RARITIES = {"", "desconhecida", "não informado", "nao informado", "unknown", "none", "nan"}


def _candidate_keys(set_code: str, numero: str) -> list[str]:
    sc = (set_code or "").strip().upper()
    num = (numero or "").strip()
    if not sc or not num:
        return []
    stripped = num.lstrip("0") or "0"
    keys = [f"{sc}|{num}", f"{sc}|{stripped}"]
    if num.isdigit():
        keys.append(f"{sc}|{num.zfill(3)}")
    elif "/" in num:
        left = num.split("/", 1)[0].strip()
        left_stripped = left.lstrip("0") or "0"
        keys.extend([f"{sc}|{left}", f"{sc}|{left_stripped}"])
        if left.isdigit():
            keys.append(f"{sc}|{left.zfill(3)}")
    return list(dict.fromkeys(keys))


def load_rarity_cache(cache_path: Path = DEFAULT_RARITY_CACHE_PATH) -> dict[str, str]:
    """Carrega o cache JSON de raridades ((set_code|numero) -> raridade)."""
    if not cache_path.exists():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if v}
    except Exception:
        pass
    return {}


def save_rarity_cache(cache: dict[str, str], cache_path: Path = DEFAULT_RARITY_CACHE_PATH) -> None:
    """Persiste o cache de raridades em JSON UTF-8."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def lookup_rarity(set_code: str, numero: str, cache: dict[str, str]) -> str | None:
    """Busca a raridade no cache testando variações comuns de número (001 vs 1)."""
    if not cache:
        return None
    for key in _candidate_keys(set_code, numero):
        val = cache.get(key)
        if val and val.strip().lower() not in _MISSING_RARITIES:
            return val.strip()
    return None


def extract_rarities_from_next_data(
    html: str,
    slug: str = "",
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Extrai mapa (set_code|numero) -> raridade do __NEXT_DATA__ de uma página do pkmn.gg."""
    m = _NEXT_DATA_RE.search(html or "")
    if not m:
        return {}
    try:
        payload = json.loads(m.group(1))
    except Exception:
        return {}

    page_props = payload.get("props", {}).get("pageProps", {})
    set_data = page_props.get("setData") or {}
    card_data = page_props.get("cardData") or []
    if not isinstance(card_data, list):
        return {}

    ovr = overrides or {}
    set_code = (
        ovr.get(slug)
        or set_data.get("tcgPlayerSetCode")
        or set_data.get("code")
        or (slug.upper() if slug else "")
    )
    set_code = str(set_code or "").strip().upper()
    if not set_code:
        return {}

    result: dict[str, str] = {}
    for card in card_data:
        if not isinstance(card, dict):
            continue
        rarity = str(card.get("rarity") or card.get("rarityName") or card.get("rarityDisplay") or "").strip()
        if not rarity or rarity.lower() in _MISSING_RARITIES:
            continue
        for num_field in (card.get("numberDisplay"), card.get("number")):
            num_str = str(num_field or "").strip()
            if num_str:
                for key in _candidate_keys(set_code, num_str):
                    result[key] = rarity
    return result


def refresh_rarity_cache_from_config(
    cache_path: Path = DEFAULT_RARITY_CACHE_PATH,
    timeout: float = 12.0,
) -> dict[str, str]:
    """Atualiza data/valuation/raridades_cache.json a partir de config/colecoes.json (com fallback offline)."""
    cfg = config.load_colecoes_config()
    urls: list[str] = cfg.get("colecoes_snapshot") or cfg.get("colecoes_rastreador") or []
    overrides: dict[str, str] = cfg.get("mapa_siglas_override") or {}
    cache = load_rarity_cache(cache_path)

    for url in urls:
        clean_url = str(url).strip()
        if not clean_url:
            continue
        slug = clean_url.rstrip("/").split("/")[-1]
        try:
            req = urllib.request.Request(clean_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                html = resp.read().decode("utf-8", errors="ignore")
            extracted = extract_rarities_from_next_data(html, slug=slug, overrides=overrides)
            cache.update(extracted)
        except Exception:
            continue

    if cache:
        save_rarity_cache(cache, cache_path)
    return cache


def enrich_granular_rarities(
    df: pd.DataFrame,
    cache: dict[str, str] | None = None,
    cache_path: Path = DEFAULT_RARITY_CACHE_PATH,
) -> tuple[pd.DataFrame, int]:
    """Enriquece raridades vazias ou 'Desconhecida'/'Não Informado' em um DataFrame granular."""
    if df.empty or "set_code" not in df.columns or "numero" not in df.columns:
        return df, 0

    active_cache = cache if cache is not None else load_rarity_cache(cache_path)
    if not active_cache:
        return df, 0

    updated = 0
    out = df.copy()
    if "raridade" not in out.columns:
        out["raridade"] = "Desconhecida"

    for idx, row in out.iterrows():
        cur = str(row.get("raridade", "")).strip()
        if cur.lower() in _MISSING_RARITIES:
            found = lookup_rarity(str(row.get("set_code", "")), str(row.get("numero", "")), active_cache)
            if found:
                out.at[idx, "raridade"] = found
                updated += 1
    return out, updated
