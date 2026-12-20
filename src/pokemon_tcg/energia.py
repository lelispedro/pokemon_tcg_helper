"""Utilitários para impedir que o Windows entre em modo de suspensão durante execuções longas."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from contextlib import contextmanager
from typing import Iterator

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

_logger = logging.getLogger(__name__)
_guard_lock = threading.Lock()
_guard_depth = 0


def reforcar_anti_suspensao() -> None:
    """Reforça ao Windows que o sistema deve permanecer ativo durante a execução."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    except Exception:
        pass


@contextmanager
def prevenir_suspensao_windows(logger_destino: logging.Logger | None = None) -> Iterator[None]:
    """Impede que o Windows entre em suspensão (modo dormir) durante a execução.

    É reentrante: chamadas aninhadas mantêm a proteção ativa até o último bloco sair.
    """
    global _guard_depth
    if sys.platform != "win32":
        yield
        return

    with _guard_lock:
        if _guard_depth == 0:
            reforcar_anti_suspensao()
            (logger_destino or _logger).info(
                "Modo de suspensão do Windows desativado temporariamente durante a execução."
            )
        _guard_depth += 1

    try:
        yield
    finally:
        with _guard_lock:
            _guard_depth = max(0, _guard_depth - 1)
            if _guard_depth == 0:
                try:
                    # Restaura política padrão de energia
                    ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
                except Exception:
                    pass
