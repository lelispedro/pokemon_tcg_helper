"""Testes unitários para utilitários compartilhados da LigaPokémon."""

from __future__ import annotations

import unittest

from pokemon_tcg.liga_common import (
    JS_COLETAR_OFERTAS_CARDS_STOCK,
    JS_SELECIONAR_OFERTA_LOJA_CARDS_STOCK,
    SELETORES_UI_BASE_LIGA,
    resolver_seletor_variante_liga,
    seletores_ui_para_variante,
)


class TestLigaCommon(unittest.TestCase):
    def test_seletores_variante_liga(self) -> None:
        self.assertEqual(resolver_seletor_variante_liga("Normal"), "#field_4_0")
        self.assertEqual(resolver_seletor_variante_liga("Holofoil"), "#field_4_1")
        self.assertEqual(resolver_seletor_variante_liga("Foil"), "#field_4_1")
        self.assertEqual(resolver_seletor_variante_liga("Reverse Foil"), "#field_4_2")
        self.assertEqual(resolver_seletor_variante_liga("Energy"), "#field_4_2")
        self.assertEqual(resolver_seletor_variante_liga("Master Ball"), "#field_4_14")
        self.assertEqual(resolver_seletor_variante_liga("Poke Ball"), "#field_4_15")
        self.assertEqual(resolver_seletor_variante_liga("Rocket"), "#field_4_15")
        self.assertIsNone(resolver_seletor_variante_liga("Desconhecida"))

    def test_seletores_ui_para_variante(self) -> None:
        self.assertEqual(
            seletores_ui_para_variante("Reverse Foil"),
            [*SELETORES_UI_BASE_LIGA, "#field_4_2"],
        )
        self.assertEqual(
            seletores_ui_para_variante("Desconhecida"),
            list(SELETORES_UI_BASE_LIGA),
        )

    def test_scripts_js_contem_funcoes_esperadas(self) -> None:
        self.assertIn("extrasCompativel", JS_COLETAR_OFERTAS_CARDS_STOCK)
        self.assertIn("extrairPrecoESprite", JS_COLETAR_OFERTAS_CARDS_STOCK)
        self.assertIn("extrasCompativel", JS_SELECIONAR_OFERTA_LOJA_CARDS_STOCK)


if __name__ == "__main__":
    unittest.main()
