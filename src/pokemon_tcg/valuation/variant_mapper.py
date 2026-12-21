"""Mapeamento e normalização de variantes entre pkmn.gg e LigaPokémon."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class VariantMapping:
    """Representa o mapeamento normalizado de uma variante para a LigaPokémon."""

    variante_pkmn: str
    variante_liga: str
    extras_code: int | None


# Tabela canônica de mapeamento (chaves em minúsculo sem separadores)
_VARIANT_TABLE: dict[str, tuple[str, int | None]] = {
    "normal": ("Normal", 0),
    "standard": ("Normal", 0),
    "holofoil": ("Foil", 2),
    "foil": ("Foil", 2),
    "reverseholofoil": ("Reverse Foil", 3),
    "reversefoil": ("Reverse Foil", 3),
    "reverse": ("Reverse Foil", 3),
    "masterball": ("Master Ball", 43),
    "masterballreverseholo": ("Master Ball", 43),
    "pokeball": ("Poke Ball", 47),
    "pokeballreverseholo": ("Poke Ball", 47),
    "1stedition": ("1st Edition", None),
    "1steditionholofoil": ("1st Edition Foil", None),
    "unlimited": ("Normal", 0),
    "unlimitedholofoil": ("Foil", 2),
}


def _normalize_key(variant: str) -> str:
    """Remove espaços, hífens e underscores para comparação uniforme."""
    return re.sub(r"[^a-z0-9]", "", (variant or "").strip().lower())


def map_variant(variante_pkmn: str) -> VariantMapping:
    """Converte a variante do snapshot do pkmn.gg para o padrão da LigaPokémon."""
    raw = (variante_pkmn or "normal").strip()
    key = _normalize_key(raw)

    if key in _VARIANT_TABLE:
        liga_name, extras_code = _VARIANT_TABLE[key]
        return VariantMapping(
            variante_pkmn=raw,
            variante_liga=liga_name,
            extras_code=extras_code,
        )

    # Regras parciais para variantes especiais (ex.: Team Rocket / Energy / * Ball)
    if "masterball" in key:
        return VariantMapping(raw, "Master Ball", 43)
    if "pokeball" in key:
        return VariantMapping(raw, "Poke Ball", 47)
    if "ball" in key or "rocket" in key:
        return VariantMapping(raw, raw.title(), 47)
    if "energy" in key:
        return VariantMapping(raw, "Energy", 3)
    if "reverse" in key:
        return VariantMapping(raw, "Reverse Foil", 3)
    if "holo" in key or "foil" in key:
        return VariantMapping(raw, "Foil", 2)

    return VariantMapping(raw, raw.title() or "Normal", None)


def build_card_uid(set_code: str, card_number: str, variante_pkmn: str) -> str:
    """Gera identificador único determinístico para a carta + variante."""
    s = (set_code or "").strip().upper()
    n = (card_number or "").strip().zfill(3) if (card_number or "").strip().isdigit() else (card_number or "").strip()
    v = _normalize_key(variante_pkmn) or "normal"
    return f"{s}-{n}-{v}"


def build_cache_key(set_code: str, card_number: str, variante_liga: str) -> str:
    """Gera chave determinística para o cache SQLite baseada na variante da Liga."""
    s = (set_code or "").strip().upper()
    n = (card_number or "").strip()
    v = (variante_liga or "Normal").strip().lower()
    return f"{s}|{n}|{v}"


# Total base oficial por sigla na LigaPokémon (usado na URL: Nome (num/total_base))
SET_TOTAL_BASE: dict[str, str] = {
    "SVI": "198",
    "SV1": "198",
    "PAL": "193",
    "OBF": "197",
    "MEW": "165",
    "PAR": "182",
    "PAF": "91",
    "TEF": "162",
    "TWM": "167",
    "SFA": "64",
    "SCR": "142",
    "SSP": "191",
    "PRE": "131",
    "JTG": "159",
    "DRI": "182",
    "WHT": "086",
    "BLK": "086",
    "MEG": "132",
    "PFL": "094",
    "ASC": "217",
    "POR": "088",
    "CRI": "086",
    "PBL": "084",
    "30C": "128",
    "30C-C": "30",
}

from pokemon_tcg.normalizacao import (
    LIGA_SET_CODE_OVERRIDE,
    LIGA_TOTAL_BASE_OVERRIDE,
    resolve_liga_set_code,
    resolve_liga_total_base,
)


def resolve_total_base(set_code: str, raw_total_base: str = "") -> str:
    """Retorna o `total_base` do snapshot se presente ou consulta o mapa oficial por edição."""
    code = (set_code or "").strip().upper()
    if code in LIGA_TOTAL_BASE_OVERRIDE:
        return LIGA_TOTAL_BASE_OVERRIDE[code]
    resolvido = resolve_liga_total_base(code, raw_total_base)
    if resolvido:
        return resolvido
    return SET_TOTAL_BASE.get(code, "")


def classify_price_tier(preco_unitario_medio: float | None, status_coleta: str = "OK") -> str:
    """Categoriza a carta em faixas de valor para segmentação no dashboard."""
    if status_coleta == "SEM_ESTOQUE" or preco_unitario_medio is None or preco_unitario_medio <= 0:
        return "< R$ 2"
    if preco_unitario_medio < 2.0:
        return "< R$ 2"
    if preco_unitario_medio <= 20.0:
        return "R$ 2 - R$ 20"
    if preco_unitario_medio <= 100.0:
        return "R$ 20 - R$ 100"
    return "> R$ 100"
