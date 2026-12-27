"""Gerenciador de jobs em background com pausa não bloqueante para a UI."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import io
import queue
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from pokemon_tcg.liga_navegacao import UserAbortException

VALID_ACTIONS: dict[str, str] = {
    "": "continuar",
    "c": "continuar",
    "continuar": "continuar",
    "m": "manual",
    "manual": "manual",
    "r": "repetir",
    "repetir": "repetir",
    "p": "pular",
    "pular": "pular",
    "s": "sair",
    "sair": "sair",
    "a": "sair",
    "abortar": "sair",
}


def normalize_action(raw: str) -> str | None:
    """Normaliza comandos do operador ([c / m / r / p / s]) para ações canônicas."""
    return VALID_ACTIONS.get((raw or "").strip().lower())


@dataclass
class JobRecord:
    """Estado serializável de um job disparado pela interface web."""

    id: str
    kind: str
    command: str
    status: str = "running"  # running | paused | completed | failed | aborted
    progress: int = 0
    logs: list[dict[str, str]] = field(default_factory=list)
    pause_context: dict[str, str] | None = None
    created_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    finished_at: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "command": self.command,
            "status": self.status,
            "progress": self.progress,
            "logs": list(self.logs),
            "pause_context": dict(self.pause_context) if self.pause_context else None,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "error": self.error,
        }


class _LineStream(io.TextIOBase):
    """Redireciona stdout/stderr linha a linha para os logs do job."""

    def __init__(self, emit_fn: Callable[[str, str], None], level: str = "dim") -> None:
        self._emit = emit_fn
        self._level = level
        self._buf = ""

    def write(self, s: str) -> int:
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self._emit(line, self._level)
        return len(s)

    def flush(self) -> None:
        if self._buf.strip():
            self._emit(self._buf.strip(), self._level)
            self._buf = ""


class JobConflictError(RuntimeError):
    """Erro levantado ao tentar iniciar um job enquanto outro está ativo."""


class JobManager:
    """Gerencia execução assíncrona em threads com fila de comandos para pausas manuais."""

    def __init__(self) -> None:
        self._jobs: dict[str, JobRecord] = {}
        self._action_queues: dict[str, queue.Queue[str]] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]]] = {}
        self._lock = threading.Lock()

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [j.to_dict() for j in self._jobs.values()]

    def active_job_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if j.status in {"running", "paused"})

    def get_active_job(self) -> JobRecord | None:
        with self._lock:
            for j in self._jobs.values():
                if j.status in {"running", "paused"}:
                    return j
            return None

    def abort_active_job(self) -> dict[str, Any]:
        """Solicita interrupção do job ativo (paused via fila, running via UserAbortException)."""
        with self._lock:
            active: JobRecord | None = None
            for j in self._jobs.values():
                if j.status in {"running", "paused"}:
                    active = j
                    break
            if active is None:
                raise KeyError("Nenhum job ativo para interromper.")
            job_id = active.id
            kind = active.kind
            status = active.status
            aq = self._action_queues.get(job_id)
            thread = self._threads.get(job_id)

        if status == "paused" and aq is not None:
            aq.put("sair")
            return {"ok": True, "job_id": job_id, "kind": kind, "status": "aborting"}

        self.emit_log(job_id, "⏹ Interrupção solicitada pelo operador...", "warn")
        if thread is not None and thread.is_alive() and thread.ident is not None:
            res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
                ctypes.c_ulong(thread.ident),
                ctypes.py_object(UserAbortException),
            )
            if res > 1:
                ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread.ident), None)
                raise RuntimeError("Falha ao injetar interrupção na thread do job.")
        return {"ok": True, "job_id": job_id, "kind": kind, "status": "aborting"}

    def _publish(self, job_id: str, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers.get(job_id, []))
        for loop, aq in subs:
            if not loop.is_closed():
                loop.call_soon_threadsafe(aq.put_nowait, event)

    def emit_log(self, job_id: str, text: str, level: str = "dim", progress: int | None = None) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        entry = {"ts": ts, "level": level, "text": text}
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job.logs.append(entry)
            if progress is not None:
                job.progress = max(0, min(100, progress))
            status = job.status
            prog = job.progress
        self._publish(job_id, {"type": "log", "entry": entry, "status": status, "progress": prog})

    def make_pause_handler(self, job_id: str) -> Callable[[Any, str, str, str], str]:
        """Retorna um pause_handler compatível com liga_navegacao sem bloquear em input()."""

        def _handler(page: Any, motivo: str, contexto_carta: str, url: str) -> str:
            with self._lock:
                job = self._jobs.get(job_id)
                aq = self._action_queues.get(job_id)
                if not job or not aq:
                    raise UserAbortException("Job encerrado.")
                job.status = "paused"
                job.pause_context = {
                    "motivo": motivo,
                    "contexto_carta": contexto_carta,
                    "url": url,
                }
            self.emit_log(
                job_id,
                f"⚠️ Intervenção manual necessária ({contexto_carta}): {motivo}",
                "warn",
            )
            self._publish(
                job_id,
                {
                    "type": "pause",
                    "status": "paused",
                    "pause_context": {"motivo": motivo, "contexto_carta": contexto_carta, "url": url},
                },
            )

            while True:
                action = aq.get()
                if action == "sair":
                    with self._lock:
                        if job := self._jobs.get(job_id):
                            job.pause_context = None
                    self.emit_log(job_id, "[ACTION] sair -> encerrando job com segurança", "err")
                    raise UserAbortException("Execução encerrada pelo operador via UI.")

                if action == "repetir":
                    self.emit_log(job_id, f"[ACTION] repetir -> aguardando nova verificação para {contexto_carta}", "warn")
                    continue

                with self._lock:
                    if job := self._jobs.get(job_id):
                        job.status = "running"
                        job.pause_context = None
                self.emit_log(job_id, f"[ACTION] {action} -> retomando ({contexto_carta})", "ok")
                self._publish(job_id, {"type": "resume", "status": "running", "action": action})
                return action

        return _handler

    def submit_action(self, job_id: str, raw_action: str) -> str:
        """Envia uma ação do operador para um job pausado."""
        action = normalize_action(raw_action)
        if action is None:
            raise ValueError(f"Ação inválida: '{raw_action}'. Use [c / m / r / p / s].")
        with self._lock:
            job = self._jobs.get(job_id)
            aq = self._action_queues.get(job_id)
            if not job or not aq:
                raise KeyError(f"Job não encontrado: {job_id}")
            if job.status != "paused":
                raise RuntimeError(f"Job {job_id} não está pausado (status={job.status}).")
        aq.put(action)
        return action

    def start_job(
        self,
        kind: str,
        command: str,
        worker: Callable[[JobRecord, Callable[[Any, str, str, str], str], Callable[[str, str, int | None], None]], None],
        capture_stdio: bool = True,
    ) -> JobRecord:
        """Inicia um job em thread daemon e retorna o registro inicial."""
        with self._lock:
            for existing in self._jobs.values():
                if existing.status in {"running", "paused"}:
                    raise JobConflictError(
                        f"Já existe um job ativo ({existing.kind} • {existing.id}, status={existing.status}). "
                        "Aguarde a conclusão ou encerre-o antes de iniciar outro."
                    )
            job_id = uuid.uuid4().hex[:10]
            job = JobRecord(id=job_id, kind=kind, command=command)
            self._jobs[job_id] = job
            self._action_queues[job_id] = queue.Queue()

        pause_handler = self.make_pause_handler(job_id)
        emit = lambda text, level="dim", progress=None: self.emit_log(job_id, text, level, progress)

        def _runner() -> None:
            emit(command, "info", 5)
            try:
                if capture_stdio:
                    out_stream = _LineStream(lambda t, l: emit(t, l, None), "dim")
                    err_stream = _LineStream(lambda t, l: emit(t, l, None), "warn")
                    with contextlib.redirect_stdout(out_stream), contextlib.redirect_stderr(err_stream):
                        worker(job, pause_handler, emit)
                    out_stream.flush()
                    err_stream.flush()
                else:
                    worker(job, pause_handler, emit)
                with self._lock:
                    job.status = "completed"
                    job.progress = 100
                    job.pause_context = None
                    job.finished_at = datetime.now().isoformat(timespec="seconds")
                emit(f"Job {kind} concluído com sucesso.", "ok", 100)
                self._publish(job_id, {"type": "done", "status": "completed", "progress": 100})
            except UserAbortException as exc:
                with self._lock:
                    job.status = "aborted"
                    job.pause_context = None
                    job.finished_at = datetime.now().isoformat(timespec="seconds")
                    job.error = str(exc)
                emit(f"Job interrompido pelo operador: {exc}", "warn", None)
                self._publish(job_id, {"type": "done", "status": "aborted", "error": str(exc)})
            except Exception as exc:
                with self._lock:
                    job.status = "failed"
                    job.pause_context = None
                    job.finished_at = datetime.now().isoformat(timespec="seconds")
                    job.error = str(exc)
                emit(f"Erro no job {kind}: {exc}", "err", None)
                self._publish(job_id, {"type": "done", "status": "failed", "error": str(exc)})

        thread = threading.Thread(target=_runner, name=f"ui-job-{kind}-{job_id}", daemon=True)
        with self._lock:
            self._threads[job_id] = thread
        thread.start()
        return job

    async def subscribe(self, job_id: str) -> asyncio.Queue[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        aq: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        with self._lock:
            self._subscribers.setdefault(job_id, []).append((loop, aq))
        return aq

    def unsubscribe(self, job_id: str, aq: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            subs = self._subscribers.get(job_id, [])
            self._subscribers[job_id] = [(lp, q) for lp, q in subs if q is not aq]


JOB_MANAGER = JobManager()
