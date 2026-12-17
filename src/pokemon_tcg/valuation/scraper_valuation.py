"""Worker de scraping de preços resumidos na LigaPokémon com jitter, retry e fallback."""

from __future__ import annotations

import logging
import random
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from .config import ValuationConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScrapeTarget:
    """Item deduplicado da fila de scraping."""

    set_code: str
    card_number: str
    card_name: str
    variante_liga: str
    extras_code: int | None
    total_base: str = ""
    single_variant: bool = False
    liga_set_code: str = ""


@dataclass(frozen=True)
class SummaryPriceResult:
    """Resultado consolidado da consulta de Preço Médio e Mínimo na LigaPokémon."""

    preco_medio: float
    preco_minimo: float
    status_coleta: str  # "OK" | "FALLBACK_NORMAL" | "SEM_ESTOQUE"
    is_fallback: bool


class LigaSummaryFetcher(Protocol):
    """Contrato para o adaptador que extrai Preço Médio e Mínimo da página da carta."""

    def fetch_variant_summary(
        self,
        target: ScrapeTarget,
        variante_liga: str,
    ) -> tuple[float | None, float | None]:
        """
        Deve retornar `(preco_medio, preco_minimo)` em BRL para a variante informada.
        Retorne `(None, None)` ou `(0.0, 0.0)` caso não haja estoque ativo.
        """
        ...


class SkipCardException(Exception):
    """Indica que a carta deve ser pulada imediatamente (sem retries ou fallback)."""


def _input_with_timeout(prompt: str, timeout_sec: float = 30.0) -> str | None:
    """Lê entrada do usuário no terminal com timeout (retorna None se expirar)."""
    print(prompt, end="", flush=True)
    deadline = time.monotonic() + timeout_sec

    if sys.platform == "win32":
        import msvcrt

        chars: list[str] = []
        while time.monotonic() < deadline:
            if msvcrt.kbhit():
                ch = msvcrt.getwche()
                if ch in ("\r", "\n"):
                    print()
                    return "".join(chars).strip().lower()
                if ch == "\b":
                    if chars:
                        chars.pop()
                    continue
                chars.append(ch)
            time.sleep(0.1)
        print()
        return None

    import select

    ready, _, _ = select.select([sys.stdin], [], [], max(0.0, timeout_sec))
    if ready:
        return sys.stdin.readline().strip().lower()
    return None


class PlaywrightLigaSummaryFetcher:
    """
    Adaptador conectado ao Chrome via CDP que reutiliza a resolução de página
    e decodificação de sprites CSS de `rastrear_colecao.py`.
    """

    def __init__(
        self,
        page: Any,
        sprite_decoder_fn: Callable[[list[str] | None, dict[str, str]], tuple[float | None, str | None]] | None = None,
        sprite_cache: dict[str, dict[str, str]] | None = None,
        pause_timeout_sec: float = 30.0,
    ) -> None:
        self.page = page
        self.sprite_decoder_fn = sprite_decoder_fn
        self.sprite_cache = sprite_cache
        self.pause_timeout_sec = pause_timeout_sec
        self._sprites_logadas: set[str] = set()
        self._last_card_key: tuple[str, str] | None = None
        self._last_url: str | None = None
        self._pause_patched = False

    def _ensure_timeout_pause_handler(self, rc: Any) -> None:
        """Substitui o input() bloqueante do rastrear_colecao por leitura com timeout de 30s."""
        if self._pause_patched:
            return
        timeout_sec = self.pause_timeout_sec

        def _aguardar_com_timeout(page: Any, motivo: str, contexto_carta: str, url: str) -> str:
            print("\a", end="", flush=True)
            print(f"\n{motivo}")
            print("=" * 78)
            print("⚠️  INTERVENÇÃO MANUAL NECESSÁRIA NA LIGAPOKÉMON!")
            print(f"Carta em andamento: {contexto_carta}")
            print(f"URL atual: {url}")
            print(f"Condição: {motivo}")
            print(f"Timeout automático: {int(timeout_sec)}s (sem resposta -> pula a carta)")
            print("-" * 78)
            print("  [c] ou ENTER : Tentar novamente | [m] : Manual | [p] : Pular | [s] : Sair")
            print("=" * 78)

            deadline = time.monotonic() + timeout_sec
            while time.monotonic() < deadline:
                restante = max(1.0, deadline - time.monotonic())
                resp = _input_with_timeout(
                    f"Escolha [c / m / p / s] ({int(restante)}s): ",
                    timeout_sec=restante,
                )
                if resp is None:
                    break
                if resp in {"s", "sair"}:
                    raise rc.UserAbortException("Execução encerrada pelo usuário durante intervenção manual.")
                if resp in {"p", "pular"}:
                    return "pular"
                if resp in {"m", "manual"}:
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=5000)
                        has_stock = page.evaluate("() => typeof window.cards_stock !== 'undefined'")
                    except Exception:
                        has_stock = False
                    if has_stock:
                        return "manual"
                    print("[AVISO] Página da carta ainda não carregada (cards_stock ausente).")
                    continue
                if resp in {"", "c", "continuar"}:
                    return "continuar"

            logger.warning(
                "Timeout de %.0fs sem resposta manual para %s. Pulando carta automaticamente.",
                timeout_sec,
                contexto_carta,
            )
            return "pular"

        rc._aguardar_resolucao_humana = _aguardar_com_timeout
        self._pause_patched = True

    def fetch_variant_summary(
        self,
        target: ScrapeTarget,
        variante_liga: str,
    ) -> tuple[float | None, float | None]:
        """
        Abre a página da carta na LigaPokémon (reaproveitando a aba se for fallback da mesma carta)
        e extrai Preço Médio e Preço Mínimo em BRL para a variante equivalente.
        """
        from pokemon_tcg.faltantes import rastreador as rc

        self._ensure_timeout_pause_handler(rc)

        if self.sprite_cache is None:
            self.sprite_cache = rc._carregar_cache_sprites()

        variante_rc = "Holofoil" if variante_liga.lower() == "foil" else variante_liga
        liga_ed = target.liga_set_code or target.set_code
        carta_rc = rc.CartaFaltante(
            edicao=target.set_code,
            edicao_slug=target.set_code.lower(),
            sigla_edicao=liga_ed,
            numero=target.card_number,
            total_base=target.total_base,
            nome=target.card_name,
            variante_necessaria=variante_rc,
            tem_versao_normal=(variante_rc.lower() != "normal"),
            preco_usd=None,
        )

        card_key = (target.set_code, target.card_number)
        if self._last_card_key == card_key and self._last_url:
            url_carta = self._last_url
        else:
            contexto = f"{target.set_code} #{target.card_number} - {target.card_name} ({variante_rc})"
            url_carta = rc._resolver_pagina_carta_liga(self.page, carta_rc, contexto)
            if not url_carta:
                raise SkipCardException(f"Carta pulada durante resolução: {contexto}")
            self._last_card_key = card_key
            self._last_url = url_carta

        if target.single_variant:
            precos = self._coletar_precos_valuation(rc, variante_rc=None)
        else:
            precos = self._coletar_precos_valuation(rc, variante_rc=variante_rc)

        if not precos:
            return None, None

        preco_minimo = round(min(precos), 2)
        preco_medio = round(sum(precos) / len(precos), 2)
        return preco_medio, preco_minimo

    def _coletar_precos_valuation(self, rc: Any, variante_rc: str | None) -> list[float]:
        """
        Extrai preços em PT-BR (`idioma === '8'`, não graduadas) a partir de `window.cards_stock`
        e decodifica sprites CSS via `rastrear_colecao`.

        - Se `variante_rc` for None (cartas de versão única), aceita qualquer variante/conservação.
        - Se `variante_rc` for informada, prioriza M/NM/SP (`qualid` 1, 2, 3) e, se não houver,
          aceita outras conservações (MP/HP/D) da mesma variante antes de acionar fallback.
        """
        dados = self.page.evaluate(
            """({ variante }) => {
                if (window.screenfilter && !window.screenfilter.allHtmlCreated) {
                    window.screenfilter.createAllHtml();
                }
                const stock = Array.isArray(window.cards_stock) ? window.cards_stock : [];

                const extrasValidos = (extras) => {
                    if (!variante) return true;
                    const ex = Number(extras || 0);
                    const vLower = String(variante).trim().toLowerCase();
                    if (vLower === 'normal') return ex === 0;
                    if (vLower === 'reverse foil' || vLower.includes('energy')) {
                        if (ex > 0 && ex % 3 === 0 && ex % 43 !== 0 && ex % 47 !== 0) return true;
                    }
                    if (vLower === 'holofoil' || vLower === 'foil') {
                        if (ex > 0 && ex % 2 === 0 && ex % 43 !== 0 && ex % 47 !== 0) return true;
                    }
                    if (vLower === 'master ball' && ex > 0 && ex % 43 === 0) return true;
                    if ((vLower === 'poke ball' || vLower.includes('ball') || vLower.includes('rocket')) && ex > 0 && ex % 47 === 0) {
                        return true;
                    }

                    // Checagem dinâmica pelo metadado da própria LigaPokémon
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

                const basePt = stock.filter(item =>
                    String(item.idioma) === '8' &&
                    Number(item.is_graded || 0) === 0 &&
                    extrasValidos(item.extras)
                );

                // Prioriza M/NM/SP (1, 2, 3); se vazio, usa qualquer conservação em PT-BR da mesma variante
                const boas = basePt.filter(item => ['1', '2', '3'].includes(String(item.qualid)));
                const filtradas = (!variante || boas.length === 0) ? basePt : boas;

                let spriteUrl = null;
                const itens = filtradas.map(item => {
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
                                    if (!spriteUrl) {
                                        const m = bgImg.match(/url\\(["']?([^"')]+)["']?\\)/);
                                        if (m) spriteUrl = m[1].startsWith('//') ? 'https:' + m[1] : m[1];
                                    }
                                    tokens.push(cs.backgroundPosition.trim());
                                }
                            }
                            if (tokens.length > 0) spriteTokens = tokens;
                        }
                    }

                    return {
                        id: item.id,
                        loja: String(item.lj_id || ''),
                        preco_texto: precoTexto,
                        sprite_tokens: spriteTokens,
                    };
                });

                return { spriteUrl, itens };
            }""",
            {"variante": variante_rc},
        )

        itens = dados.get("itens") or []
        if not itens:
            return []

        sprite_url = dados.get("spriteUrl")
        mapa_pos_digito: dict[str, str] = {}
        if sprite_url and any(it.get("preco_texto") is None and it.get("sprite_tokens") for it in itens):
            if sprite_url not in self._sprites_logadas:
                em_cache = sprite_url in (self.sprite_cache or {})
                logger.info("[SPRITE] URL detectada: %s (em cache: %s)", sprite_url, "Sim" if em_cache else "Não")
                self._sprites_logadas.add(sprite_url)
            mapa_pos_digito = rc._calibrar_sprite_via_ocr(
                self.page,
                sprite_url,
                itens,
                self.sprite_cache,
            )

        precos: list[float] = []
        for item in itens:
            preco_brl = item.get("preco_texto")
            if preco_brl is None:
                preco_brl, _ = rc._decodificar_preco_sprite_tokens(
                    item.get("sprite_tokens"),
                    mapa_pos_digito,
                )
            if preco_brl is not None and float(preco_brl) > 0:
                precos.append(float(preco_brl))

        return precos


class MockLigaSummaryFetcher:
    """Fetcher simulado determinístico para testes locais e dry-run sem navegador."""

    def fetch_variant_summary(
        self,
        target: ScrapeTarget,
        variante_liga: str,
    ) -> tuple[float | None, float | None]:
        seed = sum(ord(c) for c in f"{target.set_code}-{target.card_number}-{variante_liga}")
        # Simula ~15% de cartas sem estoque na variante especial (forçando fallback para Normal)
        if variante_liga != "Normal" and seed % 7 == 0:
            return None, None
        # Simula ~5% de cartas totalmente sem estoque
        if seed % 19 == 0:
            return 0.0, 0.0

        base_min = round(0.25 + (seed % 85) * 0.65, 2)
        base_avg = round(base_min * 1.28, 2)
        return base_avg, base_min


class ValuationScraperWorker:
    """Executa consultas na LigaPokémon com jitter, retry e fallback controlado."""

    def __init__(self, fetcher: LigaSummaryFetcher, config: ValuationConfig) -> None:
        self.fetcher = fetcher
        self.config = config

    def _sleep_jitter(self) -> None:
        delay = random.uniform(self.config.delay_min_sec, self.config.delay_max_sec)
        time.sleep(delay)

    def _fetch_with_retry(
        self,
        target: ScrapeTarget,
        variante_liga: str,
    ) -> tuple[float | None, float | None]:
        last_exc: Exception | None = None
        for attempt in range(1, self.config.max_retries + 1):
            try:
                self._sleep_jitter()
                return self.fetcher.fetch_variant_summary(target, variante_liga)
            except (NotImplementedError, SkipCardException):
                raise
            except Exception as exc:
                last_exc = exc
                wait_sec = self.config.retry_backoff_base_sec * (2 ** (attempt - 1))
                logger.warning(
                    "Tentativa %d/%d falhou para %s %s (%s): %s. Aguardando %.1fs.",
                    attempt,
                    self.config.max_retries,
                    target.set_code,
                    target.card_number,
                    variante_liga,
                    exc,
                    wait_sec,
                )
                time.sleep(wait_sec)

        logger.error(
            "Todas as tentativas falharam para %s %s (%s): %s",
            target.set_code,
            target.card_number,
            variante_liga,
            last_exc,
        )
        return None, None

    @staticmethod
    def _normalize_prices(
        preco_medio: float | None,
        preco_minimo: float | None,
    ) -> tuple[float, float] | None:
        """
        Valida se há pelo menos um preço positivo.
        Se o preço médio estiver ausente mas houver mínimo ativo, usa o mínimo como referência.
        """
        med = float(preco_medio) if preco_medio is not None else 0.0
        min_p = float(preco_minimo) if preco_minimo is not None else 0.0

        if min_p <= 0 and med <= 0:
            return None
        if med <= 0 and min_p > 0:
            med = min_p
        if min_p <= 0 and med > 0:
            min_p = med
        return round(med, 2), round(min_p, 2)

    def fetch_price_with_fallback(self, target: ScrapeTarget) -> SummaryPriceResult:
        """
        Consulta a variante exata; se sem estoque, tenta fallback controlado para Normal.
        """
        try:
            raw_med, raw_min = self._fetch_with_retry(target, target.variante_liga)
        except SkipCardException as exc:
            logger.warning("%s", exc)
            return SummaryPriceResult(
                preco_medio=0.0,
                preco_minimo=0.0,
                status_coleta="SEM_ESTOQUE",
                is_fallback=False,
            )

        normalized = self._normalize_prices(raw_med, raw_min)
        if normalized is not None:
            return SummaryPriceResult(
                preco_medio=normalized[0],
                preco_minimo=normalized[1],
                status_coleta="OK",
                is_fallback=False,
            )

        # Fallback controlado para versão Normal apenas se não for carta de versão única e a variante original não for Normal
        if not target.single_variant and target.variante_liga.lower() != "normal":
            logger.info(
                "Sem estoque para %s %s (%s). Tentando fallback controlado para Normal.",
                target.set_code,
                target.card_number,
                target.variante_liga,
            )
            fb_med, fb_min = self._fetch_with_retry(target, "Normal")
            fb_norm = self._normalize_prices(fb_med, fb_min)
            if fb_norm is not None:
                return SummaryPriceResult(
                    preco_medio=fb_norm[0],
                    preco_minimo=fb_norm[1],
                    status_coleta="FALLBACK_NORMAL",
                    is_fallback=True,
                )

        return SummaryPriceResult(
            preco_medio=0.0,
            preco_minimo=0.0,
            status_coleta="SEM_ESTOQUE",
            is_fallback=False,
        )
