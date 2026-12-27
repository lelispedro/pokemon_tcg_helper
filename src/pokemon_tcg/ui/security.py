"""Validação de caminhos e restrições de segurança para a UI local."""

from __future__ import annotations

from pathlib import Path

from pokemon_tcg.config import CONFIG_DIR, DATA_DIR


class PathTraversalError(ValueError):
    """Erro levantado quando um caminho tenta escapar dos diretórios permitidos."""


def resolve_safe_path(base_dir: Path, raw_path: str | Path) -> Path:
    """Resolve um caminho garantindo que permaneça estritamente dentro de base_dir."""
    if raw_path is None or str(raw_path).strip() == "":
        raise PathTraversalError("Caminho vazio não é permitido.")

    base_resolved = base_dir.resolve()
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = base_resolved / candidate
    resolved = candidate.resolve()

    if not resolved.is_relative_to(base_resolved):
        raise PathTraversalError(
            f"Acesso negado fora de {base_resolved.name}/: {raw_path}"
        )
    return resolved


def validate_data_or_config_path(raw_path: str | Path) -> Path:
    """Valida que um caminho relativo ou absoluto esteja dentro de data/ ou config/."""
    text = str(raw_path).strip()
    if not text:
        raise PathTraversalError("Caminho vazio não é permitido.")

    candidate = Path(text)
    if not candidate.is_absolute():
        # Aceita caminhos relativos à raiz do projeto como 'data/...' ou 'config/...'
        for base in (DATA_DIR, CONFIG_DIR):
            prefix = f"{base.name}/"
            normalized = text.replace("\\", "/")
            if normalized.startswith(prefix):
                rel = normalized[len(prefix) :]
                return resolve_safe_path(base, rel)
        return resolve_safe_path(DATA_DIR, candidate)

    resolved = candidate.resolve()
    for base in (DATA_DIR.resolve(), CONFIG_DIR.resolve()):
        if resolved.is_relative_to(base):
            return resolved
    raise PathTraversalError(f"Caminho fora de data/ e config/: {raw_path}")
