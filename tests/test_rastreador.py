"""Testes unitários para o rastreador de faltantes."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pokemon_tcg.faltantes.rastreador import (
    anexar_linhas_csv,
    carregar_cartas_ja_processadas,
    limpar_dados_rastreamento,
)


class TestRastreador(unittest.TestCase):
    def test_limpar_dados_rastreamento_remove_csvs_tmp_e_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pasta = Path(tmp)
            csv_path = pasta / "liga_stellar_crown.csv"
            anexar_linhas_csv(
                csv_path,
                [[
                    "Stellar Crown (SCR)",
                    "001",
                    "Bulbasaur",
                    "Normal",
                    "0.20",
                    1,
                    "Loja A",
                    "1.00",
                    "Português",
                    "NM",
                    "5+",
                    "https://example.com",
                ]],
            )
            tmp_path = pasta / "rascunho.tmp"
            tmp_path.write_text("temp", encoding="utf-8")
            sprite_cache = pasta / "sprite_cache.json"
            sprite_cache.write_text('{"url": {}}', encoding="utf-8")

            self.assertEqual(len(carregar_cartas_ja_processadas(csv_path)), 1)

            removidos = limpar_dados_rastreamento(pasta, sprite_cache)
            self.assertEqual(removidos, 3)
            self.assertFalse(csv_path.exists())
            self.assertFalse(tmp_path.exists())
            self.assertFalse(sprite_cache.exists())
            self.assertEqual(carregar_cartas_ja_processadas(csv_path), set())


if __name__ == "__main__":
    unittest.main()
