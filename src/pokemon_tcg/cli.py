"""CLI unificada para executar os fluxos de automação de Pokémon TCG."""

from __future__ import annotations

import importlib
import sys

from pokemon_tcg.energia import prevenir_suspensao_windows

COMANDOS: dict[str, tuple[str, str]] = {
    "rastrear": (
        "pokemon_tcg.faltantes.rastreador",
        "Coleta faltantes do pkmn.gg e ofertas na LigaPokémon",
    ),
    "otimizar": (
        "pokemon_tcg.precos.otimizador",
        "Otimiza combinação de lojas e gera relatórios CSV/XLSX",
    ),
    "carrinho": (
        "pokemon_tcg.carrinho.montador",
        "Monta carrinhos na LigaPokémon via Chrome CDP",
    ),
    "snapshot": (
        "pokemon_tcg.auditoria.snapshot_pkmn",
        "Captura snapshot completo (Obtida vs. Faltante) no pkmn.gg",
    ),
    "raspar-pedido": (
        "pokemon_tcg.auditoria.raspar_pedido",
        "Raspa itens de um pedido em Meus Pedidos da LigaPokémon",
    ),
    "comparar": (
        "pokemon_tcg.auditoria.comparar",
        "Reconcilia entrega de loja comparando snapshots pré e pós",
    ),
    "valuation": (
        "pokemon_tcg.valuation.run_valuation",
        "Executa coleta e histórico temporal de valuation da coleção",
    ),
    "dashboard": (
        "pokemon_tcg.valuation.dashboard",
        "Gera dashboard HTML interativo a partir dos dados de valuation",
    ),
    "ui": (
        "pokemon_tcg.ui.server",
        "Inicia a interface web local (FastAPI) em 127.0.0.1",
    ),
}


def _imprimir_ajuda() -> None:
    print("Uso: python -m pokemon_tcg <comando> [opções]\n")
    print("Comandos disponíveis:")
    for nome, (_, descricao) in COMANDOS.items():
        print(f"  {nome:<15} {descricao}")
    print("\nUse `python -m pokemon_tcg <comando> --help` para ver as opções de cada etapa.")


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        _imprimir_ajuda()
        return

    comando = args[0]
    if comando not in COMANDOS:
        print(f"Comando desconhecido: '{comando}'\n", file=sys.stderr)
        _imprimir_ajuda()
        sys.exit(2)

    modulo_path, _ = COMANDOS[comando]
    modulo = importlib.import_module(modulo_path)
    sys.argv = [f"pokemon-tcg {comando}", *args[1:]]
    with prevenir_suspensao_windows():
        modulo.main()


if __name__ == "__main__":
    main()
