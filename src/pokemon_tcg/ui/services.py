"""Serviços de leitura e serialização de estado real (config/ e data/) para a UI."""

from __future__ import annotations

import csv
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from pokemon_tcg import config
from pokemon_tcg.ui.security import resolve_safe_path


def _format_mtime(path: Path) -> str:
    if not path.exists():
        return "Nunca rastreado"
    dt = datetime.fromtimestamp(path.stat().st_mtime)
    today = datetime.now().date()
    if dt.date() == today:
        return f"Hoje, {dt.strftime('%H:%M')}"
    if dt.date() == today - timedelta(days=1):
        return f"Ontem, {dt.strftime('%H:%M')}"
    return dt.strftime("%d/%m %H:%M")


def _read_csv_rows(path: Path, limit: int | None = None) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows: list[dict[str, str]] = []
        for i, row in enumerate(reader):
            rows.append(dict(row))
            if limit is not None and i + 1 >= limit:
                break
        return rows


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or str(val).strip() == "":
            return default
        return float(str(val).replace(",", "."))
    except ValueError:
        return default


def _to_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or str(val).strip() == "":
            return default
        return int(float(str(val)))
    except ValueError:
        return default


def _slug_from_url(url: str) -> str:
    return url.rstrip("/").split("/")[-1]


def list_edicoes_status() -> dict[str, Any]:
    """Lê config/colecoes.json e cruza com data/edicoes/liga_*.csv e ranking_edicoes.csv."""
    cfg = config.load_colecoes_config()
    urls: list[str] = cfg.get("colecoes_rastreador", [])
    overrides: dict[str, str] = cfg.get("mapa_siglas_override", {})

    ranking_rows = _read_csv_rows(config.COMPRAS_DIR / "ranking_edicoes.csv")
    ranking_by_sigla: dict[str, dict[str, str]] = {}
    ranking_by_name: dict[str, dict[str, str]] = {}
    for r in ranking_rows:
        sig = (r.get("Sigla") or "").strip().upper()
        ed_name = (r.get("Edicao") or "").strip().lower()
        if sig:
            ranking_by_sigla[sig] = r
        if ed_name:
            ranking_by_name[ed_name] = r

    edicoes: list[dict[str, Any]] = []
    latest_mtime = 0.0

    for url in urls:
        slug = _slug_from_url(url)
        arquivo = f"liga_{slug.replace('-', '_')}.csv"
        csv_path = config.EDICOES_DIR / arquivo
        exists = csv_path.exists()
        if exists:
            latest_mtime = max(latest_mtime, csv_path.stat().st_mtime)

        sigla_guess = overrides.get(slug, slug[:3].upper())
        nome_pretty = slug.replace("-", " ").title()

        rank_match = ranking_by_sigla.get(sigla_guess)
        if not rank_match:
            for k, v in ranking_by_name.items():
                if nome_pretty.lower() in k:
                    rank_match = v
                    break

        sigla = (rank_match.get("Sigla") if rank_match else None) or sigla_guess
        possuidas = _to_int(rank_match.get("Possuidas_Snapshot")) if rank_match else 0
        faltantes = _to_int(rank_match.get("Faltantes")) if rank_match else 0
        custo_medio = _to_float(rank_match.get("Custo_Medio_Por_Carta_BRL")) if rank_match else 0.0

        if exists and not rank_match:
            rows = _read_csv_rows(csv_path)
            faltantes = len(rows)

        total = possuídas_plus_faltantes = max(possuidas + faltantes, 1) if (possuidas or faltantes) else 0
        status = "Completa" if (exists and faltantes == 0 and possuídas_plus_faltantes > 0) else ("Atualizado" if exists else "Pendente")

        edicoes.append(
            {
                "slug": slug,
                "sigla": sigla,
                "nome": nome_pretty,
                "url": url,
                "total": total,
                "possuido": possuídas_plus_faltantes - faltantes if total else 0,
                "faltantes": faltantes,
                "custoMedio": round(custo_medio, 2),
                "arquivo": arquivo,
                "arquivoExiste": exists,
                "ultimoRastreamento": _format_mtime(csv_path),
                "status": status,
                "priority": False,
            }
        )

    last_sync = "Nunca"
    if latest_mtime > 0:
        dt = datetime.fromtimestamp(latest_mtime)
        last_sync = f"Hoje, {dt.strftime('%H:%M')}" if dt.date() == datetime.now().date() else dt.strftime("%d/%m %H:%M")

    return {
        "edicoes": edicoes,
        "total_csvs": sum(1 for e in edicoes if e["arquivoExiste"]),
        "total_edicoes": len(edicoes),
        "total_faltantes": sum(e["faltantes"] for e in edicoes),
        "ultima_coleta": last_sync,
    }


def preview_edicao_csv(arquivo: str, limit: int = 25) -> dict[str, Any]:
    """Retorna prévia segura de um arquivo CSV em data/edicoes/."""
    path = resolve_safe_path(config.EDICOES_DIR, arquivo)
    if not path.exists():
        raise FileNotFoundError(f"Arquivo não encontrado: {arquivo}")
    rows = _read_csv_rows(path, limit=limit)
    return {"arquivo": path.name, "rows": rows, "preview_count": len(rows)}


def get_otimizador_state(cenario: int | None = None) -> dict[str, Any]:
    """Lê resumo_cenarios_lojas.csv, detalhamento por loja, acima do teto e sem estoque."""
    resumo_rows = _read_csv_rows(config.COMPRAS_DIR / "resumo_cenarios_lojas.csv")
    scenarios: list[dict[str, Any]] = []
    for r in resumo_rows:
        stores_max = _to_int(r.get("Cenario_Max_Lojas") or r.get("Lojas_Usadas"), 1)
        lojas_raw = r.get("Lojas_Selecionadas") or ""
        store_names = [s.strip() for s in lojas_raw.split("|") if s.strip()]
        cov_raw = (r.get("Cobertura_Pct") or "0").replace("%", "").strip()
        scenarios.append(
            {
                "stores": stores_max,
                "label": f"{stores_max} Loja{'s' if stores_max > 1 else ''}",
                "total": round(_to_float(r.get("Custo_Cartas_BRL")), 2),
                "cards": _to_int(r.get("Cartas_Cobertas")),
                "total_disponiveis": _to_int(r.get("Total_Cartas_Disponiveis")),
                "coverage": round(_to_float(cov_raw), 1),
                "storeNames": store_names,
                "metodo": r.get("Metodo_Otimizacao") or "",
            }
        )

    selected_num = cenario or (scenarios[2]["stores"] if len(scenarios) >= 3 else (scenarios[0]["stores"] if scenarios else 3))
    detalhe_path = config.COMPRAS_DIR / f"carrinho_cenario_{selected_num}_lojas.csv"
    if not detalhe_path.exists():
        detalhe_path = config.COMPRAS_DIR / "melhor_carrinho_detalhado.csv"

    detalhe_rows = _read_csv_rows(detalhe_path)
    store_details: dict[str, list[dict[str, Any]]] = {}
    store_totals: dict[str, float] = {}
    store_subtotal_fallback: dict[str, float] = {}
    store_item_counts: dict[str, int] = {}
    for r in detalhe_rows:
        loja = (r.get("Loja") or "Loja").strip()
        preco = _to_float(
            r.get("Preço BRL")
            or r.get("Preco_Unitario_BRL")
            or r.get("Preco_BRL")
            or r.get("Preço_BRL")
            or r.get("Preco")
        )
        qtd = _to_int(r.get("Qtd") or r.get("Quantidade"), 1)
        subtotal_csv = _to_float(r.get("Subtotal_Loja_BRL"))
        if subtotal_csv > 0 and loja not in store_subtotal_fallback:
            store_subtotal_fallback[loja] = round(subtotal_csv, 2)
        store_totals[loja] = round(store_totals.get(loja, 0.0) + preco * qtd, 2)
        store_item_counts[loja] = store_item_counts.get(loja, 0) + qtd
        items = store_details.setdefault(loja, [])
        items.append(
            {
                "carta": r.get("Nome") or r.get("Carta") or "",
                "numero": (r.get("Número") or r.get("Numero") or "").strip(),
                "edicao": r.get("Edição") or r.get("Edicao") or "",
                "qtd": qtd,
                "preco": round(preco, 2),
                "acabamento": r.get("Variante") or r.get("Acabamento") or "Normal",
            }
        )

    for loja, fallback_val in store_subtotal_fallback.items():
        if store_totals.get(loja, 0.0) == 0.0 and fallback_val > 0:
            store_totals[loja] = fallback_val

    above_rows = _read_csv_rows(config.COMPRAS_DIR / "cartas_acima_teto.csv", limit=100)
    above_cap = [
        {
            "carta": r.get("Nome") or "",
            "edicao": r.get("Edição") or r.get("Edicao") or "",
            "menorPreco": round(_to_float(r.get("Menor_Preco_Encontrado_BRL")), 2),
            "loja": r.get("Loja_Menor_Preco") or "",
            "teto": round(_to_float(r.get("Teto_BRL")), 2),
            "motivo": f"Acima de R$ {_to_float(r.get('Teto_BRL')):.2f}",
        }
        for r in above_rows
    ]

    oos_rows = _read_csv_rows(config.COMPRAS_DIR / "cartas_sem_estoque.csv", limit=100)
    out_of_stock = [
        {
            "carta": r.get("Nome") or "",
            "edicao": r.get("Edição") or r.get("Edicao") or "",
            "variante": r.get("Variante") or "Normal",
            "usd": _to_float(r.get("Preço USD (pkmn.gg)")),
        }
        for r in oos_rows
    ]

    return {
        "scenarios": scenarios,
        "selected_cenario": selected_num,
        "store_details": store_details,
        "store_totals": store_totals,
        "store_item_counts": store_item_counts,
        "above_cap": above_cap,
        "out_of_stock": out_of_stock,
        "above_cap_total": len(_read_csv_rows(config.COMPRAS_DIR / "cartas_acima_teto.csv")),
        "out_of_stock_total": len(_read_csv_rows(config.COMPRAS_DIR / "cartas_sem_estoque.csv")),
    }


VALID_CARRINHO_CENARIOS = {"melhor", "1", "2", "3", "4", "5"}
_EDITION_SIGLA_RE = re.compile(r"\(([^()]+)\)\s*$")


def _extract_edition_option(raw_ed: str) -> dict[str, str]:
    label = raw_ed.strip()
    m = _EDITION_SIGLA_RE.search(label)
    value = m.group(1).strip() if m else label
    return {"value": value, "label": label}


def get_carrinhos_state(cenario: str | None = None) -> dict[str, Any]:
    """Lê data/compras/log_carrinhos_liga.csv, cenários disponíveis e lojas/edições do cenário."""
    if cenario is not None and cenario.strip() != "" and cenario.strip() not in VALID_CARRINHO_CENARIOS:
        raise ValueError(f"Cenário inválido: '{cenario}'. Use 'melhor' ou '1'..'5'.")

    log_path = config.COMPRAS_DIR / "log_carrinhos_liga.csv"
    rows = _read_csv_rows(log_path)

    by_store: dict[str, dict[str, Any]] = {}
    for r in rows:
        loja = (r.get("Loja") or "Desconhecida").strip()
        preco = _to_float(r.get("Preco_Esperado_BRL") or r.get("Preço BRL") or r.get("Preco_BRL"))
        status_raw = (r.get("Status") or "PRONTO").strip().upper()
        entry = by_store.setdefault(
            loja,
            {
                "loja": loja,
                "cartas": 0,
                "subtotal": 0.0,
                "status": "Adicionado",
                "note": r.get("Motivo") or "",
                "horario": _format_mtime(log_path),
            },
        )
        entry["cartas"] += 1
        entry["subtotal"] = round(entry["subtotal"] + preco, 2)
        if status_raw not in {"ADICIONADO", "OK"}:
            entry["status"] = "Ação Manual Necessária"
            entry["note"] = r.get("Motivo") or status_raw

    available_scenarios = []
    if (config.COMPRAS_DIR / "melhor_carrinho_detalhado.csv").exists():
        available_scenarios.append({"value": "melhor", "label": "melhor_carrinho_detalhado.csv (--arquivo)"})
    for n in range(1, 6):
        if (config.COMPRAS_DIR / f"carrinho_cenario_{n}_lojas.csv").exists():
            available_scenarios.append({"value": str(n), "label": f"carrinho_cenario_{n}_lojas.csv (--cenario {n})"})

    selected_cenario = (
        cenario.strip()
        if (cenario is not None and cenario.strip() != "")
        else (available_scenarios[0]["value"] if available_scenarios else "")
    )

    stores: list[dict[str, Any]] = []
    editions: list[dict[str, str]] = []
    if selected_cenario in VALID_CARRINHO_CENARIOS:
        target_name = (
            "melhor_carrinho_detalhado.csv"
            if selected_cenario == "melhor"
            else f"carrinho_cenario_{selected_cenario}_lojas.csv"
        )
        target_path = config.COMPRAS_DIR / target_name
        if target_path.exists():
            scen_rows = _read_csv_rows(target_path)
            store_counts: dict[str, int] = {}
            editions_map: dict[str, dict[str, str]] = {}
            for r in scen_rows:
                loja = (r.get("Loja") or "").strip()
                qtd = _to_int(r.get("Qtd") or r.get("Quantidade"), 1)
                if loja:
                    store_counts[loja] = store_counts.get(loja, 0) + qtd
                raw_ed = (r.get("Edição") or r.get("Edicao") or "").strip()
                if raw_ed:
                    opt = _extract_edition_option(raw_ed)
                    editions_map[opt["value"]] = opt
            stores = [
                {"value": name, "label": f"{name} ({cnt} cartas)"}
                for name, cnt in sorted(store_counts.items(), key=lambda kv: kv[0].lower())
            ]
            editions = sorted(editions_map.values(), key=lambda x: x["label"].lower())

    return {
        "queue": list(by_store.values()),
        "log_rows": rows[:100],
        "available_scenarios": available_scenarios,
        "selected_cenario": selected_cenario,
        "stores": stores,
        "editions": editions,
    }


def _list_files_desc(directory: Path, pattern: str) -> list[str]:
    if not directory.exists():
        return []
    files = sorted(directory.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    return [f.name for f in files]


_SNAPSHOT_NUM_RE = re.compile(r"snapshot_pkmn_(\d+)", re.IGNORECASE)


def _list_snapshots_desc(directory: Path) -> list[str]:
    """Lista snapshot_pkmn_*.csv ordenando pelo número inteiro do nome (decrescente) e mtime como desempate."""
    if not directory.exists():
        return []

    def _sort_key(p: Path) -> tuple[int, float, str]:
        m = _SNAPSHOT_NUM_RE.search(p.stem)
        num = int(m.group(1)) if m else -1
        return (num, p.stat().st_mtime, p.name)

    files = sorted(directory.glob("snapshot_pkmn_*.csv"), key=_sort_key, reverse=True)
    return [f.name for f in files]


def get_auditoria_state(
    pre: str | None = None,
    pos: str | None = None,
    pedido: str | None = None,
    loja: str | None = None,
    tipo_filtro: str = "all",
) -> dict[str, Any]:
    """Lista snapshots, pedidos, relatórios e divergências filtráveis em data/auditoria/."""
    snapshots = _list_snapshots_desc(config.SNAPSHOTS_DIR)
    pedidos = _list_files_desc(config.PEDIDOS_DIR, "pedido_*.csv")
    relatorios = _list_files_desc(config.RELATORIOS_DIR, "*.csv")

    lojas_set: set[str] = set()
    for ped_name in pedidos:
        for row in _read_csv_rows(config.PEDIDOS_DIR / ped_name):
            st = (row.get("Loja") or row.get("loja") or "").strip()
            if st:
                lojas_set.add(st)

    # Também extrai lojas do log de carrinhos caso pedidos não tenha coluna Loja
    for row in _read_csv_rows(config.COMPRAS_DIR / "log_carrinhos_liga.csv", limit=200):
        st = (row.get("Loja") or "").strip()
        if st:
            lojas_set.add(st)

    lojas = sorted(lojas_set) or ["Admir das Garde", "Dellos TCG", "Mythos TCG"]
    selected_loja = loja if (loja and loja in lojas) else lojas[0]

    # Lê o último relatório correspondente à loja ou geral, se existir
    divergencias: list[dict[str, Any]] = []
    selected_report = None
    for rel_name in relatorios:
        if selected_loja.lower().replace(" ", "_") in rel_name.lower() or selected_report is None:
            selected_report = rel_name
            if selected_loja.lower().replace(" ", "_") in rel_name.lower():
                break

    if selected_report:
        for idx, r in enumerate(_read_csv_rows(config.RELATORIOS_DIR / selected_report, limit=200)):
            tipo = r.get("Divergencia") or r.get("Tipo") or r.get("Status") or "OK"
            divergencias.append(
                {
                    "id": idx,
                    "carta": r.get("Nome") or r.get("Carta") or "",
                    "esperado": r.get("Esperado") or r.get("Qtd_Pedido") or "1",
                    "recebido": r.get("Recebido") or r.get("Qtd_Snapshot") or "1",
                    "tipo": tipo,
                    "resolvido": tipo.upper() == "OK",
                }
            )

    total_div = len(divergencias)
    resolvidos = sum(1 for d in divergencias if d["resolvido"])
    filtered = [
        d for d in divergencias if tipo_filtro == "all" or d["tipo"].lower() == tipo_filtro.lower()
    ]

    default_pos = snapshots[0] if snapshots else ""
    default_pre = snapshots[1] if len(snapshots) > 1 else default_pos
    selected_pre = pre if (pre and pre in snapshots) else default_pre
    selected_pos = pos if (pos and pos in snapshots) else default_pos
    selected_pedido = pedido if (pedido and pedido in pedidos) else (pedidos[0] if pedidos else "")

    return {
        "snapshots": snapshots,
        "pedidos": pedidos,
        "relatorios": relatorios,
        "lojas": lojas,
        "selected": {
            "pre": selected_pre,
            "pos": selected_pos,
            "pedido": selected_pedido,
            "loja": selected_loja,
            "tipo": tipo_filtro,
        },
        "divergencias": filtered,
        "total_divergencias": total_div,
        "conferidos": resolvidos,
        "relatorio_ativo": selected_report,
    }


def _read_sqlite_cache_status(ttl_hours: int = 72) -> dict[str, Any]:
    db_path = config.VALUATION_CACHE_DIR / "valuation_cache.db"
    if not db_path.exists():
        return {"exists": False, "total": 0, "valid": 0, "expired": 0, "hit_pct": 0.0, "ttl_hours": ttl_hours}

    cutoff = (datetime.now() - timedelta(hours=ttl_hours)).isoformat()
    with sqlite3.connect(db_path) as conn:
        total = conn.execute("SELECT COUNT(*) FROM price_cache").fetchone()[0]
        valid = conn.execute("SELECT COUNT(*) FROM price_cache WHERE updated_at >= ?", (cutoff,)).fetchone()[0]
    expired = max(0, total - valid)
    hit_pct = round((valid / total) * 100, 1) if total > 0 else 0.0
    return {
        "exists": True,
        "total": total,
        "valid": valid,
        "expired": expired,
        "hit_pct": hit_pct,
        "ttl_hours": ttl_hours,
    }


def get_valuation_state(
    colecao: str = "all",
    raridade: str = "all",
    acabamento: str = "all",
    snapshot: str | None = None,
) -> dict[str, Any]:
    """Lê historico_consolidado.csv, historico_granular.parquet e cache SQLite."""
    snapshots = _list_files_desc(config.SNAPSHOTS_DIR, "snapshot_pkmn_*.csv")
    hist_csv = config.VALUATION_ANALYTICS_DIR / "historico_consolidado.csv"
    hist_rows = _read_csv_rows(hist_csv)

    # Série histórica agregada por data_coleta (usando dimensão COLECAO)
    by_date: dict[str, float] = {}
    for r in hist_rows:
        if (r.get("dimensao") or "").upper() == "COLECAO":
            dt = r.get("data_coleta") or ""
            by_date[dt] = round(by_date.get(dt, 0.0) + _to_float(r.get("valor_total_medio")), 2)

    history = [{"mes": k, "valor": v} for k, v in sorted(by_date.items())]

    parquet_path = config.VALUATION_ANALYTICS_DIR / "historico_granular.parquet"
    items: list[dict[str, Any]] = []
    total_base = 0.0
    total_filtrado = 0.0
    qtd_filtrada = 0
    sets_list: list[str] = []
    rarities_list: list[str] = []
    finishes_list: list[str] = []

    if parquet_path.exists():
        df = pd.read_parquet(parquet_path)
        if not df.empty:
            latest_date = df["data_coleta"].max()
            df = df[df["data_coleta"] == latest_date].copy()
            total_base = float(df["valor_total_medio"].fillna(0).sum())

            sets_list = sorted(df["set_code"].dropna().astype(str).unique().tolist())
            rarities_list = sorted(df["raridade"].dropna().astype(str).unique().tolist())
            finishes_list = sorted(df["variante_liga"].dropna().astype(str).unique().tolist())

            mask = pd.Series(True, index=df.index)
            if colecao != "all":
                mask &= df["set_code"].astype(str) == colecao
            if raridade != "all":
                mask &= df["raridade"].astype(str) == raridade
            if acabamento != "all":
                mask &= df["variante_liga"].astype(str) == acabamento

            fdf = df[mask].sort_values("valor_total_medio", ascending=False)
            total_filtrado = float(fdf["valor_total_medio"].fillna(0).sum())
            qtd_filtrada = int(fdf["quantidade_possuida"].fillna(0).sum())

            for _, row in fdf.head(50).iterrows():
                items.append(
                    {
                        "carta": f"{row.get('nome', '')} ({row.get('numero', '')})",
                        "set": str(row.get("set_code", "")),
                        "raridade": str(row.get("raridade", "")),
                        "acabamento": str(row.get("variante_liga", "")),
                        "qtd": int(row.get("quantidade_possuida") or 1),
                        "unit": round(float(row.get("preco_unitario_medio") or 0.0), 2),
                        "total": round(float(row.get("valor_total_medio") or 0.0), 2),
                    }
                )
    elif history:
        total_base = history[-1]["valor"]
        total_filtrado = total_base

    pct_patrimonio = round((total_filtrado / total_base) * 100, 1) if total_base > 0 else 0.0

    return {
        "snapshots": snapshots,
        "selected_snapshot": snapshot or (snapshots[0] if snapshots else ""),
        "total_base": round(total_base, 2),
        "total_filtrado": round(total_filtrado, 2),
        "qtd_filtrada": qtd_filtrada,
        "pct_patrimonio": pct_patrimonio,
        "history": history,
        "items": items,
        "filter_options": {
            "colecoes": sets_list,
            "raridades": rarities_list,
            "acabamentos": finishes_list,
        },
        "cache": _read_sqlite_cache_status(),
        "dashboard_exists": config.DASHBOARD_HTML_PATH.exists(),
    }


def get_home_status() -> dict[str, Any]:
    """Consolida KPIs reais de todos os 5 domínios para a Home e Sidebar."""
    rast = list_edicoes_status()
    otim = get_otimizador_state()
    carr = get_carrinhos_state()
    aud = get_auditoria_state()
    val = get_valuation_state()

    manual_count = sum(1 for q in carr["queue"] if q["status"] == "Ação Manual Necessária")

    return {
        "ultima_coleta": rast["ultima_coleta"],
        "total_faltantes": rast["total_faltantes"],
        "total_csvs": rast["total_csvs"],
        "total_edicoes": rast["total_edicoes"],
        "valor_estimado": val["total_base"],
        "cache": val["cache"],
        "manual_carrinhos": manual_count,
        "pedidos_auditoria": len(aud["pedidos"]),
        "divergencias_pendentes": aud["total_divergencias"] - aud["conferidos"],
        "acima_teto_count": otim["above_cap_total"],
        "sem_estoque_count": otim["out_of_stock_total"],
        "top_edicoes": sorted(
            [e for e in rast["edicoes"] if e["faltantes"] > 0],
            key=lambda x: x["faltantes"],
            reverse=True,
        )[:4],
    }
