"""Testes unitários para normalização unificada (SVI/SV1, variantes, números e preços)."""

from __future__ import annotations

import unittest

from pokemon_tcg.auditoria.comparar import _norm_edicao, _variante_compativel_pkmn
from pokemon_tcg.normalizacao import (
    canonical_set_code,
    equivalentes_set_code,
    normalizar_numero_carta,
    normalizar_variante_liga,
    normalizar_variante_pkmn,
    parse_preco,
    resolve_liga_set_code,
    resolve_liga_total_base,
    resolver_sigla_colecao,
)
from pokemon_tcg.precos.otimizador import resolver_edicoes_prioritarias
from pokemon_tcg.valuation.variant_mapper import map_variant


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
        mapa_30 = {"30th-anniversary-classic-collection": "30C-C"}
        self.assertEqual(
            resolver_sigla_colecao("30th-anniversary-classic-collection", "30C", mapa_30, para_liga=True),
            "30C-C",
        )
        self.assertEqual(
            resolver_sigla_colecao("30th-celebration", "30C", mapa_30, para_liga=True),
            "30C",
        )
        self.assertEqual(resolve_liga_total_base("30C-C", "102"), "30")
        self.assertEqual(resolve_liga_total_base("30C", "128"), "128")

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

    def test_mapeamento_variantes_especiais_e_auditoria(self) -> None:
        self.assertEqual(map_variant("Energy").extras_code, 3)
        self.assertEqual(map_variant("Dusk Ball").extras_code, 47)
        self.assertEqual(map_variant("Dusk Ball").variante_liga, "Dusk Ball")
        self.assertEqual(map_variant("Team Rocket").extras_code, 47)

        self.assertEqual(normalizar_variante_pkmn("Normal / Sem Extras"), "Normal")
        self.assertEqual(normalizar_variante_pkmn("Foil"), "Holofoil")
        self.assertTrue(_variante_compativel_pkmn("reverse foil", "energy"))
        self.assertTrue(_variante_compativel_pkmn("poke ball", "dusk ball"))
        self.assertTrue(_variante_compativel_pkmn("poke ball", "rocket"))
        self.assertFalse(_variante_compativel_pkmn("poke ball", "master ball"))


if __name__ == "__main__":
    unittest.main()
