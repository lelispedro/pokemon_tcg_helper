"""Servidor FastAPI local para a interface web do pokemon_tcg_helper."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

from pokemon_tcg import config, liga_navegacao
from pokemon_tcg.ui.jobs import JOB_MANAGER, JobConflictError
from pokemon_tcg.ui.security import PathTraversalError, resolve_safe_path, validate_data_or_config_path
from pokemon_tcg.ui.services import (
    get_auditoria_state,
    get_carrinhos_state,
    get_home_status,
    get_otimizador_state,
    get_valuation_state,
    list_edicoes_status,
    preview_edicao_csv,
)

STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"


class RastreamentoRunRequest(BaseModel):
    limpar: bool = False


class OtimizadorRunRequest(BaseModel):
    max_card_price: float | None = Field(default=20.0, gt=0)
    budget_target: float | None = Field(default=None, gt=0)
    max_stores: int = Field(default=4, ge=1, le=5)
    priority_sets: list[str] = Field(default_factory=list)
    strict_sets: bool = False
    ranking_edicoes: bool = False


class CarrinhosRunRequest(BaseModel):
    cenario: int | None = Field(default=3, ge=1, le=5)
    arquivo: str | None = None
    loja: str | None = None
    edicao: str | None = None
    abas: int = Field(default=2, ge=1, le=6)
    executar: bool = False
    best: bool = False


class RasparPedidoRequest(BaseModel):
    pedido: str = Field(..., min_length=2)


class CompararRequest(BaseModel):
    pre: str
    pos: str
    pedido: str
    loja: str


class ValuationRunRequest(BaseModel):
    snapshot: str
    ttl_hours: int = Field(default=72, ge=1, le=720)
    mock: bool = False


class JobActionRequest(BaseModel):
    action: str


class ShutdownRequest(BaseModel):
    force: bool = False


def _is_cdp_alive(cdp_endpoint: str, timeout: float = 0.6) -> bool:
    check_url = cdp_endpoint.rstrip("/") + "/json/version"
    try:
        with urllib.request.urlopen(check_url, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 400
    except Exception:
        return False


def _find_chrome_exe() -> str | None:
    candidates = [
        os.path.join(os.environ.get("ProgramFiles", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LocalAppData", ""), "Google", "Chrome", "Application", "chrome.exe"),
    ]
    for path in candidates:
        if path and Path(path).is_file():
            return path
    return shutil.which("chrome") or shutil.which("chrome.exe")


def _launch_chrome_cdp(cdp_endpoint: str) -> None:
    chrome_exe = _find_chrome_exe()
    if not chrome_exe:
        raise FileNotFoundError("chrome.exe não encontrado nos caminhos padrão.")
    parsed = urlparse(cdp_endpoint)
    port = parsed.port or 9222
    local_app_data = os.environ.get("LocalAppData") or str(Path.home() / "AppData" / "Local")
    profile_dir = Path(local_app_data) / "PokemonTCG_ChromeProfile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(
        [
            chrome_exe,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _run_module_with_argv(
    module_name: str,
    argv: list[str],
    pause_handler: Any,
) -> None:
    import importlib

    mod = importlib.import_module(module_name)
    orig_argv = list(sys.argv)
    prev_handler = liga_navegacao.set_pause_handler(pause_handler)
    try:
        sys.argv = argv
        mod.main()
    finally:
        sys.argv = orig_argv
        liga_navegacao.set_pause_handler(prev_handler)


def _start_job_or_409(kind: str, cmd: str, module_name: str, args: list[str]) -> dict[str, Any]:
    try:
        job = JOB_MANAGER.start_job(
            kind,
            cmd,
            lambda _job, ph, _emit: _run_module_with_argv(module_name, args, ph),
        )
        return job.to_dict()
    except JobConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def create_app() -> FastAPI:
    """Cria e configura a aplicação FastAPI local."""
    app = FastAPI(title="pokemon_tcg_helper UI", version="0.1.0")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        if not STATIC_INDEX.exists():
            raise HTTPException(status_code=404, detail="index.html não encontrado.")
        return HTMLResponse(STATIC_INDEX.read_text(encoding="utf-8"))

    @app.get("/api/health")
    def api_health() -> dict[str, Any]:
        active = JOB_MANAGER.get_active_job()
        return {
            "ok": True,
            "cdp_ok": _is_cdp_alive(config.CDP_ENDPOINT),
            "cdp_endpoint": config.CDP_ENDPOINT,
            "active_jobs": JOB_MANAGER.active_job_count(),
            "active_job": {"id": active.id, "kind": active.kind, "status": active.status} if active else None,
        }

    @app.post("/api/chrome/start")
    def api_chrome_start() -> dict[str, Any]:
        if _is_cdp_alive(config.CDP_ENDPOINT):
            return {"ok": True, "already_running": True, "cdp_endpoint": config.CDP_ENDPOINT}
        try:
            _launch_chrome_cdp(config.CDP_ENDPOINT)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        for _ in range(6):
            if _is_cdp_alive(config.CDP_ENDPOINT):
                break
            time.sleep(0.3)
        return {"ok": True, "already_running": False, "cdp_endpoint": config.CDP_ENDPOINT}

    @app.post("/api/shutdown")
    def api_shutdown(req: ShutdownRequest) -> dict[str, Any]:
        active = JOB_MANAGER.active_job_count()
        if active > 0 and not req.force:
            raise HTTPException(
                status_code=409,
                detail=f"Existem {active} job(s) em execução ou pausado(s). Confirme force=true para encerrar.",
            )
        server = getattr(app.state, "uvicorn_server", None)
        if server is not None:
            server.should_exit = True
        return {"ok": True, "shutting_down": True}

    @app.post("/api/restart")
    def api_restart(req: ShutdownRequest) -> dict[str, Any]:
        active = JOB_MANAGER.active_job_count()
        if active > 0 and not req.force:
            raise HTTPException(
                status_code=409,
                detail=f"Existem {active} job(s) em execução ou pausado(s). Confirme force=true para reiniciar.",
            )
        app.state.restart_requested = True
        server = getattr(app.state, "uvicorn_server", None)
        if server is not None:
            server.should_exit = True
        return {"ok": True, "restarting": True}

    @app.get("/api/home")
    def api_home() -> dict[str, Any]:
        return get_home_status()

    @app.get("/api/rastreamento")
    def api_rastreamento() -> dict[str, Any]:
        return list_edicoes_status()

    @app.get("/api/rastreamento/preview/{arquivo}")
    def api_rastreamento_preview(arquivo: str) -> dict[str, Any]:
        try:
            return preview_edicao_csv(arquivo)
        except PathTraversalError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/rastreamento/run")
    def api_rastreamento_run(req: RastreamentoRunRequest) -> dict[str, Any]:
        args = ["pokemon-tcg rastrear"]
        if req.limpar:
            args.append("--limpar")
        cmd = "python -m pokemon_tcg rastrear" + (" --limpar" if req.limpar else "")
        return _start_job_or_409("rastrear", cmd, "pokemon_tcg.faltantes.rastreador", args)

    @app.get("/api/otimizador")
    def api_otimizador(cenario: int | None = Query(default=None, ge=1, le=5)) -> dict[str, Any]:
        return get_otimizador_state(cenario=cenario)

    @app.post("/api/otimizador/run")
    def api_otimizador_run(req: OtimizadorRunRequest) -> dict[str, Any]:
        teto_arg = "none" if req.max_card_price is None else str(req.max_card_price)
        orcamento_arg = "none" if req.budget_target is None else str(req.budget_target)
        args = [
            "pokemon-tcg otimizar",
            "--teto",
            teto_arg,
            "--orcamento",
            orcamento_arg,
            "--max-lojas",
            str(req.max_stores),
        ]
        for sig in req.priority_sets:
            args.extend(["--edicao", sig])
        if req.strict_sets:
            args.append("--estrito")
        if req.ranking_edicoes:
            args.append("--ranking-edicoes")

        cmd = "python -m pokemon_tcg " + " ".join(args[1:])
        return _start_job_or_409("otimizar", cmd, "pokemon_tcg.precos.otimizador", args)

    @app.get("/api/carrinhos")
    def api_carrinhos(cenario: str | None = Query(default=None)) -> dict[str, Any]:
        try:
            return get_carrinhos_state(cenario=cenario)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/carrinhos/run")
    def api_carrinhos_run(req: CarrinhosRunRequest) -> dict[str, Any]:
        args = ["pokemon-tcg carrinho"]
        if req.arquivo:
            try:
                safe_arq = resolve_safe_path(config.COMPRAS_DIR, req.arquivo)
            except PathTraversalError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            args.extend(["--arquivo", safe_arq.name])
        elif req.cenario is not None:
            args.extend(["--cenario", str(req.cenario)])

        if req.best:
            args.append("--best")
        else:
            if req.loja and req.loja != "all":
                args.extend(["--loja", req.loja])
            if req.edicao and req.edicao != "all":
                args.extend(["--edicao", req.edicao])

        args.extend(["--abas", str(req.abas)])
        if req.executar:
            args.append("--executar")

        cmd = "python -m pokemon_tcg " + " ".join(args[1:])
        return _start_job_or_409("carrinho", cmd, "pokemon_tcg.carrinho.montador", args)

    @app.get("/api/auditoria")
    def api_auditoria(
        pre: str | None = None,
        pos: str | None = None,
        pedido: str | None = None,
        loja: str | None = None,
        tipo: str = "all",
    ) -> dict[str, Any]:
        return get_auditoria_state(pre=pre, pos=pos, pedido=pedido, loja=loja, tipo_filtro=tipo)

    @app.post("/api/auditoria/snapshot")
    def api_auditoria_snapshot() -> dict[str, Any]:
        args = ["pokemon-tcg snapshot"]
        return _start_job_or_409("snapshot", "python -m pokemon_tcg snapshot", "pokemon_tcg.auditoria.snapshot_pkmn", args)

    @app.post("/api/auditoria/raspar-pedido")
    def api_auditoria_raspar_pedido(req: RasparPedidoRequest) -> dict[str, Any]:
        code = req.pedido.strip().upper()
        args = ["pokemon-tcg raspar-pedido", "--pedido", code]
        return _start_job_or_409(
            "raspar-pedido",
            f"python -m pokemon_tcg raspar-pedido --pedido {code}",
            "pokemon_tcg.auditoria.raspar_pedido",
            args,
        )

    @app.post("/api/auditoria/comparar")
    def api_auditoria_comparar(req: CompararRequest) -> dict[str, Any]:
        try:
            pre_path = resolve_safe_path(config.SNAPSHOTS_DIR, req.pre)
            pos_path = resolve_safe_path(config.SNAPSHOTS_DIR, req.pos)
            pedido_path = resolve_safe_path(config.PEDIDOS_DIR, req.pedido)
        except PathTraversalError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if pre_path == pos_path:
            raise HTTPException(status_code=400, detail="--pre e --pos não podem apontar para o mesmo snapshot.")

        args = [
            "pokemon-tcg comparar",
            "--pre",
            str(pre_path),
            "--pos",
            str(pos_path),
            "--pedido",
            str(pedido_path),
            "--loja",
            req.loja,
            "--sem-interacao",
        ]
        cmd = (
            f"python -m pokemon_tcg comparar --pre data/auditoria/snapshots/{pre_path.name} "
            f"--pos data/auditoria/snapshots/{pos_path.name} "
            f'--pedido data/auditoria/pedidos/{pedido_path.name} --loja "{req.loja}"'
        )
        return _start_job_or_409("comparar", cmd, "pokemon_tcg.auditoria.comparar", args)

    @app.get("/api/valuation")
    def api_valuation(
        colecao: str = "all",
        raridade: str = "all",
        acabamento: str = "all",
        snapshot: str | None = None,
    ) -> dict[str, Any]:
        return get_valuation_state(
            colecao=colecao,
            raridade=raridade,
            acabamento=acabamento,
            snapshot=snapshot,
        )

    @app.post("/api/valuation/run")
    def api_valuation_run(req: ValuationRunRequest) -> dict[str, Any]:
        try:
            snap_path = validate_data_or_config_path(req.snapshot)
        except PathTraversalError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        args = [
            "pokemon-tcg valuation",
            "--snapshot",
            str(snap_path),
            "--ttl-hours",
            str(req.ttl_hours),
        ]
        if req.mock:
            args.append("--mock")
        cmd = f"python -m pokemon_tcg valuation --snapshot {req.snapshot} --ttl-hours {req.ttl_hours}"
        return _start_job_or_409("valuation", cmd, "pokemon_tcg.valuation.run_valuation", args)

    @app.get("/api/valuation/dashboard", response_class=HTMLResponse)
    def api_valuation_dashboard() -> HTMLResponse:
        if not config.DASHBOARD_HTML_PATH.exists():
            raise HTTPException(
                status_code=404,
                detail="Dashboard ainda não gerado. Execute o comando 'dashboard' ou recalcule o valuation.",
            )
        return HTMLResponse(config.DASHBOARD_HTML_PATH.read_text(encoding="utf-8"))

    @app.post("/api/valuation/dashboard/run")
    def api_valuation_dashboard_run() -> dict[str, Any]:
        return _start_job_or_409(
            "dashboard",
            "python -m pokemon_tcg dashboard",
            "pokemon_tcg.valuation.dashboard",
            ["pokemon-tcg dashboard"],
        )

    @app.post("/api/jobs/abort-active")
    def api_jobs_abort_active() -> dict[str, Any]:
        try:
            return JOB_MANAGER.abort_active_job()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/api/jobs/{job_id}")
    def api_job_status(job_id: str) -> dict[str, Any]:
        job = JOB_MANAGER.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job não encontrado.")
        return job.to_dict()

    @app.post("/api/jobs/{job_id}/action")
    def api_job_action(job_id: str, req: JobActionRequest) -> dict[str, Any]:
        try:
            action = JOB_MANAGER.submit_action(job_id, req.action)
            return {"ok": True, "job_id": job_id, "action": action}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/jobs/{job_id}/events")
    async def api_job_events(job_id: str) -> StreamingResponse:
        job = JOB_MANAGER.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job não encontrado.")

        aq = await JOB_MANAGER.subscribe(job_id)

        async def _stream():
            try:
                snapshot = job.to_dict()
                yield f"data: {json.dumps({'type': 'init', 'job': snapshot})}\n\n"
                if snapshot["status"] in {"completed", "failed", "aborted"}:
                    return
                while True:
                    try:
                        event = await asyncio.wait_for(aq.get(), timeout=15.0)
                        yield f"data: {json.dumps(event)}\n\n"
                        if event.get("type") == "done":
                            break
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                JOB_MANAGER.unsubscribe(job_id, aq)

        return StreamingResponse(_stream(), media_type="text/event-stream")

    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Inicia o servidor web local do pokemon_tcg_helper.")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Endereço de bind (restrito a 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8000, help="Porta HTTP local (padrão: 8000).")
    parser.add_argument("--no-browser", action="store_true", help="Não abre o navegador automaticamente.")
    args = parser.parse_args(argv)

    if args.host not in {"127.0.0.1", "localhost"}:
        raise ValueError("Por segurança, o servidor UI só pode escutar em 127.0.0.1 (localhost).")

    if sys.stdout is None or sys.stderr is None:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        log_path = config.DATA_DIR / "ui_server.log"
        log_stream = log_path.open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_stream
        if sys.stderr is None:
            sys.stderr = log_stream

    url = f"http://127.0.0.1:{args.port}"
    print(f"Iniciando interface web em {url} (Ctrl+C para encerrar)")
    if not args.no_browser:
        webbrowser.open(url)
    app = create_app()
    app.state.restart_requested = False
    use_colors = bool(sys.stdout and hasattr(sys.stdout, "isatty") and sys.stdout.isatty())
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="info", use_colors=use_colors)
    server = uvicorn.Server(uv_config)
    app.state.uvicorn_server = server
    server.run()

    if getattr(app.state, "restart_requested", False):
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "pokemon_tcg",
                "ui",
                "--host",
                "127.0.0.1",
                "--port",
                str(args.port),
                "--no-browser",
            ],
            cwd=str(config.PROJECT_ROOT),
        )
