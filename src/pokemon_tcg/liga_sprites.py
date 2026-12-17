"""Decodificação de sprites CSS de preços e cache em disco para a LigaPokémon."""

from __future__ import annotations

import base64
import io
import json
import re
import urllib.request
from pathlib import Path
from typing import Any

from pokemon_tcg.config import EDICOES_DIR

# Faixa PNG (70x15) em base64 contendo os 10 templates exatos (7x15 px) dos dígitos 0..9
SPRITE_TEMPLATES_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAEYAAAAPCAAAAAB8Eub8AAAByklEQVR4nN2TwWoTURSGvyZDYKA4xEkIyb7lUgZxLQ2X0AcQWpgXcECy"
    "CghCVllkFRAKrsqU6QsMWPoGIQRchxLkokVw0xDGGCJC4cKgnGmo4NqFeBb3v/89h//85wyz85O/ESX+QxkHO8Lt7srdjrQmNXg9BFQo"
    "j+mX7q4wtGYZS06I4HRclEzHaO1wpcL0ogdSBMZEjfOJNiYqx/MAlsaFfKV1URDVRhMdgkmPMOOoHE90AX7JmgZPNrdbFdSgVfZnAoXZ"
    "/LI4M1/go9eqDEQvH6uAzH1UZcm116rVP5TW+FT5BuiX93MuTVNsxVEA720HWHM5fAuL+tkwlYpP2SHs331fcyC07C9+r7ghfWRDcZFU"
    "/WSCHR8VNtxX/U0KN8/7ZgLiABphEh8HMok1OH/uPL9ABXKpqJm+UsEUaLdBLcBr5fWZxhrpaNKoNlpp1Uncuu9UWbHm8YPMu8wrvhD5q"
    "mkNQzh7vU01F+IfPrO3taRmWnqklCpqSSYm78MY9wUwffPja3ZQGQwGHbcrzJqn7G/mArJcEZVpmpjhrTWHDifnQ7f7YOaau1O83rP5Kb"
    "qYTUKY0jTCVGAb7UWCF7JXTzhu7fxTv+Yv0LW2QDsqJfUAAAAASUVORK5CYII="
)

ARQUIVO_SPRITE_CACHE_PADRAO = EDICOES_DIR / "sprite_cache.json"

# Mapeamento verificado ao vivo na LigaPokémon (Skiploom 002/193 — 05/12/2026)
SPRITE_CACHE_INICIAL: dict[str, dict[str, str]] = {
    "https://repositorio.sbrauble.com/arquivos/up/comp/imgnum/files/img/260422vXlRp56l15y037f1zz0kg6m5nx0oie.jpg": {
        "-424px -23px": "0",
        "-208px -65px": "1",
        "-32px -44px": "2",
        "-280px -23px": "3",
        "-392px -23px": "4",
        "-200px -65px": "5",
        "-584px -2px": "6",
        "-440px -2px": "7",
        "-536px -2px": "8",
        "-544px -65px": "9",
    }
}


def carregar_cache_sprites(
    cache_path: Path = ARQUIVO_SPRITE_CACHE_PADRAO,
) -> dict[str, dict[str, str]]:
    """Carrega o cache de sprites CSS em disco mesclado com os mapas validados."""
    cache = {url: dict(mapa) for url, mapa in SPRITE_CACHE_INICIAL.items()}
    if cache_path.exists():
        try:
            salvo = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(salvo, dict):
                for url, mapa in salvo.items():
                    if isinstance(mapa, dict):
                        cache.setdefault(url, {}).update(
                            {str(k): str(v) for k, v in mapa.items()}
                        )
        except Exception:
            pass
    return cache


def salvar_cache_sprites(
    cache: dict[str, dict[str, str]],
    cache_path: Path = ARQUIVO_SPRITE_CACHE_PADRAO,
) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(cache, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _preparar_imagem_ocr(img: Any, escala: int = 5) -> Any:
    """Converte recorte pequeno (7x15) em imagem ampliada de alto contraste para OCR."""
    from PIL import Image, ImageOps

    cinza = img.convert("L")
    l, a = cinza.size
    ampliada = cinza.resize((l * escala, a * escala), Image.Resampling.NEAREST)
    return ImageOps.expand(ampliada, border=16, fill=255)


def _reconhecer_texto_ocr(img_pil: Any, psm: int = 10) -> str:
    """Tenta OCR leve com pytesseract ou easyocr; retorna string de dígitos."""
    try:
        import pytesseract

        cfg = f"--psm {psm} -c tessedit_char_whitelist=0123456789,"
        txt = pytesseract.image_to_string(img_pil, config=cfg)
        return re.sub(r"[^0-9,]", "", txt or "")
    except Exception:
        pass

    try:
        import easyocr
        import numpy as np

        if not hasattr(_reconhecer_texto_ocr, "_reader"):
            _reconhecer_texto_ocr._reader = easyocr.Reader(["pt"], gpu=False, verbose=False)
        res = _reconhecer_texto_ocr._reader.readtext(
            np.array(img_pil),
            allowlist="0123456789,",
            detail=0,
        )
        return re.sub(r"[^0-9,]", "", "".join(res))
    except Exception:
        return ""


def _carregar_templates_digitos() -> dict[str, Any]:
    """Carrega os 10 templates 7x15 px (dígitos '0'..'9') em escala de cinza."""
    import numpy as np
    from PIL import Image

    strip = Image.open(io.BytesIO(base64.b64decode(SPRITE_TEMPLATES_B64))).convert("L")
    return {
        str(i): np.array(strip.crop((i * 7, 0, i * 7 + 7, 15)), dtype=float)
        for i in range(10)
    }


def _baixar_imagem_sprite(page: Any, sprite_url: str) -> Any:
    """Baixa a folha sprite imgnum enviando Referer da LigaPokémon."""
    from PIL import Image

    headers = {
        "Referer": "https://www.ligapokemon.com.br/",
        "User-Agent": "Mozilla/5.0",
    }
    try:
        resp = page.context.request.get(sprite_url, headers=headers, timeout=15000)
        if resp.ok:
            return Image.open(io.BytesIO(resp.body())).convert("L")
    except Exception:
        pass

    req = urllib.request.Request(sprite_url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as r:
        return Image.open(io.BytesIO(r.read())).convert("L")


def calibrar_sprite_via_ocr(
    page: Any,
    sprite_url: str,
    ofertas_filtradas: list[dict[str, Any]],
    cache_sprites: dict[str, dict[str, str]],
    cache_path: Path = ARQUIVO_SPRITE_CACHE_PADRAO,
) -> dict[str, str]:
    """Mapeia `background-position -> dígito` via template matching 7x15 (e OCR como fallback)."""
    mapa = cache_sprites.setdefault(sprite_url, {})
    posicoes_usadas = {
        tok
        for item in ofertas_filtradas
        for tok in (item.get("sprite_tokens") or [])
        if tok != "V"
    }
    pendentes = [pos for pos in posicoes_usadas if pos not in mapa]
    if not pendentes:
        return mapa

    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        print("   [SPRITE][ERRO] Pillow/numpy não instalados para decodificar sprite CSS.")
        return mapa

    try:
        sheet_img = _baixar_imagem_sprite(page, sprite_url)
        templates = _carregar_templates_digitos()
        for pos in list(pendentes):
            m = re.match(r"^(-?\d+)px\s+(-?\d+)px$", pos.strip())
            if not m:
                continue
            x = abs(int(m.group(1)))
            y = abs(int(m.group(2)))
            crop = np.array(sheet_img.crop((x, y, x + 7, y + 15)), dtype=float)
            melhor_erro, melhor_dig = min(
                (float(np.mean(np.abs(crop - tmpl))), dig)
                for dig, tmpl in templates.items()
            )
            if melhor_erro < 5.0:
                mapa[pos] = melhor_dig
            else:
                digito = _reconhecer_texto_ocr(
                    _preparar_imagem_ocr(Image.fromarray(crop.astype("uint8")), escala=6),
                    psm=10,
                )
                if len(digito) == 1 and digito.isdigit():
                    mapa[pos] = digito
    except Exception as exc:
        print(f"   [SPRITE][AVISO] Falha ao baixar/decodificar folha sprite: {exc}")

    pendentes = [pos for pos in posicoes_usadas if pos not in mapa]
    if pendentes:
        for item in ofertas_filtradas:
            tokens_digitos = [t for t in (item.get("sprite_tokens") or []) if t != "V"]
            if not tokens_digitos:
                continue
            loc = page.locator(f"#mpline_1_{item['id']} .price .new-price.price-with-image")
            try:
                if loc.count() == 0 or not loc.first.is_visible():
                    continue
                png_bytes = loc.first.screenshot()
                el_img = Image.open(io.BytesIO(png_bytes))
                texto_ocr = _reconhecer_texto_ocr(_preparar_imagem_ocr(el_img, escala=4), psm=7)
                digitos_lidos = re.sub(r"[^0-9]", "", texto_ocr)
                if len(digitos_lidos) == len(tokens_digitos):
                    for pos, dig in zip(tokens_digitos, digitos_lidos):
                        mapa[pos] = dig
                    if all(pos in mapa for pos in posicoes_usadas):
                        break
            except Exception:
                continue

    faltantes_finais = [pos for pos in posicoes_usadas if pos not in mapa]
    if faltantes_finais:
        print(
            f"   [SPRITE][AVISO] Sem mapeamento para backgroundPosition(s): "
            f"{', '.join(faltantes_finais)}."
        )

    if mapa:
        salvar_cache_sprites(cache_sprites, cache_path)
    return mapa


def decodificar_preco_sprite_tokens(
    sprite_tokens: list[str] | None,
    mapa_pos_digito: dict[str, str],
) -> tuple[float | None, str | None]:
    """Reconstrói float BRL a partir de `backgroundPosition` extraídos via getComputedStyle."""
    if not sprite_tokens:
        return None, "sprite_tokens vazio no DOM"
    caracteres: list[str] = []
    for tok in sprite_tokens:
        if tok == "V":
            caracteres.append(".")
            continue
        digito = mapa_pos_digito.get(tok)
        if digito is None:
            return None, f"backgroundPosition '{tok}' sem dígito mapeado"
        caracteres.append(digito)
    try:
        valor = float("".join(caracteres))
        return (valor, None) if valor > 0 else (None, "valor decodificado <= 0")
    except ValueError:
        return None, f"falha ao converter '{''.join(caracteres)}' em float"
