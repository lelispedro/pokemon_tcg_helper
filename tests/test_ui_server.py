"""Testes para o servidor local, segurança de paths, filtros e gerenciador de jobs da UI."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pokemon_tcg import cli
from pokemon_tcg.ui.jobs import JobManager, normalize_action
from pokemon_tcg.ui.security import PathTraversalError, resolve_safe_path, validate_data_or_config_path
from pokemon_tcg.ui.server import create_app, main as server_main


def test_cli_preserva_comandos_e_registra_ui() -> None:
    expected = {"rastrear", "otimizar", "carrinho", "snapshot", "raspar-pedido", "comparar", "valuation", "dashboard", "ui"}
    assert expected.issubset(set(cli.COMANDOS.keys()))


def test_resolve_safe_path_bloqueia_traversal(tmp_path: Path) -> None:
    base = tmp_path / "data"
    base.mkdir()
    inside = resolve_safe_path(base, "edicoes/test.csv")
    assert inside == (base / "edicoes/test.csv").resolve()

    with pytest.raises(PathTraversalError):
        resolve_safe_path(base, "../config/colecoes.json")

    with pytest.raises(PathTraversalError):
        validate_data_or_config_path(str(tmp_path / "fora.csv"))


def test_api_endpoints_serializam_estado_e_filtros() -> None:
    client = TestClient(create_app())

    r_index = client.get("/")
    assert r_index.status_code == 200
    assert "Pokémon TCG Helper" in r_index.text
    assert "https://github.com/lelispedro/pokemon_tcg_helper" in r_index.text
    assert "pokemon_tcg_helper" in r_index.text

    r_home = client.get("/api/home")
    assert r_home.status_code == 200
    home_data = r_home.json()
    assert "total_faltantes" in home_data
    assert "valor_estimado" in home_data

    r_rast = client.get("/api/rastreamento")
    assert r_rast.status_code == 200
    assert "edicoes" in r_rast.json()

    r_otim = client.get("/api/otimizador")
    assert r_otim.status_code == 200
    assert "scenarios" in r_otim.json()

    r_carr = client.get("/api/carrinhos")
    assert r_carr.status_code == 200
    assert "queue" in r_carr.json()

    r_aud = client.get("/api/auditoria", params={"tipo": "Faltando"})
    assert r_aud.status_code == 200
    aud_data = r_aud.json()
    assert aud_data["selected"]["tipo"] == "Faltando"
    assert all(d["tipo"].lower() == "faltando" for d in aud_data["divergencias"])

    r_val = client.get("/api/valuation", params={"colecao": "PRE", "raridade": "IR"})
    assert r_val.status_code == 200
    val_data = r_val.json()
    assert "cache" in val_data
    assert all(it["set"] == "PRE" and it["raridade"] == "IR" for it in val_data["items"])


def test_api_bloqueia_path_traversal_e_snapshots_iguais() -> None:
    client = TestClient(create_app())

    r_prev = client.get("/api/rastreamento/preview/..%2F..%2Fpyproject.toml")
    assert r_prev.status_code in {400, 404}

    r_prev_bs = client.get("/api/rastreamento/preview/..%5C..%5Cpyproject.toml")
    assert r_prev_bs.status_code == 400

    r_same = client.post(
        "/api/auditoria/comparar",
        json={
            "pre": "snapshot_pkmn_006.csv",
            "pos": "snapshot_pkmn_006.csv",
            "pedido": "pedido_MP1399526.csv",
            "loja": "Admir das Garde",
        },
    )
    assert r_same.status_code == 400

    r_val_trav = client.post(
        "/api/valuation/run",
        json={"snapshot": "../../etc/passwd", "ttl_hours": 72},
    )
    assert r_val_trav.status_code == 400


def test_server_main_rejeita_host_nao_local() -> None:
    with pytest.raises(ValueError):
        server_main(["--host", "0.0.0.0", "--no-browser"])


def test_job_manager_pausa_e_retoma_sem_input_bloqueante() -> None:
    assert normalize_action("c") == "continuar"
    assert normalize_action("m") == "manual"
    assert normalize_action("r") == "repetir"
    assert normalize_action("p") == "pular"
    assert normalize_action("s") == "sair"
    assert normalize_action("invalida") is None

    jm = JobManager()
    actions_received: list[str] = []

    def worker(_job, pause_handler, emit):
        emit("etapa 1", "dim", 30)
        act1 = pause_handler(None, "Captcha", "PRE 001", "https://example.com")
        actions_received.append(act1)
        emit("etapa 2", "ok", 100)

    job = jm.start_job("teste", "python -m pokemon_tcg rastrear", worker, capture_stdio=False)

    for _ in range(50):
        cur = jm.get_job(job.id)
        if cur and cur.status == "paused":
            break
        time.sleep(0.02)

    assert jm.get_job(job.id).status == "paused"

    # Envia repetir (mantém pausado) e depois manual (retoma e conclui)
    assert jm.submit_action(job.id, "r") == "repetir"
    time.sleep(0.05)
    assert jm.get_job(job.id).status == "paused"

    assert jm.submit_action(job.id, "m") == "manual"
    for _ in range(50):
        cur = jm.get_job(job.id)
        if cur and cur.status == "completed":
            break
        time.sleep(0.02)

    final_job = jm.get_job(job.id)
    assert final_job.status == "completed"
    assert actions_received == ["manual"]


def test_job_manager_aborta_com_sair_e_endpoint_action() -> None:
    client = TestClient(create_app())
    from pokemon_tcg.ui.server import JOB_MANAGER

    def worker(_job, pause_handler, _emit):
        pause_handler(None, "Sessão", "JTG 010", "https://example.com")

    job = JOB_MANAGER.start_job("teste-abort", "cmd", worker, capture_stdio=False)
    for _ in range(50):
        if JOB_MANAGER.get_job(job.id).status == "paused":
            break
        time.sleep(0.02)

    r_bad = client.post(f"/api/jobs/{job.id}/action", json={"action": "xyz"})
    assert r_bad.status_code == 400

    r_ok = client.post(f"/api/jobs/{job.id}/action", json={"action": "s"})
    assert r_ok.status_code == 200
    assert r_ok.json()["action"] == "sair"

    for _ in range(50):
        if JOB_MANAGER.get_job(job.id).status == "aborted":
            break
        time.sleep(0.02)

    assert JOB_MANAGER.get_job(job.id).status == "aborted"


def test_api_retorna_409_para_job_concorrente() -> None:
    client = TestClient(create_app())
    from pokemon_tcg.ui.server import JOB_MANAGER

    def blocking_worker(_job, pause_handler, _emit):
        pause_handler(None, "Bloqueio", "PRE 001", "https://example.com")

    job = JOB_MANAGER.start_job("bloqueador", "cmd", blocking_worker, capture_stdio=False)
    for _ in range(50):
        if JOB_MANAGER.get_job(job.id).status == "paused":
            break
        time.sleep(0.02)

    try:
        r_conflict = client.post("/api/rastreamento/run", json={"limpar": False})
        assert r_conflict.status_code == 409
        assert "job ativo" in r_conflict.json()["detail"].lower()
    finally:
        JOB_MANAGER.submit_action(job.id, "s")
        for _ in range(50):
            if JOB_MANAGER.get_job(job.id).status == "aborted":
                break
            time.sleep(0.02)


def test_otimizador_run_aceita_none_e_ranking_edicoes(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app())
    captured: dict[str, object] = {}

    def fake_run_module(module_name: str, argv: list[str], _ph) -> None:
        captured["module"] = module_name
        captured["argv"] = list(argv)

    monkeypatch.setattr("pokemon_tcg.ui.server._run_module_with_argv", fake_run_module)

    resp = client.post(
        "/api/otimizador/run",
        json={
            "max_card_price": None,
            "budget_target": None,
            "max_stores": 4,
            "priority_sets": ["PRE", "SSP"],
            "strict_sets": True,
            "ranking_edicoes": True,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "--teto none" in data["command"]
    assert "--orcamento none" in data["command"]
    assert "--max-lojas 4" in data["command"]
    assert "--ranking-edicoes" in data["command"]
    assert "--estrito" in data["command"]

    from pokemon_tcg.ui.server import JOB_MANAGER

    for _ in range(50):
        if JOB_MANAGER.get_job(data["id"]).status == "completed":
            break
        time.sleep(0.02)

    assert captured["module"] == "pokemon_tcg.precos.otimizador"
    assert "--teto" in captured["argv"]
    assert "--ranking-edicoes" in captured["argv"]


def test_otimizador_state_nao_trunca_lojas_em_10_itens() -> None:
    from pokemon_tcg.ui.services import get_otimizador_state

    state = get_otimizador_state(cenario=3)
    if state["store_details"]:
        max_len = max(len(items) for items in state["store_details"].values())
        assert max_len > 10


def test_api_health_e_chrome_start(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app())

    monkeypatch.setattr("pokemon_tcg.ui.server._is_cdp_alive", lambda _ep: False)
    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    h = r_health.json()
    assert h["ok"] is True
    assert h["cdp_ok"] is False
    assert "cdp_endpoint" in h
    assert isinstance(h["active_jobs"], int)

    # Quando Chrome já está rodando
    monkeypatch.setattr("pokemon_tcg.ui.server._is_cdp_alive", lambda _ep: True)
    r_already = client.post("/api/chrome/start")
    assert r_already.status_code == 200
    assert r_already.json()["already_running"] is True

    # Quando Chrome não está rodando e é iniciado com sucesso (mockado)
    monkeypatch.setattr("pokemon_tcg.ui.server._is_cdp_alive", lambda _ep: False)
    launched: list[str] = []
    monkeypatch.setattr("pokemon_tcg.ui.server._launch_chrome_cdp", lambda ep: launched.append(ep))
    monkeypatch.setattr("pokemon_tcg.ui.server.time.sleep", lambda _s: None)
    r_start = client.post("/api/chrome/start")
    assert r_start.status_code == 200
    assert r_start.json()["already_running"] is False
    assert len(launched) == 1

    # Quando chrome.exe não é encontrado -> 500
    def _raise_not_found(_ep: str) -> None:
        raise FileNotFoundError("chrome.exe não encontrado")

    monkeypatch.setattr("pokemon_tcg.ui.server._launch_chrome_cdp", _raise_not_found)
    r_missing = client.post("/api/chrome/start")
    assert r_missing.status_code == 500


def test_api_shutdown_409_com_job_ativo_e_200_com_force() -> None:
    app = create_app()

    class DummyServer:
        should_exit = False

    dummy = DummyServer()
    app.state.uvicorn_server = dummy
    client = TestClient(app)
    from pokemon_tcg.ui.server import JOB_MANAGER

    def blocking_worker(_job, pause_handler, _emit):
        pause_handler(None, "Pausa", "PRE 001", "https://example.com")

    job = JOB_MANAGER.start_job("shutdown-test", "cmd", blocking_worker, capture_stdio=False)
    for _ in range(50):
        if JOB_MANAGER.get_job(job.id).status == "paused":
            break
        time.sleep(0.02)

    try:
        r_409 = client.post("/api/shutdown", json={"force": False})
        assert r_409.status_code == 409

        r_200 = client.post("/api/shutdown", json={"force": True})
        assert r_200.status_code == 200
        assert r_200.json()["shutting_down"] is True
        assert dummy.should_exit is True
    finally:
        JOB_MANAGER.submit_action(job.id, "s")
        for _ in range(50):
            if JOB_MANAGER.get_job(job.id).status == "aborted":
                break
            time.sleep(0.02)


def test_server_main_suporta_pythonw_sem_stdout_stderr(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import sys
    import uvicorn
    from pokemon_tcg import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    captured: dict[str, object] = {}

    def fake_run(self) -> None:
        captured["use_colors"] = self.config.use_colors
        captured["host"] = self.config.host

    monkeypatch.setattr(uvicorn.Server, "run", fake_run)

    try:
        server_main(["--no-browser", "--port", "8765"])
        assert captured["use_colors"] is False
        assert captured["host"] == "127.0.0.1"
        assert (tmp_path / "ui_server.log").exists()
    finally:
        for stream in (sys.stdout, sys.stderr):
            if stream is not None and not stream.closed:
                stream.close()


def test_otimizador_le_preco_brl_e_subtotal_loja_schema_real(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from pokemon_tcg import config

    compras_dir = tmp_path / "compras"
    compras_dir.mkdir()
    (compras_dir / "resumo_cenarios_lojas.csv").write_text(
        "Cenario_Max_Lojas,Lojas_Usadas,Cartas_Cobertas,Total_Cartas_Disponiveis,Cobertura_Pct,Custo_Cartas_BRL,Lojas_Selecionadas,Metodo_Otimizacao\n"
        "2,2,2,10,20.0%,12.50,Loja Teste,milp\n",
        encoding="utf-8",
    )
    (compras_dir / "carrinho_cenario_2_lojas.csv").write_text(
        "Loja,Qtd_Cartas_Loja,Subtotal_Loja_BRL,Edição,Número,Nome,Variante,Preço BRL,Estado,Média Mercado BRL,Economia vs Média BRL,Link direto da LigaPokémon\n"
        "Loja Teste,2,12.50,30th Celebration (30C),001,Exeggcute,Holofoil,0.21,NM,0.25,0.04,https://example.com/1\n"
        "Loja Teste,2,12.50,30th Celebration (30C),002,Alolan Exeggutor,Holofoil,12.29,NM,13.00,0.71,https://example.com/2\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "COMPRAS_DIR", compras_dir)

    client = TestClient(create_app())
    resp = client.get("/api/otimizador", params={"cenario": 2})
    assert resp.status_code == 200
    data = resp.json()
    assert data["store_totals"]["Loja Teste"] == 12.50
    items = data["store_details"]["Loja Teste"]
    assert len(items) == 2
    assert items[0]["preco"] == 0.21
    assert items[1]["preco"] == 12.29
    assert all(it["preco"] > 0 for it in items)


def test_api_restart_409_com_job_ativo_e_200_com_force() -> None:
    app = create_app()

    class DummyServer:
        should_exit = False

    dummy = DummyServer()
    app.state.uvicorn_server = dummy
    app.state.restart_requested = False
    client = TestClient(app)
    from pokemon_tcg.ui.server import JOB_MANAGER

    def blocking_worker(_job, pause_handler, _emit):
        pause_handler(None, "Pausa", "PRE 001", "https://example.com")

    job = JOB_MANAGER.start_job("restart-test", "cmd", blocking_worker, capture_stdio=False)
    for _ in range(50):
        if JOB_MANAGER.get_job(job.id).status == "paused":
            break
        time.sleep(0.02)

    try:
        r_409 = client.post("/api/restart", json={"force": False})
        assert r_409.status_code == 409

        r_200 = client.post("/api/restart", json={"force": True})
        assert r_200.status_code == 200
        assert r_200.json()["restarting"] is True
        assert app.state.restart_requested is True
        assert dummy.should_exit is True
    finally:
        JOB_MANAGER.submit_action(job.id, "s")
        for _ in range(50):
            if JOB_MANAGER.get_job(job.id).status == "aborted":
                break
            time.sleep(0.02)


def test_server_main_faz_respawn_quando_restart_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    import uvicorn

    app_ref: dict[str, object] = {}

    def fake_run(self) -> None:
        app_ref["app"] = self.config.app
        self.config.app.state.restart_requested = True

    popen_calls: list[tuple[list[str], str | None]] = []

    def fake_popen(cmd, cwd=None, **_kwargs):
        popen_calls.append((list(cmd), cwd))
        return None

    monkeypatch.setattr(uvicorn.Server, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    server_main(["--no-browser", "--port", "8765"])

    assert len(popen_calls) == 1
    cmd, cwd = popen_calls[0]
    assert "-m" in cmd and "pokemon_tcg" in cmd and "ui" in cmd
    assert "--port" in cmd and "8765" in cmd
    assert "--no-browser" in cmd
    assert cwd is not None


def test_pause_handler_funciona_com_alias_e_stdin_none(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types
    from pokemon_tcg.liga_navegacao import aguardar_resolucao_humana_terminal as _aguardar_alias
    from pokemon_tcg.ui.server import JOB_MANAGER, _run_module_with_argv

    monkeypatch.setattr(sys, "stdin", None)

    acoes_recebidas: list[str] = []
    fake_mod = types.ModuleType("fake_rastreador_mod")

    def fake_main() -> None:
        resp = _aguardar_alias(None, "Captcha detectado", "PRE 001", "https://example.com")
        acoes_recebidas.append(resp)

    fake_mod.main = fake_main  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fake_rastreador_mod", fake_mod)

    client = TestClient(create_app())
    job = JOB_MANAGER.start_job(
        "rastrear-alias",
        "python -m pokemon_tcg rastrear",
        lambda _j, ph, _e: _run_module_with_argv("fake_rastreador_mod", ["pokemon-tcg rastrear"], ph),
        capture_stdio=False,
    )

    for _ in range(50):
        if JOB_MANAGER.get_job(job.id).status == "paused":
            break
        time.sleep(0.02)

    assert JOB_MANAGER.get_job(job.id).status == "paused"

    r_act = client.post(f"/api/jobs/{job.id}/action", json={"action": "p"})
    assert r_act.status_code == 200
    assert r_act.json()["action"] == "pular"

    for _ in range(50):
        if JOB_MANAGER.get_job(job.id).status == "completed":
            break
        time.sleep(0.02)

    assert JOB_MANAGER.get_job(job.id).status == "completed"
    assert acoes_recebidas == ["pular"]


def test_abort_active_job_404_paused_running_e_health() -> None:
    client = TestClient(create_app())
    from pokemon_tcg.ui.server import JOB_MANAGER

    # Sem job ativo -> 404 e active_job=None
    r_404 = client.post("/api/jobs/abort-active")
    assert r_404.status_code == 404
    assert client.get("/api/health").json()["active_job"] is None

    # 1. Job paused -> abort-active transiciona para aborted
    def paused_worker(_job, pause_handler, _emit):
        pause_handler(None, "Captcha", "PRE 001", "https://example.com")

    j_paused = JOB_MANAGER.start_job("abort-paused", "cmd", paused_worker, capture_stdio=False)
    for _ in range(50):
        if JOB_MANAGER.get_job(j_paused.id).status == "paused":
            break
        time.sleep(0.02)

    h1 = client.get("/api/health").json()
    assert h1["active_job"] == {"id": j_paused.id, "kind": "abort-paused", "status": "paused"}

    r_abort_p = client.post("/api/jobs/abort-active")
    assert r_abort_p.status_code == 200
    assert r_abort_p.json()["status"] == "aborting"

    for _ in range(50):
        if JOB_MANAGER.get_job(j_paused.id).status == "aborted":
            break
        time.sleep(0.02)
    assert JOB_MANAGER.get_job(j_paused.id).status == "aborted"

    # 2. Job running em loop Python -> abort-active injeta UserAbortException -> aborted
    def running_worker(_job, _ph, _emit):
        while True:
            time.sleep(0.02)

    j_running = JOB_MANAGER.start_job("abort-running", "cmd", running_worker, capture_stdio=False)
    time.sleep(0.05)

    h2 = client.get("/api/health").json()
    assert h2["active_job"] == {"id": j_running.id, "kind": "abort-running", "status": "running"}

    r_abort_r = client.post("/api/jobs/abort-active")
    assert r_abort_r.status_code == 200

    for _ in range(80):
        if JOB_MANAGER.get_job(j_running.id).status == "aborted":
            break
        time.sleep(0.02)
    assert JOB_MANAGER.get_job(j_running.id).status == "aborted"


def test_auditoria_ordena_snapshots_por_numero_e_seleciona_penultimo_e_ultimo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os
    from pokemon_tcg import config

    snaps_dir = tmp_path / "snapshots"
    peds_dir = tmp_path / "pedidos"
    rels_dir = tmp_path / "relatorios"
    snaps_dir.mkdir()
    peds_dir.mkdir()
    rels_dir.mkdir()

    s1 = snaps_dir / "snapshot_pkmn_001.csv"
    s2 = snaps_dir / "snapshot_pkmn_002.csv"
    s3 = snaps_dir / "snapshot_pkmn_003.csv"
    for p in (s1, s2, s3):
        p.write_text("Edicao,Numero,Nome\n", encoding="utf-8")

    # Inverte mtime propositalmente: 001 mais recente, 003 mais antigo
    now = time.time()
    os.utime(s3, (now - 300, now - 300))
    os.utime(s2, (now - 200, now - 200))
    os.utime(s1, (now - 100, now - 100))

    monkeypatch.setattr(config, "SNAPSHOTS_DIR", snaps_dir)
    monkeypatch.setattr(config, "PEDIDOS_DIR", peds_dir)
    monkeypatch.setattr(config, "RELATORIOS_DIR", rels_dir)

    client = TestClient(create_app())
    resp = client.get("/api/auditoria")
    assert resp.status_code == 200
    data = resp.json()
    assert data["snapshots"] == ["snapshot_pkmn_003.csv", "snapshot_pkmn_002.csv", "snapshot_pkmn_001.csv"]
    assert data["selected"]["pre"] == "snapshot_pkmn_002.csv"
    assert data["selected"]["pos"] == "snapshot_pkmn_003.csv"


def test_api_valuation_dashboard_200_e_404(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from pokemon_tcg import config

    dash_path = tmp_path / "dashboard_colecao.html"
    monkeypatch.setattr(config, "DASHBOARD_HTML_PATH", dash_path)
    client = TestClient(create_app())

    r_404 = client.get("/api/valuation/dashboard")
    assert r_404.status_code == 404
    assert "Dashboard ainda não gerado" in r_404.json()["detail"]

    dash_path.write_text("<html><body><h1>Dashboard Teste</h1></body></html>", encoding="utf-8")
    r_200 = client.get("/api/valuation/dashboard")
    assert r_200.status_code == 200
    assert "Dashboard Teste" in r_200.text


def test_api_carrinhos_filtra_lojas_e_edicoes_por_cenario(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from pokemon_tcg import config

    compras_dir = tmp_path / "compras"
    compras_dir.mkdir()
    (compras_dir / "carrinho_cenario_1_lojas.csv").write_text(
        "Loja,Edição,Nome,Preço BRL\n"
        "Loja Alfa,Surging Sparks (SSP),Pikachu ex,20.00\n",
        encoding="utf-8",
    )
    (compras_dir / "carrinho_cenario_2_lojas.csv").write_text(
        "Loja,Edição,Nome,Preço BRL\n"
        "Loja Beta,Prismatic Evolutions (PRE),Umbreon ex,15.00\n"
        "Loja Gama,30th Celebration (30C),Exeggcute,0.21\n"
        "Loja Beta,Prismatic Evolutions (PRE),Eevee,5.00\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "COMPRAS_DIR", compras_dir)

    client = TestClient(create_app())

    r1 = client.get("/api/carrinhos", params={"cenario": "1"})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["selected_cenario"] == "1"
    assert [s["value"] for s in d1["stores"]] == ["Loja Alfa"]
    assert d1["editions"] == [{"value": "SSP", "label": "Surging Sparks (SSP)"}]

    r2 = client.get("/api/carrinhos", params={"cenario": "2"})
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["selected_cenario"] == "2"
    assert d2["stores"] == [
        {"value": "Loja Beta", "label": "Loja Beta (2 cartas)"},
        {"value": "Loja Gama", "label": "Loja Gama (1 cartas)"},
    ]
    assert d2["editions"] == [
        {"value": "30C", "label": "30th Celebration (30C)"},
        {"value": "PRE", "label": "Prismatic Evolutions (PRE)"},
    ]

    r_bad = client.get("/api/carrinhos", params={"cenario": "../etc"})
    assert r_bad.status_code == 400
