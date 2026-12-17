"""Orquestrador principal do Módulo de Valuation e Histórico Temporal."""

from __future__ import annotations

import argparse
import csv
import ctypes
import json
import logging
import re
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .config import ValuationConfig
from .scraper_valuation import (
    LigaSummaryFetcher,
    MockLigaSummaryFetcher,
    PlaywrightLigaSummaryFetcher,
    ScrapeTarget,
    ValuationScraperWorker,
)
from .storage import (
    CachedPrice,
    ValuationCacheDB,
    compute_historical_comparison,
    save_consolidated_csv,
    save_granular_parquet,
)
from .variant_mapper import (
    build_cache_key,
    build_card_uid,
    classify_price_tier,
    map_variant,
    resolve_liga_set_code,
    resolve_total_base,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("valuation")


@dataclass
class CollectionCard:
    """Carta consolidada do snapshot do pkmn.gg com quantidade possuída > 0."""

    card_uid: str
    set_code: str
    set_name: str
    numero: str
    total_base: str
    nome: str
    raridade: str
    variante_pkmn: str
    variante_liga: str
    extras_code: int | None
    quantidade_possuida: int
    cache_key: str
    single_variant: bool = False


_SINGLE_VARIANT_RARITIES = {
    "illustration rare",
    "special illustration rare",
    "hyper rare",
    "ultra rare",
    "double rare",
    "shiny ultra rare",
    "ace spec rare",
    "black white rare",
    "mega hyper rare",
}


def _parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parse_owned(row: dict[str, Any]) -> int:
    """Extrai quantidade possuída a partir de `owned`/`quantidade_possuida` ou `Status_pkmn`."""
    if "owned" in row or "quantidade_possuida" in row:
        return _parse_int(row.get("owned", row.get("quantidade_possuida", 0)))

    status = str(row.get("Status_pkmn", row.get("status_pkmn", ""))).strip().lower()
    if status in {"obtida", "owned", "sim", "true", "1"}:
        return 1
    return 0


def _extract_set_info(row: dict[str, Any]) -> tuple[str, str]:
    """Extrai `(set_code, set_name)` suportando `Edicao` no formato `Paldea Evolved (PAL)`."""
    raw_edicao = str(row.get("Edicao", row.get("edicao", row.get("set_name", "")))).strip()
    raw_code = str(row.get("set_code", row.get("sigla_edicao", ""))).strip().upper()

    if not raw_code and raw_edicao:
        match = re.search(r"\(([^()]+)\)\s*$", raw_edicao)
        if match:
            raw_code = match.group(1).strip().upper()
            set_name = raw_edicao[: match.start()].strip()
            return raw_code, set_name

    set_name = raw_edicao or raw_code
    set_code = raw_code or raw_edicao.upper()
    return set_code, set_name


def load_collection_snapshot(snapshot_path: Path) -> list[CollectionCard]:
    """
    Lê o snapshot da coleção (JSON ou CSV) filtrando `owned > 0`
    e deduplica por `(set_code, card_number, variant)`.
    """
    path = Path(snapshot_path)
    if not path.exists():
        raise FileNotFoundError(f"Snapshot não encontrado: {path}")

    raw_rows: list[dict[str, Any]]
    if path.suffix.lower() == ".json":
        with path.open("r", encoding="utf-8") as f:
            payload = json.load(f)
        raw_rows = payload if isinstance(payload, list) else payload.get("cards", [])
    elif path.suffix.lower() == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            raw_rows = list(csv.DictReader(f))
    else:
        raise ValueError(f"Formato de snapshot não suportado: {path.suffix} (use .json ou .csv)")

    # Primeira passada: identifica quantas variantes existem para cada carta no snapshot
    variants_per_card: dict[tuple[str, str], set[str]] = {}
    for row in raw_rows:
        set_code, _ = _extract_set_info(row)
        numero = str(row.get("card_number", row.get("numero", row.get("Numero_Carta", "")))).strip()
        variante_pkmn = str(row.get("variant", row.get("variante_pkmn", row.get("Variante", "normal")))).strip()
        if set_code and numero:
            variants_per_card.setdefault((set_code, numero), set()).add(variante_pkmn.lower())

    dedup: dict[tuple[str, str, str], CollectionCard] = {}

    for row in raw_rows:
        owned = _parse_owned(row)
        if owned <= 0:
            continue

        set_code, set_name = _extract_set_info(row)
        numero = str(row.get("card_number", row.get("numero", row.get("Numero_Carta", "")))).strip()
        raw_total = str(row.get("total_base", "")).strip()
        total_base = resolve_total_base(set_code, raw_total)
        nome = str(row.get("name", row.get("nome", row.get("Nome_Carta", "")))).strip()
        raridade = str(row.get("rarity", row.get("raridade", row.get("Raridade", "Desconhecida")))).strip()
        variante_pkmn = str(row.get("variant", row.get("variante_pkmn", row.get("Variante", "normal")))).strip()

        is_single = (
            len(variants_per_card.get((set_code, numero), set())) == 1
            or raridade.lower() in _SINGLE_VARIANT_RARITIES
        )

        mapping = map_variant(variante_pkmn)
        dedup_key = (set_code, numero, mapping.variante_liga.lower())

        if dedup_key in dedup:
            dedup[dedup_key].quantidade_possuida += owned
            continue

        dedup[dedup_key] = CollectionCard(
            card_uid=build_card_uid(set_code, numero, mapping.variante_pkmn),
            set_code=set_code,
            set_name=set_name,
            numero=numero,
            total_base=total_base,
            nome=nome,
            raridade=raridade,
            variante_pkmn=mapping.variante_pkmn,
            variante_liga=mapping.variante_liga,
            extras_code=mapping.extras_code,
            quantidade_possuida=owned,
            cache_key=build_cache_key(set_code, numero, mapping.variante_liga),
            single_variant=is_single,
        )

    cards = list(dedup.values())
    logger.info("Snapshot carregado: %d cartas únicas (owned > 0).", len(cards))
    return cards


def _format_duration(seconds: float) -> str:
    """Formata segundos em string legível (ex.: 2h 15m 10s)."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes > 0:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def _refresh_windows_sleep_guard() -> None:
    """Reforça ao Windows que o sistema deve permanecer ativo durante a execução."""
    if sys.platform != "win32":
        return
    try:
        # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
    except Exception:
        pass


@contextmanager
def _prevent_windows_sleep():
    """Impede que o Windows entre em suspensão (modo dormir) durante a execução."""
    if sys.platform != "win32":
        yield
        return

    _refresh_windows_sleep_guard()
    logger.info("Modo de suspensão do Windows desativado temporariamente durante a coleta.")
    try:
        yield
    finally:
        try:
            # ES_CONTINUOUS (restaura política padrão de energia)
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        except Exception:
            pass


def _print_terminal_summary(
    data_coleta: str,
    df_today: Any,
    comparison: dict[str, Any] | None,
) -> None:
    """Exibe resumo financeiro e variação temporal no terminal."""
    total_medio = float(df_today["valor_total_medio"].sum())
    total_minimo = float(df_today["valor_total_minimo"].sum())
    total_unidades = int(df_today["quantidade_possuida"].sum())
    qtd_unicas = int(len(df_today))
    qtd_sem_estoque = int((df_today["status_coleta"] == "SEM_ESTOQUE").sum())
    qtd_fallback = int((df_today["status_coleta"] == "FALLBACK_NORMAL").sum())

    print("\n" + "=" * 68)
    print(f"  VALUATION POKÉMON TCG — DATA DA COLETA: {data_coleta}")
    print("=" * 68)
    print(f"  Cartas únicas: {qtd_unicas} | Unidades totais: {total_unidades}")
    print(
        f"  Cobertura: {qtd_unicas - qtd_sem_estoque}/{qtd_unicas} precificadas "
        f"(Fallback Normal: {qtd_fallback} | Sem Estoque: {qtd_sem_estoque})"
    )
    print(f"  Valor Total Atual (Médio) : R$ {total_medio:,.2f}")
    print(f"  Valor Total Atual (Mínimo): R$ {total_minimo:,.2f}")

    if comparison is None:
        print("  Variação histórica: Primeira coleta registrada (sem base anterior).")
    else:
        sinal = "+" if comparison["diff_brl"] >= 0 else ""
        print(
            f"  Variação vs {comparison['prev_date']}: "
            f"{sinal}R$ {comparison['diff_brl']:,.2f} ({sinal}{comparison['diff_pct']:.2f}%)"
        )
        gainers = comparison.get("top_gainers") or []
        if gainers:
            print("\n  Top 5 Cartas que Mais Valorizaram:")
            for idx, item in enumerate(gainers, start=1):
                print(
                    f"    {idx}. {item['nome']} ({item['set_code']} #{item['numero']} - {item['variante_liga']}): "
                    f"R$ {item['preco_unitario_medio_prev']:.2f} -> R$ {item['preco_unitario_medio_curr']:.2f} "
                    f"(+R$ {item['delta_total']:.2f} / +{item['delta_pct']:.1f}%)"
                )
        else:
            print("\n  Top 5 Valorizações: Nenhuma carta apresentou alta desde o último registro.")
    print("=" * 68 + "\n")


def _flush_analytics(
    cards: list[CollectionCard],
    cached_map: dict[str, CachedPrice],
    cfg: ValuationConfig,
    coleta_str: str,
) -> Any | None:
    """Gera/atualiza Parquet e CSV apenas com as cartas já precificadas até o momento."""
    granular_rows: list[dict[str, Any]] = []
    for card in cards:
        price_info = cached_map.get(card.cache_key)
        if price_info is None:
            continue
        qtd = card.quantidade_possuida
        p_med = round(price_info.preco_medio, 2)
        p_min = round(price_info.preco_minimo, 2)

        granular_rows.append(
            {
                "data_coleta": coleta_str,
                "card_uid": card.card_uid,
                "set_code": card.set_code,
                "set_name": card.set_name,
                "numero": card.numero,
                "nome": card.nome,
                "raridade": card.raridade,
                "variante_pkmn": card.variante_pkmn,
                "variante_liga": card.variante_liga,
                "quantidade_possuida": qtd,
                "preco_unitario_medio": p_med,
                "preco_unitario_minimo": p_min,
                "valor_total_medio": round(qtd * p_med, 2),
                "valor_total_minimo": round(qtd * p_min, 2),
                "faixa_valor": classify_price_tier(p_med, price_info.status_coleta),
                "status_coleta": price_info.status_coleta,
            }
        )

    if not granular_rows:
        return None

    df_today = save_granular_parquet(granular_rows, cfg.parquet_path, coleta_str)
    save_consolidated_csv(df_today, cfg.consolidated_csv_path, coleta_str)
    return df_today


def run_pipeline(
    snapshot_path: Path,
    config: ValuationConfig | None = None,
    fetcher: LigaSummaryFetcher | None = None,
    data_coleta: str | None = None,
) -> dict[str, Any]:
    """Executa o pipeline completo de valuation de forma idempotente e resiliente."""
    with _prevent_windows_sleep():
        return _run_pipeline_impl(snapshot_path, config=config, fetcher=fetcher, data_coleta=data_coleta)


def _run_pipeline_impl(
    snapshot_path: Path,
    config: ValuationConfig | None = None,
    fetcher: LigaSummaryFetcher | None = None,
    data_coleta: str | None = None,
) -> dict[str, Any]:
    cfg = config or ValuationConfig()
    coleta_str = data_coleta or date.today().isoformat()

    cards = load_collection_snapshot(snapshot_path)
    if not cards:
        raise ValueError("Nenhuma carta com owned > 0 encontrada no snapshot.")

    cache_db = ValuationCacheDB(cfg.db_path)
    cached_map = cache_db.get_valid_prices(
        [c.cache_key for c in cards],
        ttl_hours=cfg.cache_ttl_hours,
    )

    pending = sorted(
        (c for c in cards if c.cache_key not in cached_map),
        key=lambda c: (c.set_code, c.numero, c.variante_liga),
    )
    logger.info(
        "Cache SQLite (TTL=%dh): %d hits | %d pendentes para scraping.",
        cfg.cache_ttl_hours,
        len(cached_map),
        len(pending),
    )

    # Já salva os arquivos analíticos no início caso haja hits válidos no cache
    df_today = _flush_analytics(cards, cached_map, cfg, coleta_str)

    if pending:
        active_fetcher = fetcher
        if active_fetcher is None:
            raise RuntimeError(
                "Nenhum fetcher configurado para os cache misses. "
                "Conecte PlaywrightLigaSummaryFetcher ou execute com --mock para teste."
            )

        avg_jitter = (cfg.delay_min_sec + cfg.delay_max_sec) / 2.0
        overhead_sec = 0.0 if isinstance(active_fetcher, MockLigaSummaryFetcher) else 1.5
        est_total_sec = len(pending) * (avg_jitter + overhead_sec)
        logger.info(
            "Estimativa inicial de conclusão: %s (~%.1fs/carta para %d cartas pendentes).",
            _format_duration(est_total_sec),
            avg_jitter + overhead_sec,
            len(pending),
        )

        worker = ValuationScraperWorker(active_fetcher, cfg)
        batch_buffer: list[CachedPrice] = []
        t_start = time.monotonic()

        for idx, card in enumerate(pending, start=1):
            _refresh_windows_sleep_guard()
            target = ScrapeTarget(
                set_code=card.set_code,
                card_number=card.numero,
                card_name=card.nome,
                variante_liga=card.variante_liga,
                extras_code=card.extras_code,
                total_base=card.total_base,
                single_variant=card.single_variant,
                liga_set_code=resolve_liga_set_code(card.set_code),
            )
            res = worker.fetch_price_with_fallback(target)
            cached_item = CachedPrice(
                cache_key=card.cache_key,
                set_code=card.set_code,
                card_number=card.numero,
                variante_liga=card.variante_liga,
                preco_medio=res.preco_medio,
                preco_minimo=res.preco_minimo,
                status_coleta=res.status_coleta,
                is_fallback=res.is_fallback,
                updated_at=datetime.now(timezone.utc).isoformat(),
            )
            cached_map[card.cache_key] = cached_item
            batch_buffer.append(cached_item)

            if len(batch_buffer) >= cfg.batch_size:
                cache_db.upsert_batch(batch_buffer)
                df_today = _flush_analytics(cards, cached_map, cfg, coleta_str)
                elapsed = time.monotonic() - t_start
                rate = elapsed / idx
                eta = rate * (len(pending) - idx)
                logger.info(
                    "Lote salvo no SQLite + Parquet/CSV (%d/%d - %.1f%% | ETA restante: %s).",
                    idx,
                    len(pending),
                    (idx / len(pending)) * 100.0,
                    _format_duration(eta),
                )
                batch_buffer.clear()

        if batch_buffer:
            cache_db.upsert_batch(batch_buffer)
            df_today = _flush_analytics(cards, cached_map, cfg, coleta_str)
            logger.info("Lote final salvo no SQLite + Parquet/CSV (%d/%d concluídas).", len(pending), len(pending))

    if df_today is None:
        df_today = _flush_analytics(cards, cached_map, cfg, coleta_str)

    comparison = compute_historical_comparison(cfg.parquet_path, df_today, coleta_str, top_n=5)

    _print_terminal_summary(coleta_str, df_today, comparison)
    return {
        "data_coleta": coleta_str,
        "total_cartas": int(len(df_today)),
        "comparison": comparison,
    }


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Pipeline de Valuation e Histórico Pokémon TCG")
    parser.add_argument("--snapshot", required=True, type=Path, help="Caminho do snapshot (.json ou .csv)")
    parser.add_argument("--ttl-hours", type=int, default=72, help="TTL do cache SQLite em horas (padrão: 72 = 3 dias)")
    parser.add_argument("--batch-size", type=int, default=10, help="Tamanho do lote de commit no SQLite/Parquet/CSV (padrão: 10)")
    parser.add_argument("--date", type=str, default=None, help="Data da coleta YYYY-MM-DD (padrão: hoje)")
    parser.add_argument("--mock", action="store_true", help="Usa fetcher simulado (sem abrir navegador)")
    return parser


def main() -> None:
    args = _build_cli().parse_args()
    cfg = ValuationConfig(
        cache_ttl_hours=args.ttl_hours,
        batch_size=args.batch_size,
    )

    if args.mock:
        # Em modo mock, reduzimos o jitter para validação rápida
        cfg = ValuationConfig(
            cache_ttl_hours=args.ttl_hours,
            batch_size=args.batch_size,
            delay_min_sec=0.01,
            delay_max_sec=0.02,
        )
        run_pipeline(args.snapshot, config=cfg, fetcher=MockLigaSummaryFetcher(), data_coleta=args.date)
        return

    # Conexão real via Playwright CDP (mesmo padrão do rastrear_colecao.py)
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cfg.cdp_endpoint)
        context = browser.contexts[0]
        page = context.new_page()
        try:
            fetcher = PlaywrightLigaSummaryFetcher(page=page, pause_timeout_sec=cfg.pause_timeout_sec)
            run_pipeline(args.snapshot, config=cfg, fetcher=fetcher, data_coleta=args.date)
        finally:
            page.close()


if __name__ == "__main__":
    main()
