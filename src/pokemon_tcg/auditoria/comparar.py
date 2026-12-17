#!/usr/bin/env python3
"""Reconcilia uma entrega de loja específica comparando snapshots do pkmn.gg.

Compara `--pre` (antes de marcar as cartas recebidas) vs. `--pos` (depois de
marcar) isoladamente para a `--loja` informada em `--pedido`, classificando:
1. OK (Comprada na loja e marcada no pkmn.gg: Faltante -> Obtida)
2. FALTANDO_NAO_MARCADA (Comprada na loja, mas continua Faltante no --pos)
3. JA_OBTIDA_NO_PRE (Comprada na loja, mas já constava Obtida no --pre)
4. MARCADA_FORA_DA_LOJA (Faltante -> Obtida no pkmn.gg, mas não é desta loja)
"""

from __future__ import annotations

import argparse
import csv
import re
import unicodedata
from datetime import datetime
from pathlib import Path

from pokemon_tcg.config import RELATORIOS_DIR
from pokemon_tcg.normalizacao import canonical_set_code, normalizar_numero_carta

PASTA_RELATORIOS = RELATORIOS_DIR

RELATORIO_HEADER = [
    "Classificacao",
    "Loja_Pedido",
    "Edicao",
    "Numero_Carta",
    "Nome_Carta",
    "Variante",
    "Status_Pre",
    "Status_Pos",
    "Quantidade_Pedido",
    "Estado_Pedido",
    "Idioma_Pedido",
    "Preco_Unitario_BRL",
    "Notificada_Vendedor",
    "Destino_Resolucao",
    "Observacao_Tratativa",
]


def _remover_acentos(texto: str) -> str:
    nfkd = unicodedata.normalize("NFKD", texto)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _norm_edicao(edicao: str) -> str:
    """Normaliza edição extraindo sigla entre parênteses (com alias SV1 -> SVI)."""
    ed = (edicao or "").strip()
    m = re.search(r"\(([A-Za-z0-9-]+)\)\s*$", ed)
    if m:
        return canonical_set_code(m.group(1))
    norm = re.sub(r"\s+", " ", _remover_acentos(ed)).upper()
    return canonical_set_code(norm)


def _norm_numero(numero: str) -> str:
    """Normaliza número de carta (#1, 001, 001/182 -> 001)."""
    return normalizar_numero_carta(numero)


def _norm_variante(variante: str) -> str:
    """Padroniza nomes de variantes entre pkmn.gg e LigaPokémon."""
    v = re.sub(r"\s+", " ", _remover_acentos((variante or "").strip().lower()))
    if not v or v in {"normal", "normal / sem extras", "sem extras"}:
        return "normal"
    if "master" in v and "ball" in v:
        return "master ball"
    if "poke" in v and "ball" in v:
        return "poke ball"
    if "reverse" in v:
        return "reverse foil"
    if v in {"foil", "holo", "holofoil"}:
        return "holofoil"
    return v


def _chave_carta(edicao: str, numero: str, variante: str) -> tuple[str, str, str]:
    return (_norm_edicao(edicao), _norm_numero(numero), _norm_variante(variante))


def _variante_compativel_pkmn(var_pedido_norm: str, var_pkmn_norm: str) -> bool:
    """Verifica equivalência LigaPokémon -> pkmn.gg (ex.: Reverse Foil <-> Energy, Poke Ball <-> * Ball/Rocket)."""
    if var_pedido_norm == var_pkmn_norm:
        return True
    if var_pedido_norm == "reverse foil" and "energy" in var_pkmn_norm:
        return True
    if var_pedido_norm == "poke ball" and (
        ("ball" in var_pkmn_norm and var_pkmn_norm != "master ball")
        or "rocket" in var_pkmn_norm
    ):
        return True
    return False


def _selecionar_chave_snapshot(
    ed: str,
    num: str,
    var: str,
    snap_pre: dict[tuple[str, str, str], dict[str, str]],
    snap_pos: dict[tuple[str, str, str], dict[str, str]],
    consumidas: set[tuple[str, str, str]],
) -> tuple[str, str, str]:
    """Encontra a chave exata ou equivalente (Energy/Bolas/Rocket) no snapshot."""
    ed_n = _norm_edicao(ed)
    num_n = _norm_numero(num)
    var_n = _norm_variante(var)
    chave_exata = (ed_n, num_n, var_n)

    todas_chaves = set(snap_pre.keys()) | set(snap_pos.keys())
    candidatas = [
        c for c in sorted(todas_chaves)
        if c[0] == ed_n and c[1] == num_n and _variante_compativel_pkmn(var_n, c[2])
    ]
    if not candidatas:
        return chave_exata

    def _prioridade(c: tuple[str, str, str]) -> tuple[int, int, int]:
        st_pre = (snap_pre.get(c, {}).get("Status_pkmn") or "").lower()
        st_pos = (snap_pos.get(c, {}).get("Status_pkmn") or "").lower()
        ja_consumida = 1 if c in consumidas else 0
        # Prioriza: não consumida -> mudou Faltante->Obtida -> match exato -> Obtida no pré
        if st_pre == "faltante" and st_pos == "obtida":
            estado_rank = 0
        elif st_pos == "obtida" and st_pre != "obtida":
            estado_rank = 1
        elif st_pre == "obtida":
            estado_rank = 2
        else:
            estado_rank = 3
        exata_rank = 0 if c == chave_exata else 1
        return (ja_consumida, estado_rank, exata_rank)

    return min(candidatas, key=_prioridade)


def _carregar_snapshot(caminho: Path) -> dict[tuple[str, str, str], dict[str, str]]:
    """Carrega um snapshot do pkmn.gg indexado por (Edicao, Numero, Variante)."""
    if not caminho.exists():
        raise FileNotFoundError(f"Snapshot não encontrado: {caminho}")
    mapa: dict[tuple[str, str, str], dict[str, str]] = {}
    with caminho.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            chave = _chave_carta(
                row.get("Edicao", ""),
                row.get("Numero_Carta", ""),
                row.get("Variante", ""),
            )
            mapa[chave] = {
                "Edicao": (row.get("Edicao") or "").strip(),
                "Numero_Carta": (row.get("Numero_Carta") or "").strip(),
                "Nome_Carta": (row.get("Nome_Carta") or "").strip(),
                "Variante": (row.get("Variante") or "").strip(),
                "Status_pkmn": (row.get("Status_pkmn") or "").strip(),
            }
    return mapa


def _carregar_pedido_loja(caminho: Path, loja_alvo: str) -> tuple[str, list[dict[str, str]]]:
    """Lê o CSV do pedido e filtra exclusivamente os itens da loja informada."""
    if not caminho.exists():
        raise FileNotFoundError(f"Arquivo de pedido não encontrado: {caminho}")

    with caminho.open("r", encoding="utf-8-sig", newline="") as f:
        linhas = list(csv.DictReader(f))

    alvo_norm = loja_alvo.strip().lower()
    lojas_disponiveis = sorted({(r.get("Loja") or "").strip() for r in linhas if (r.get("Loja") or "").strip()})

    exatas = [l for l in lojas_disponiveis if l.lower() == alvo_norm]
    if exatas:
        loja_resolvida = exatas[0]
        itens = [r for r in linhas if (r.get("Loja") or "").strip().lower() == alvo_norm]
        return loja_resolvida, itens

    parciais = [l for l in lojas_disponiveis if alvo_norm in l.lower()]
    if len(parciais) == 1:
        loja_resolvida = parciais[0]
        itens = [r for r in linhas if (r.get("Loja") or "").strip() == loja_resolvida]
        return loja_resolvida, itens

    if len(parciais) > 1:
        raise ValueError(
            f"Mais de uma loja corresponde a '{loja_alvo}': {parciais}. Informe o nome exato."
        )
    raise ValueError(
        f"Loja '{loja_alvo}' não encontrada no pedido. Lojas disponíveis: {lojas_disponiveis}"
    )


def reconciliar_entrega(
    pre_path: Path,
    pos_path: Path,
    pedido_path: Path,
    loja_alvo: str,
) -> tuple[str, dict[str, list[list[str]]]]:
    """Executa a comparação isolada na loja e classifica os 4 grupos."""
    snap_pre = _carregar_snapshot(pre_path)
    snap_pos = _carregar_snapshot(pos_path)
    loja_resolvida, itens_loja = _carregar_pedido_loja(pedido_path, loja_alvo)

    mudaram_para_obtida: set[tuple[str, str, str]] = set()
    for chave, info_pos in snap_pos.items():
        st_pos = info_pos["Status_pkmn"].lower()
        st_pre = (snap_pre.get(chave, {}).get("Status_pkmn") or "").lower()
        if st_pos == "obtida" and st_pre == "faltante":
            mudaram_para_obtida.add(chave)

    grupos: dict[str, list[list[str]]] = {
        "OK": [],
        "FALTANDO_NAO_MARCADA": [],
        "JA_OBTIDA_NO_PRE": [],
        "MARCADA_FORA_DA_LOJA": [],
    }
    chaves_da_loja: set[tuple[str, str, str]] = set()

    for item in itens_loja:
        ed = (item.get("Edicao") or "").strip()
        num = (item.get("Numero_Carta") or "").strip()
        nome = (item.get("Nome_Carta") or "").strip()
        var = (item.get("Variante") or "").strip() or "Normal"
        chave = _selecionar_chave_snapshot(ed, num, var, snap_pre, snap_pos, chaves_da_loja)
        chaves_da_loja.add(chave)

        info_pre = snap_pre.get(chave, {})
        info_pos = snap_pos.get(chave, {})
        st_pre = info_pre.get("Status_pkmn") or "NAO_ENCONTRADA"
        st_pos = info_pos.get("Status_pkmn") or "NAO_ENCONTRADA"

        if st_pre.lower() == "obtida":
            classificacao = "JA_OBTIDA_NO_PRE"
        elif st_pos.lower() == "obtida":
            classificacao = "OK"
        else:
            classificacao = "FALTANDO_NAO_MARCADA"

        grupos[classificacao].append([
            classificacao,
            loja_resolvida,
            info_pos.get("Edicao") or ed,
            info_pos.get("Numero_Carta") or num,
            info_pos.get("Nome_Carta") or nome,
            info_pos.get("Variante") or var,
            st_pre,
            st_pos,
            (item.get("Quantidade") or "1").strip(),
            (item.get("Estado") or "").strip(),
            (item.get("Idioma") or "").strip(),
            (item.get("Preco_Unitario") or "").strip(),
            "",
            "",
            "",
        ])

    for chave in sorted(mudaram_para_obtida - chaves_da_loja):
        info_pre = snap_pre.get(chave, {})
        info_pos = snap_pos.get(chave, {})
        grupos["MARCADA_FORA_DA_LOJA"].append([
            "MARCADA_FORA_DA_LOJA",
            "-",
            info_pos.get("Edicao", chave[0]),
            info_pos.get("Numero_Carta", chave[1]),
            info_pos.get("Nome_Carta", ""),
            info_pos.get("Variante", chave[2]),
            info_pre.get("Status_pkmn", ""),
            info_pos.get("Status_pkmn", ""),
            "",
            "",
            "",
            "",
            "",
            "",
            "",
        ])

    return loja_resolvida, grupos


def _perguntar_sim_nao(prompt: str, padrao: str = "n") -> str:
    while True:
        resp = input(prompt).strip().lower()
        if not resp:
            resp = padrao
        if resp in {"s", "sim"}:
            return "Sim"
        if resp in {"n", "nao", "não"}:
            return "Nao"
        print("    Resposta inválida. Digite 's' ou 'n'.")


def _registrar_tratativas_interativas(grupos: dict[str, list[list[str]]]) -> None:
    """Pergunta individualmente sobre cartas faltantes e marcadas fora da loja."""
    faltantes = grupos["FALTANDO_NAO_MARCADA"]
    marcadas_fora = grupos["MARCADA_FORA_DA_LOJA"]

    if faltantes:
        print("\n" + "-" * 76)
        print(f"TRATATIVA INDIVIDUAL — CARTAS FALTANTES / NÃO MARCADAS ({len(faltantes)})")
        print("-" * 76)
        total_f = len(faltantes)
        for idx, row in enumerate(faltantes, start=1):
            preco_txt = f" | R$ {row[11]}" if row[11] else ""
            print(f"\n[{idx}/{total_f}] {row[2]} | #{row[3]} {row[4]} ({row[5]}){preco_txt}")
            notificada = _perguntar_sim_nao(
                "  Foi notificada previamente pelo vendedor? [s/n] (Enter=n): ",
                padrao="n",
            )
            while True:
                opc = input(
                    "  O que foi feito? [1] Substituição por outra carta | "
                    "[2] Devolução do pagamento | [3] Pendente/não resolvido (Enter=3): "
                ).strip()
                if not opc:
                    opc = "3"
                if opc in {"1", "2", "3"}:
                    break
                print("    Opção inválida. Digite 1, 2 ou 3.")

            obs = ""
            if opc == "1":
                destino = "Substituicao por outra carta"
                obs = input("  Qual carta entrou no lugar? (opcional, Enter para pular): ").strip()
            elif opc == "2":
                destino = "Devolucao do pagamento"
            else:
                destino = "Pendente de tratativa"

            row[12] = notificada
            row[13] = destino
            row[14] = obs

    if marcadas_fora:
        print("\n" + "-" * 76)
        print(f"TRATATIVA INDIVIDUAL — CARTAS MARCADAS FORA DA LOJA ({len(marcadas_fora)})")
        print("-" * 76)
        total_m = len(marcadas_fora)
        for idx, row in enumerate(marcadas_fora, start=1):
            print(f"\n[{idx}/{total_m}] {row[2]} | #{row[3]} {row[4]} ({row[5]}) [Pré={row[6]} -> Pós={row[7]}]")
            eh_subst = _perguntar_sim_nao(
                "  Esta carta foi recebida como substituição de algum item faltante? [s/n] (Enter=n): ",
                padrao="n",
            )
            obs = ""
            if eh_subst == "Sim":
                destino = "Substituicao de item faltante"
                obs = input("  Substituiu qual carta? (opcional, Enter para pular): ").strip()
            else:
                destino = "Nao eh substituicao"

            row[12] = ""
            row[13] = destino
            row[14] = obs


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Audita a entrega de uma loja específica comparando snapshots pré/pós no pkmn.gg."
    )
    parser.add_argument("--pre", required=True, type=Path, help="Snapshot pkmn.gg ANTES da conferência.")
    parser.add_argument("--pos", required=True, type=Path, help="Snapshot pkmn.gg DEPOIS da conferência.")
    parser.add_argument("--pedido", required=True, type=Path, help="CSV raspado do pedido.")
    parser.add_argument("--loja", required=True, type=str, help="Nome da loja a auditar.")
    parser.add_argument(
        "--sem-interacao",
        action="store_true",
        help="Não faz perguntas interativas para faltantes e marcadas fora da loja.",
    )
    args = parser.parse_args()

    loja_resolvida, grupos = reconciliar_entrega(args.pre, args.pos, args.pedido, args.loja)

    print("\n" + "=" * 76)
    print(f"AUDITORIA DA ENTREGA — LOJA: {loja_resolvida}")
    print("=" * 76)
    print(f"1. OK (Comprada e marcada no pkmn.gg)       : {len(grupos['OK'])}")
    print(f"2. FALTANDO / NÃO MARCADA (cobrar/revisar)   : {len(grupos['FALTANDO_NAO_MARCADA'])}")
    print(f"3. Já constava como Obtida no --pre          : {len(grupos['JA_OBTIDA_NO_PRE'])}")
    print(f"4. Marcadas no pkmn.gg fora desta loja       : {len(grupos['MARCADA_FORA_DA_LOJA'])}")

    if not args.sem_interacao and (grupos["FALTANDO_NAO_MARCADA"] or grupos["MARCADA_FORA_DA_LOJA"]):
        _registrar_tratativas_interativas(grupos)

    PASTA_RELATORIOS.mkdir(parents=True, exist_ok=True)
    slug_loja = re.sub(r"[^A-Za-z0-9]+", "_", _remover_acentos(loja_resolvida).lower()).strip("_") or "loja"
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    saida_csv = PASTA_RELATORIOS / f"conferencia_{slug_loja}_{ts}.csv"

    todas_linhas = (
        grupos["FALTANDO_NAO_MARCADA"]
        + grupos["MARCADA_FORA_DA_LOJA"]
        + grupos["JA_OBTIDA_NO_PRE"]
        + grupos["OK"]
    )
    with saida_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(RELATORIO_HEADER)
        writer.writerows(todas_linhas)

    for titulo, chave in (
        ("FALTANDO / NÃO MARCADA", "FALTANDO_NAO_MARCADA"),
        ("MARCADAS FORA DESTA LOJA", "MARCADA_FORA_DA_LOJA"),
        ("JÁ OBTIDAS NO --pre", "JA_OBTIDA_NO_PRE"),
    ):
        if grupos[chave]:
            print(f"\n--- {titulo} ({len(grupos[chave])}) ---")
            for row in grupos[chave]:
                tratativa = ""
                if row[12] or row[13]:
                    partes = [p for p in (f"Notificada={row[12]}" if row[12] else "", row[13], row[14]) if p]
                    tratativa = " | " + " / ".join(partes)
                print(f"  - {row[2]} | #{row[3]} {row[4]} ({row[5]}) [Pré={row[6]} -> Pós={row[7]}]{tratativa}")

    print(f"\nRelatório detalhado salvo em: {saida_csv}")
    print("=" * 76)


if __name__ == "__main__":
    main()
