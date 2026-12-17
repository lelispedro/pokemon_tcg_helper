"""Utilitários e filtros compartilhados da LigaPokémon (`window.cards_stock` e UI)."""

from __future__ import annotations

# Checkboxes padrão na UI da LigaPokémon: Português (#field_6_7), NM (#field_5_1), SP (#field_5_2)
SELETORES_UI_BASE_LIGA: tuple[str, ...] = ("#field_6_7", "#field_5_1", "#field_5_2")


def resolver_seletor_variante_liga(variante: str) -> str | None:
    """Mapeia o nome da variante para o seletor de checkbox correspondente na LigaPokémon."""
    v = (variante or "").strip().lower()
    if v == "normal":
        return "#field_4_0"
    if v in {"holofoil", "foil"}:
        return "#field_4_1"
    if v == "reverse foil" or "energy" in v:
        return "#field_4_2"
    if v == "master ball":
        return "#field_4_14"
    if v == "poke ball" or "ball" in v or "rocket" in v:
        return "#field_4_15"
    return None


def seletores_ui_para_variante(variante: str) -> list[str]:
    """Retorna a lista de seletores CSS (idioma, conservação e variante) para marcar na UI."""
    seletores = list(SELETORES_UI_BASE_LIGA)
    seletor_variante = resolver_seletor_variante_liga(variante)
    if seletor_variante:
        seletores.append(seletor_variante)
    return seletores


# Função JS reutilizável para validar `item.extras` de `window.cards_stock`
JS_EXTRAS_COMPATIVEL = r"""
const extrasCompativel = (extras, variante, permitirNormalNoHolo) => {
    if (!variante) return true;
    const ex = Number(extras || 0);
    const vLower = String(variante || '').trim().toLowerCase();
    if (vLower === 'normal') return ex === 0;
    if (vLower === 'reverse foil' || vLower.includes('energy')) {
        return ex > 0 && ex % 3 === 0 && ex % 43 !== 0 && ex % 47 !== 0;
    }
    if (vLower === 'holofoil' || vLower === 'foil') {
        const ehFoil = ex > 0 && ex % 2 === 0 && ex % 43 !== 0 && ex % 47 !== 0;
        return permitirNormalNoHolo ? (ehFoil || ex === 0) : ehFoil;
    }
    if (vLower === 'master ball') return ex > 0 && ex % 43 === 0;
    if (vLower === 'poke ball' || vLower.includes('ball') || vLower.includes('rocket')) {
        return ex > 0 && ex % 47 === 0;
    }

    // Fallback dinâmico via window.screenfilter.extras caso surja outro padrão na coleção
    const extrasMeta = Object.values(window.screenfilter?.extras || {});
    const vNorm = vLower.replace(/[^a-z0-9]/g, '');
    const match = extrasMeta.find(m => {
        const lNorm = String(m?.label || '').toLowerCase().replace(/[^a-z0-9]/g, '');
        return lNorm && (lNorm === vNorm || lNorm.includes(vNorm) || vNorm.includes(lNorm));
    });
    if (match && Number(match.id) > 0) {
        return ex > 0 && ex % Number(match.id) === 0;
    }
    return false;
};
"""

# Função JS reutilizável para extrair preço texto ou tokens de sprite CSS de um anúncio
JS_EXTRAIR_PRECO_E_SPRITE = r"""
const extrairPrecoESprite = (item, spriteUrlRef) => {
    let precoTexto = null;
    let spriteTokens = null;

    if (item.precoFinal != null && item.precoFinal !== '') {
        precoTexto = parseFloat(String(item.precoFinal).replace(',', '.'));
    } else if (item.preco != null && item.preco !== '') {
        precoTexto = parseFloat(String(item.preco).replace(',', '.'));
    } else {
        const row = document.getElementById(`mpline_1_${item.id}`);
        const priceEl = row?.querySelector('.price .new-price');
        if (priceEl && !priceEl.classList.contains('price-with-image')) {
            const txt = priceEl.textContent.replace(/[^0-9,.-]/g, '').replace(',', '.');
            const parsed = parseFloat(txt);
            if (!Number.isNaN(parsed) && parsed > 0) precoTexto = parsed;
        } else if (priceEl && priceEl.classList.contains('price-with-image')) {
            const tokens = [];
            for (const ch of Array.from(priceEl.children)) {
                if (ch.classList.contains('imgnum-monet')) continue;
                const cs = getComputedStyle(ch);
                const bgImg = cs.backgroundImage || '';
                if (bgImg.includes('v2.png') || parseFloat(cs.width) <= 4) {
                    tokens.push('V');
                    continue;
                }
                if (bgImg.includes('imgnum')) {
                    if (!spriteUrlRef.url) {
                        const m = bgImg.match(/url\(["']?([^"')]+)["']?\)/);
                        if (m) spriteUrlRef.url = m[1].startsWith('//') ? 'https:' + m[1] : m[1];
                    }
                    tokens.push(cs.backgroundPosition.trim());
                }
            }
            if (tokens.length > 0) spriteTokens = tokens;
        }
    }
    return { precoTexto, spriteTokens };
};
"""

# Script JS unificado para coletar ofertas filtradas de `window.cards_stock` (rastreador e valuation)
JS_COLETAR_OFERTAS_CARDS_STOCK = (
    "({ variante, permitirNormalNoHolo, estadosPreferidos, fallbackOutrasConservacoes, incluirInfoLoja }) => {\n"
    "    if (window.screenfilter && !window.screenfilter.allHtmlCreated) {\n"
    "        window.screenfilter.createAllHtml();\n"
    "    }\n"
    "    const stock = Array.isArray(window.cards_stock) ? window.cards_stock : [];\n"
    "    const stores = window.screenfilter?.stores || {};\n"
    "    const qualMap = { '1': 'M', '2': 'NM', '3': 'SP' };\n"
    + JS_EXTRAS_COMPATIVEL
    + JS_EXTRAIR_PRECO_E_SPRITE
    + r"""
    const basePt = stock.filter(item =>
        String(item.idioma) === '8' &&
        Number(item.is_graded || 0) === 0 &&
        extrasCompativel(item.extras, variante, permitirNormalNoHolo)
    );

    const preferidas = Array.isArray(estadosPreferidos) && estadosPreferidos.length > 0
        ? basePt.filter(item => estadosPreferidos.includes(String(item.qualid)))
        : basePt;

    const filtradas = (fallbackOutrasConservacoes && (!variante || preferidas.length === 0))
        ? basePt
        : preferidas;

    const spriteUrlRef = { url: null };
    const itens = filtradas.map(item => {
        const { precoTexto, spriteTokens } = extrairPrecoESprite(item, spriteUrlRef);
        if (!incluirInfoLoja) {
            return {
                id: item.id,
                loja: String(item.lj_id || ''),
                preco_texto: precoTexto,
                sprite_tokens: spriteTokens,
            };
        }
        const storeInfo = stores[String(item.lj_id)] || stores[item.lj_id] || {};
        const nomeLoja = storeInfo.lj_name || `Loja_${item.lj_id}`;
        const estoque = item.quantFilter != null ? `${item.quantFilter}+` : '1+';
        return {
            id: item.id,
            loja: nomeLoja,
            preco_texto: precoTexto,
            sprite_tokens: spriteTokens,
            idioma: 'Português',
            estado: qualMap[String(item.qualid)] || String(item.qualid),
            estoque,
            p: Number(item.p ?? 9999),
        };
    });

    return {
        spriteUrl: spriteUrlRef.url,
        itens,
    };
}
"""
)

# Script JS unificado para localizar o anúncio ideal de uma loja no `montador.py`
JS_SELECIONAR_OFERTA_LOJA_CARDS_STOCK = (
    "({ lojaAlvo, varianteAlvo, estadoEsperado }) => {\n"
    "    const stock = Array.isArray(window.cards_stock) ? window.cards_stock : [];\n"
    "    const stores = window.screenfilter?.stores || {};\n"
    "    const qualMap = { '2': 'NM', '3': 'SP' };\n"
    "    const alvoNorm = lojaAlvo.trim().toLowerCase();\n"
    + JS_EXTRAS_COMPATIVEL
    + r"""
    const candidatosLoja = [];
    for (const s of stock) {
        const info = stores[String(s.lj_id)] || stores[s.lj_id] || {};
        const nomeLoja = (info.lj_name || '').trim();
        if (nomeLoja.toLowerCase() !== alvoNorm) continue;

        const idiomaOk = String(s.idioma) === '8';
        const estadoStr = qualMap[String(s.qualid)] || String(s.qualid);
        const estadoOk = String(s.qualid) === '2' || String(s.qualid) === '3';
        const gradedOk = Number(s.is_graded || 0) === 0;
        const varianteOk = extrasCompativel(s.extras, varianteAlvo, true);

        candidatosLoja.push({
            id: s.id,
            p: Number(s.p ?? 9999),
            idiomaOk,
            estadoOk,
            estadoStr,
            gradedOk,
            varianteOk,
            hasBtn: Boolean(document.getElementById(`addtocart_${s.id}`)),
        });
    }

    const validos = candidatosLoja.filter(
        c => c.idiomaOk && c.estadoOk && c.gradedOk && c.varianteOk && c.hasBtn
    );
    if (validos.length === 0) {
        return {
            encontrado: false,
            qtdAnunciosLoja: candidatosLoja.length,
            detalheRejeicao: candidatosLoja.slice(0, 3),
        };
    }

    validos.sort((a, b) => {
        const matchA = a.estadoStr === estadoEsperado ? 0 : 1;
        const matchB = b.estadoStr === estadoEsperado ? 0 : 1;
        return (matchA - matchB) || (a.p - b.p);
    });

    return {
        encontrado: true,
        oferta: validos[0],
    };
}
"""
)
