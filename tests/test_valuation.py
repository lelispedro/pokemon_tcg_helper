"""Testes unitários para o módulo de Valuation."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pokemon_tcg.valuation.config import ValuationConfig
from pokemon_tcg.valuation.run_valuation import load_collection_snapshot
from pokemon_tcg.valuation.scraper_valuation import ScrapeTarget, ValuationScraperWorker
from pokemon_tcg.valuation.storage import CachedPrice, ValuationCacheDB
from pokemon_tcg.valuation.variant_mapper import build_card_uid, classify_price_tier, map_variant, resolve_liga_set_code


class _FakeFetcher:
    def __init__(self, responses: dict[tuple[str, str], tuple[float | None, float | None]]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str]] = []

    def fetch_variant_summary(self, target: ScrapeTarget, variante_liga: str) -> tuple[float | None, float | None]:
        key = (target.card_number, variante_liga)
        self.calls.append(key)
        return self.responses.get(key, (None, None))


class TestValuationModule(unittest.TestCase):
    def test_variant_mapper_and_tiers(self) -> None:
        self.assertEqual(map_variant("reverseHolofoil").variante_liga, "Reverse Foil")
        self.assertEqual(map_variant("holofoil").extras_code, 2)
        self.assertEqual(build_card_uid("pal", "2", "reverseHolofoil"), "PAL-002-reverseholofoil")
        self.assertEqual(classify_price_tier(1.50), "< R$ 2")
        self.assertEqual(classify_price_tier(15.0), "R$ 2 - R$ 20")
        self.assertEqual(classify_price_tier(55.0), "R$ 20 - R$ 100")
        self.assertEqual(classify_price_tier(120.0), "> R$ 100")

    def test_sqlite_cache_ttl_and_batch_upsert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = ValuationCacheDB(Path(tmp) / "cache.db")
            now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
            fresh = CachedPrice("PAL|002|reverse foil", "PAL", "002", "Reverse Foil", 1.2, 0.8, "OK", False, now.isoformat())
            stale = CachedPrice(
                "PAL|013|normal",
                "PAL",
                "013",
                "Normal",
                0.5,
                0.3,
                "OK",
                False,
                (now - timedelta(hours=30)).isoformat(),
            )
            db.upsert_batch([fresh, stale])

            valid = db.get_valid_prices(["PAL|002|reverse foil", "PAL|013|normal"], ttl_hours=24, now_utc=now)
            self.assertIn("PAL|002|reverse foil", valid)
            self.assertNotIn("PAL|013|normal", valid)

    def test_scraper_fallback_and_out_of_stock(self) -> None:
        cfg = ValuationConfig(delay_min_sec=0.0, delay_max_sec=0.0, max_retries=1, retry_backoff_base_sec=0.0)
        fetcher = _FakeFetcher({
            ("002", "Reverse Foil"): (None, None),
            ("002", "Normal"): (1.50, 1.00),
            ("099", "Foil"): (0.0, 0.0),
            ("099", "Normal"): (None, None),
        })
        worker = ValuationScraperWorker(fetcher, cfg)

        res_fb = worker.fetch_price_with_fallback(ScrapeTarget("PAL", "002", "Skiploom", "Reverse Foil", 3))
        self.assertTrue(res_fb.is_fallback)
        self.assertEqual(res_fb.status_coleta, "FALLBACK_NORMAL")
        self.assertEqual(res_fb.preco_medio, 1.50)

        res_oos = worker.fetch_price_with_fallback(ScrapeTarget("PAL", "099", "Test", "Foil", 2))
        self.assertFalse(res_oos.is_fallback)
        self.assertEqual(res_oos.status_coleta, "SEM_ESTOQUE")
        self.assertEqual(res_oos.preco_medio, 0.0)

    def test_snapshot_dedup_and_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "snapshot.json"
            snap.write_text(
                json.dumps([
                    {"set_code": "PAL", "set_name": "Paldea Evolved", "card_number": "002", "name": "Skiploom", "rarity": "Uncommon", "variant": "reverseHolofoil", "owned": 2},
                    {"set_code": "PAL", "set_name": "Paldea Evolved", "card_number": "002", "name": "Skiploom", "rarity": "Uncommon", "variant": "reverseHolofoil", "owned": 1},
                    {"set_code": "PAL", "set_name": "Paldea Evolved", "card_number": "013", "name": "Sprigatito", "rarity": "Common", "variant": "normal", "owned": 0},
                ]),
                encoding="utf-8",
            )
            cards = load_collection_snapshot(snap)
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0].quantidade_possuida, 3)

    def test_snapshot_pkmn_csv_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "snapshot_pkmn.csv"
            snap.write_text(
                "timestamp_coleta,Edicao,Numero_Carta,Nome_Carta,Variante,Status_pkmn\n"
                "2026-12-07 20:36:47,Paldea Evolved (PAL),001,Hoppip,Normal,Obtida\n"
                "2026-12-07 20:36:47,Paldea Evolved (PAL),001,Hoppip,Reverse Foil,Faltante\n"
                "2026-12-07 20:36:47,Paldea Evolved (PAL),194,Heracross,Holofoil,Obtida\n"
                "2026-12-07 20:36:47,Scarlet & Violet (SVI),087,Shuppet,Normal,Obtida\n",
                encoding="utf-8",
            )
            cards = load_collection_snapshot(snap)
            self.assertEqual(len(cards), 3)
            by_uid = {c.card_uid: c for c in cards}
            self.assertEqual(by_uid["PAL-001-normal"].set_code, "PAL")
            self.assertEqual(by_uid["PAL-001-normal"].total_base, "193")
            self.assertFalse(by_uid["PAL-001-normal"].single_variant)
            self.assertTrue(by_uid["PAL-194-holofoil"].single_variant)
            self.assertEqual(by_uid["SVI-087-normal"].total_base, "198")
            self.assertEqual(resolve_liga_set_code("SVI"), "SV1")

    def test_single_variant_skips_normal_fallback(self) -> None:
        cfg = ValuationConfig(delay_min_sec=0.0, delay_max_sec=0.0, max_retries=1, retry_backoff_base_sec=0.0)
        fetcher = _FakeFetcher({("194", "Normal"): (10.0, 8.0)})
        worker = ValuationScraperWorker(fetcher, cfg)
        res = worker.fetch_price_with_fallback(
            ScrapeTarget("PAL", "194", "Heracross", "Foil", 2, single_variant=True)
        )
        self.assertEqual(res.status_coleta, "SEM_ESTOQUE")
        self.assertEqual(fetcher.calls, [("194", "Foil")])


if __name__ == "__main__":
    unittest.main()
