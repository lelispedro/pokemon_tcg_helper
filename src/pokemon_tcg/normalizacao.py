"""Normalização compartilhada de siglas (SVI/SV1), variantes, números e CSVs."""

from __future__ import annotations

import re
from typing import Mapping, Sequence

# Siglas do pkmn.gg que diferem da sigla `ed=` na LigaPokémon
LIGA_SET_CODE_OVERRIDE: dict[str, str] = {
    "SVI": "SV1",
}

# Total base oficial na LigaPokémon quando difere do totalDisplay do pkmn.gg (ex.: 30C-C -> 30 em vez de 102)
LIGA_TOTAL_BASE_OVERRIDE: dict[str, str] = {
    "30C-C": "30",
}

# Mapeamento inverso para reconciliar siglas da LigaPokémon com o padrão pkmn.gg
CANONICAL_SET_CODE_ALIAS: dict[str, str] = {
    liga: pkmn for pkmn, liga in LIGA_SET_CODE_OVERRIDE.items()
}

ALIASES_COLUNAS_OFERTAS: dict[str, set[str]] = {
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


def resolve_liga_set_code(set_code: str) -> str:
    """Converte a sigla do pkmn.gg para a sigla oficial `ed=` da LigaPokémon (ex.: SVI -> SV1)."""
    code = (set_code or "").strip().upper()
    return LIGA_SET_CODE_OVERRIDE.get(code, code)


def resolve_liga_total_base(set_code: str, raw_total_base: str = "") -> str:
    """Retorna o `total_base` esperado pela LigaPokémon para a coleção."""
    code = (set_code or "").strip().upper()
    if code in LIGA_TOTAL_BASE_OVERRIDE:
        return LIGA_TOTAL_BASE_OVERRIDE[code]
    liga_code = resolve_liga_set_code(code)
    if liga_code in LIGA_TOTAL_BASE_OVERRIDE:
        return LIGA_TOTAL_BASE_OVERRIDE[liga_code]
    return (raw_total_base or "").strip()


def canonical_set_code(set_code: str) -> str:
    """Normaliza siglas equivalentes da LigaPokémon para a sigla canônica (ex.: SV1 -> SVI)."""
    code = (set_code or "").strip().upper()
    return CANONICAL_SET_CODE_ALIAS.get(code, code)


def extrair_set_code(edicao: str) -> str:
    """Extrai a sigla entre parênteses (ex.: 'Stellar Crown (SCR)' -> 'SCR')."""
    match = re.search(r"\(([^)]+)\)", edicao or "")
    if match:
        return match.group(1).strip().upper()
    return (edicao or "").strip().upper()


def equivalentes_set_code(token: str) -> set[str]:
    """Retorna todas as variações equivalentes em minúsculo (ex.: 'svi' -> {'svi', 'sv1'})."""
    upper = (token or "").strip().upper()
    if not upper:
        return set()
    canon = canonical_set_code(upper)
    liga = resolve_liga_set_code(canon)
    return {upper.lower(), canon.lower(), liga.lower()}


def resolver_sigla_colecao(
    set_slug: str,
    set_code_pkmn: str,
    mapa_override: Mapping[str, str] | None = None,
    para_liga: bool = False,
) -> str:
    """Resolve a sigla da coleção usando override por slug e conversão SVI -> SV1 se `para_liga`."""
    override = (mapa_override or {}).get(set_slug)
    sigla = (override or set_code_pkmn or "").strip().upper()
    if para_liga and sigla:
        return resolve_liga_set_code(sigla)
    return sigla


def normalizar_numero_carta(numero: str) -> str:
    """Normaliza número de carta (#1, 001, 001/182 -> 001)."""
    n = (numero or "").strip().lstrip("#")
    if "/" in n:
        n = n.split("/", 1)[0].strip()
    if n.isdigit():
        return n.zfill(3)
    return n.upper()


def normalizar_variante_liga(variante: str) -> str:
    """Normaliza variante para o padrão usado na LigaPokémon/Valuation (ex.: Holofoil -> Foil)."""
    v = (variante or "").strip()
    mapa = {
        "holofoil": "Foil",
        "foil": "Foil",
        "reverse holofoil": "Reverse Foil",
        "reverse foil": "Reverse Foil",
        "normal": "Normal",
    }
    return mapa.get(v.lower(), v or "Normal")


def normalizar_variante_pkmn(variante: str) -> str:
    """Padroniza nomes de variantes para o padrão pkmn.gg (usado na auditoria/pedidos)."""
    v = re.sub(r"\s+", " ", (variante or "").strip().lower())
    if not v or v in {"normal", "normal / sem extras", "sem extras"}:
        return "Normal"
    if "master ball" in v or "masterball" in v:
        return "Master Ball"
    if "poke ball" in v or "pokeball" in v:
        return "Poke Ball"
    if "reverse" in v:
        return "Reverse Foil"
    if v in {"foil", "holo", "holofoil"} or "foil" in v or "holo" in v:
        return "Holofoil"
    return (variante or "").strip()


def variante_compativel_pkmn(var_pedido: str, var_pkmn: str) -> bool:
    """Verifica equivalência LigaPokémon -> pkmn.gg (ex.: Reverse Foil <-> Energy, Poke Ball <-> * Ball/Rocket)."""
    vp = normalizar_variante_pkmn(var_pedido).lower()
    vk = normalizar_variante_pkmn(var_pkmn).lower()
    if vp == vk:
        return True
    if vp == "reverse foil" and "energy" in vk:
        return True
    if vp == "poke ball" and (("ball" in vk and vk != "master ball") or "rocket" in vk):
        return True
    return False


def parse_preco(valor: str | None) -> float | None:
    """Converte strings de preço BRL/USD (ex.: 'R$ 1.234,56', '0.81') em float."""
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


def normalizar_chave_coluna(nome: str) -> str:
    """Normaliza cabeçalho de coluna CSV para comparação."""
    return re.sub(r"\s+", " ", (nome or "").strip().lower())


def mapear_colunas_csv(
    fieldnames: Sequence[str] | None,
    aliases: Mapping[str, set[str]] = ALIASES_COLUNAS_OFERTAS,
) -> dict[str, str]:
    """Mapeia nomes canônicos internos para os cabeçalhos reais do CSV."""
    if not fieldnames:
        return {}
    mapa: dict[str, str] = {}
    normalizados = {normalizar_chave_coluna(col): col for col in fieldnames}
    for canonico, conjunto in aliases.items():
        for alias in conjunto:
            if alias in normalizados:
                mapa[canonico] = normalizados[alias]
                break
    return mapa
