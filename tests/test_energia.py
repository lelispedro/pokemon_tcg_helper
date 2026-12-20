"""Testes unitários para o utilitário compartilhado de anti-suspensão."""

from __future__ import annotations

import importlib
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from pokemon_tcg import cli, energia


class TestEnergiaAntiSuspensao(unittest.TestCase):
    def setUp(self) -> None:
        energia._guard_depth = 0

    def test_prevenir_suspensao_reentrante_no_windows(self) -> None:
        set_state = MagicMock()
        fake_ctypes = SimpleNamespace(
            windll=SimpleNamespace(kernel32=SimpleNamespace(SetThreadExecutionState=set_state))
        )

        with patch.object(energia.sys, "platform", "win32"), patch.object(energia, "ctypes", fake_ctypes):
            with energia.prevenir_suspensao_windows():
                self.assertEqual(set_state.call_count, 1)
                self.assertEqual(
                    set_state.call_args_list[0].args[0],
                    energia.ES_CONTINUOUS | energia.ES_SYSTEM_REQUIRED,
                )
                with energia.prevenir_suspensao_windows():
                    # Aninhado não deve restaurar nem duplicar a ativação inicial
                    self.assertEqual(set_state.call_count, 1)
                    energia.reforcar_anti_suspensao()
                    self.assertEqual(set_state.call_count, 2)
                # Ao sair do bloco interno, não deve restaurar ainda
                self.assertEqual(set_state.call_count, 2)

            # Ao sair do bloco externo, restaura política padrão (ES_CONTINUOUS)
            self.assertEqual(set_state.call_count, 3)
            self.assertEqual(set_state.call_args_list[2].args[0], energia.ES_CONTINUOUS)

    def test_noop_fora_do_windows(self) -> None:
        set_state = MagicMock()
        fake_ctypes = SimpleNamespace(
            windll=SimpleNamespace(kernel32=SimpleNamespace(SetThreadExecutionState=set_state))
        )

        with patch.object(energia.sys, "platform", "linux"), patch.object(energia, "ctypes", fake_ctypes):
            with energia.prevenir_suspensao_windows():
                energia.reforcar_anti_suspensao()

        set_state.assert_not_called()

    def test_todos_modulos_cli_importam_com_sucesso(self) -> None:
        for modulo_path, _ in cli.COMANDOS.values():
            mod = importlib.import_module(modulo_path)
            self.assertTrue(callable(getattr(mod, "main", None)))
