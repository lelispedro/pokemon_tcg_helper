"""Testes unitários para normalização unificada (SVI/SV1, variantes, números e preços)."""

from __future__ import annotations

import unittest

from pokemon_tcg.auditoria.comparar import _norm_edicao
from pokemon_tcg.normalizacao import (
    canonical_set_code,
    equivalentes_set_code,
    normalizar_numero_carta,
    normalizar_variante_liga,
    parse_preco,
    resolve_liga_set_code,
    resolver_sigla_colecao,
)
from pokemon_tcg.precos.otimizador import resolver_edicoes_prioritarias


class TestNormalizacao(unittest.TestCase):
    def test_svi_e_sv1_equivalencia_e_conversao(self) -> None:
        self.assertEqual(resolve_liga_set_code("SVI"), "SV1")
        self.assertEqual(resolve_liga_set_code("PAL"), "PAL")
        self.assertEqual(canonical_set_code("SV1"), "SVI")
        self.assertEqual(canonical_set_code("SVI"), "SVI")
        self.assertEqual(equivalentes_set_code("SVI"), {"svi", "sv1"})
        self.assertEqual(equivalentes_set_code("SV1"), {"svi", "sv1"})

        self.assertEqual(
            resolver_sigla_colecao("scarlet-violet", "SVI", {"pitch-black": "PBL"}, para_liga=True),
            "SV1",
        )
        self.assertEqual(
            resolver_sigla_colecao("scarlet-violet", "SVI", {"pitch-black": "PBL"}, para_liga=False),
            "SVI",
        )
        self.assertEqual(
            resolver_sigla_colecao("pitch-black", "BLK", {"pitch-black": "PBL"}, para_liga=True),
            "PBL",
        )

    def test_otimizador_e_auditoria_casam_svi_e_sv1(self) -> None:
        self.assertEqual(
            resolver_edicoes_prioritarias(["Scarlet & Violet (SV1)"], ["SVI"]),
            ["Scarlet & Violet (SV1)"],
        )
        self.assertEqual(
            resolver_edicoes_prioritarias(["Scarlet & Violet (SVI)"], ["SV1"]),
            ["Scarlet & Violet (SVI)"],
        )
        self.assertEqual(_norm_edicao("Scarlet & Violet (SVI)"), _norm_edicao("SV1"))

    def test_numero_variante_e_preco(self) -> None:
        self.assertEqual(normalizar_numero_carta("#2"), "002")
        self.assertEqual(normalizar_numero_carta("013/193"), "013")
        self.assertEqual(normalizar_variante_liga("Holofoil"), "Foil")
        self.assertEqual(normalizar_variante_liga("Reverse Holofoil"), "Reverse Foil")
        self.assertAlmostEqual(parse_preco("R$ 1.234,56") or 0.0, 1234.56)
        self.assertAlmostEqual(parse_preco("0.81") or 0.0, 0.81)


if __name__ == "__main__":
    unittest.main()
