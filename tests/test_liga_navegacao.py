"""Testes unitários para resiliência de navegação na LigaPokémon."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from pokemon_tcg import liga_navegacao


class TestLigaNavegacaoTimeout(unittest.TestCase):
    def test_timeout_transitorio_faz_retry_automatico(self) -> None:
        page = MagicMock()
        page.goto.side_effect = [
            PlaywrightTimeoutError("timeout 1"),
            PlaywrightTimeoutError("timeout 2"),
            None,
        ]
        pause_handler = MagicMock()

        with (
            patch.object(liga_navegacao.time, "sleep") as sleep_mock,
            patch.object(liga_navegacao, "detectar_verificacao_humana", return_value=None),
        ):
            status = liga_navegacao._navegar_com_protecao(
                page=page,
                url="https://www.ligapokemon.com.br/?view=cards/card",
                contexto_carta="[1/10] Appletun #211",
                pause_handler=pause_handler,
                timeout_navegacao_ms=30000,
                timeout_estrutura_ms=7000,
                max_tentativas_timeout=3,
            )

        self.assertEqual(status, "ok")
        self.assertEqual(page.goto.call_count, 3)
        self.assertEqual(sleep_mock.call_count, 2)
        pause_handler.assert_not_called()

    def test_timeout_persistente_aciona_pause_handler_e_permite_pular(self) -> None:
        page = MagicMock()
        page.url = "https://www.ligapokemon.com.br/?view=cards/card"
        page.goto.side_effect = PlaywrightTimeoutError("timeout persistente")
        pause_handler = MagicMock(return_value="pular")

        with patch.object(liga_navegacao.time, "sleep"):
            status = liga_navegacao._navegar_com_protecao(
                page=page,
                url="https://www.ligapokemon.com.br/?view=cards/card",
                contexto_carta="[1/10] Appletun #211",
                pause_handler=pause_handler,
                timeout_navegacao_ms=30000,
                timeout_estrutura_ms=7000,
                max_tentativas_timeout=3,
            )

        self.assertEqual(status, "pular")
        self.assertEqual(page.goto.call_count, 3)
        pause_handler.assert_called_once()


class TestConstruirUrlDiretaLiga(unittest.TestCase):
    def test_url_30_anos_classica_usa_30c_c_e_total_30(self) -> None:
        url = liga_navegacao.construir_url_direta_liga(
            nome="Charizard",
            numero="004",
            total_base="102",
            sigla_edicao="30C-C",
        )
        self.assertEqual(
            url,
            "https://www.ligapokemon.com.br/?view=cards/card&card=Charizard%20(004%2F30)&ed=30C-C&num=004",
        )

    def test_url_30_anos_normal_mantem_30c_e_total_128(self) -> None:
        url = liga_navegacao.construir_url_direta_liga(
            nome="Alolan Exeggutor",
            numero="002",
            total_base="128",
            sigla_edicao="30C",
        )
        self.assertEqual(
            url,
            "https://www.ligapokemon.com.br/?view=cards/card&card=Alolan%20Exeggutor%20(002%2F128)&ed=30C&num=002",
        )
