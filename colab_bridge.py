"""Stdio MCP proxy bridge to the standalone Colab Monitor plugin.

Allows LLM Local Bridge (and Gemini Web) to invoke Colab Monitor's cloud runtime
and execution tools without duplicating code, OAuth tokens, or dependencies:
- Reuses Colab Monitor's own `.venv` Python and `server.py` over stdio MCP.
- Shares the exact same `settings.json`, multi-account OAuth tokens, `sessions.json`,
  and pricing cache with Antigravity's Colab Monitor dashboard.
- Jails all local file/directory path arguments strictly inside `WORKSPACE_DIR`
  (and defaults `colab_download_file`'s `local_path` to the active workspace project
  so web callers can immediately inspect outputs via `file_read` / `read_image`).
- Supports `colab_*` async background jobs integrated with `poll_job_status`,
  `kill_job`, and `list_jobs` to avoid Cloudflare Quick Tunnel 60-100s timeouts.
"""

from __future__ import annotations

import asyncio
import atexit
import os
import posixpath
import re
import threading
import time
import uuid
from concurrent.futures import Future, TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Any, Optional

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import config

DEFAULT_COLAB_TIMEOUT_SEC = 180.0
DEFAULT_ASYNC_COLAB_TIMEOUT_SEC = 900.0
MAX_COLAB_TIMEOUT_SEC = 3600.0

_LOG_DIR = Path(config.current_dir) / ".bridge_host_logs"

_STRIPPED_ENV_VARS = {
    "SESSION_TOKEN",
    "MCP_AUTH_TOKEN",
    "GITHUB_TOKEN",
    "MCP_OAUTH_CLIENT_SECRET",
}
_API_KEY_PATTERN = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")

# Model-facing tools exposed by colab-monitor (excludes UI-only app_* / open_colab_monitor)
ALLOWED_COLAB_TOOLS = {
    "get_colab_status",
    "create_colab_runtime",
    "inspect_colab_runtime",
    "stop_colab_runtime",
    "restart_colab_kernel",
    "interrupt_colab_kernel",
    "run_colab_code",
    "run_colab_shell",
    "run_colab_notebook",
    "install_colab_packages",
    "colab_list_files",
    "colab_upload_file",
    "colab_download_file",
    "colab_delete_file",
    "get_colab_web_url",
    "set_billing_day",
}

ASYNC_ALLOWED_COLAB_TOOLS = {
    "create_colab_runtime",
    "inspect_colab_runtime",
    "stop_colab_runtime",
    "restart_colab_kernel",
    "run_colab_code",
    "run_colab_shell",
    "run_colab_notebook",
    "install_colab_packages",
    "colab_upload_file",
    "colab_download_file",
}

_INTERRUPTIBLE_TOOLS = {"run_colab_code", "run_colab_shell", "run_colab_notebook"}

# Local path argument rules: tool -> {arg_name: (must_exist, default_from_remote)}
_LOCAL_PATH_ARGS: dict[str, dict[str, tuple[bool, bool]]] = {
    "run_colab_code": {
        "file_path": (True, False),
        "save_images_dir": (False, False),
    },
    "run_colab_notebook": {
        "notebook_path": (True, False),
        "output_path": (False, False),
        "save_images_dir": (False, False),
    },
    "install_colab_packages": {
        "requirements_file": (True, False),
    },
    "colab_upload_file": {
        "local_path": (True, False),
    },
    "colab_download_file": {
        "local_path": (False, True),
    },
}

_COLAB_JOBS: dict[str, dict[str, Any]] = {}
_COLAB_JOBS_LOCK = threading.Lock()


def _env_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _get_paths() -> tuple[bool, Path, Path, Path, Path]:
    enabled = _env_bool("COLAB_MONITOR_ENABLED", True)
    plugin_dir = Path(
        os.getenv("COLAB_MONITOR_DIR", "").strip()
        or (Path.home() / ".gemini" / "config" / "plugins" / "colab-monitor")
    )
    data_dir = Path(
        os.getenv("COLAB_MONITOR_DATA_DIR", "").strip()
        or (Path.home() / ".gemini" / "antigravity" / "plugin_data" / "colab-monitor")
    )
    server_script = plugin_dir / "server" / "server.py"
    py_override = os.getenv("COLAB_MONITOR_PYTHON", "").strip()
    if py_override:
        python_exe = Path(py_override)
    else:
        win_py = plugin_dir / "server" / ".venv" / "Scripts" / "python.exe"
        posix_py = plugin_dir / "server" / ".venv" / "bin" / "python"
        python_exe = win_py if win_py.is_file() else posix_py
    return enabled, plugin_dir, data_dir, server_script, python_exe


def get_colab_availability() -> dict[str, Any]:
    enabled, plugin_dir, data_dir, server_script, python_exe = _get_paths()
    if not enabled:
        return {
            "available": False,
            "enabled": False,
            "message": "Colab Monitor bridge disabled via COLAB_MONITOR_ENABLED=false",
        }
    missing: list[str] = []
    if not server_script.is_file():
        missing.append(f"server.py ({server_script})")
    if not python_exe.is_file():
        missing.append(f"venv python ({python_exe})")
    if missing:
        return {
            "available": False,
            "enabled": True,
            "plugin_dir": str(plugin_dir),
            "data_dir": str(data_dir),
            "message": f"找不到 Colab Monitor 檔案: {', '.join(missing)}",
        }
    return {
        "available": True,
        "enabled": True,
        "plugin_dir": str(plugin_dir),
        "data_dir": str(data_dir),
        "python": str(python_exe),
        "data_dir_exists": data_dir.exists(),
        "message": "Colab Monitor stdio proxy 就緒",
    }


def _redact_secrets(text: str) -> str:
    if not text:
        return text
    out = _API_KEY_PATTERN.sub("[REDACTED_API_KEY]", text)
    for var in _STRIPPED_ENV_VARS | {"GEMINI_API_KEY", "GOOGLE_API_KEY"}:
        val = os.getenv(var, "")
        if val and len(val) >= 8:
            out = out.replace(val, f"[REDACTED_{var}]")
    return out


def _resolve_workspace_path(raw_path: str, *, must_exist: bool = False) -> Path:
    workspace_root = Path(config.WORKSPACE_DIR).resolve()
    scoped_dir = Path(config.get_scoped_workspace_dir()).resolve()
    candidate = Path(raw_path.strip())
    resolved = candidate.resolve() if candidate.is_absolute() else (scoped_dir / candidate).resolve()
    try:
        resolved.relative_to(workspace_root)
    except ValueError as exc:
        raise ValueError(
            f"路徑越界：'{raw_path}' 不在工作區 ({workspace_root}) 內。"
            f"請使用相對於工作區的路徑（例如 'ai-slop/train.py'）。"
        ) from exc
    if must_exist and not resolved.exists():
        raise FileNotFoundError(f"找不到工作區路徑：'{raw_path}' ({resolved})")
    return resolved


def _sanitize_tool_args(tool_name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for k, v in (raw_args or {}).items():
        if v is None:
            continue
        cleaned[k] = v

    rules = _LOCAL_PATH_ARGS.get(tool_name, {})
    for arg_name, (must_exist, default_from_remote) in rules.items():
        val = cleaned.get(arg_name)
        if isinstance(val, str) and val.strip():
            resolved = _resolve_workspace_path(val, must_exist=must_exist)
            cleaned[arg_name] = str(resolved)
        elif default_from_remote and tool_name == "colab_download_file":
            remote_path = str(cleaned.get("remote_path") or "").strip()
            if remote_path:
                base_name = posixpath.basename(remote_path.rstrip("/")) or "colab_download"
                target = _resolve_workspace_path(base_name, must_exist=False)
                cleaned[arg_name] = str(target)

    # Cap timeout defensively
    if "timeout" in cleaned:
        try:
            t = float(cleaned["timeout"])
            cleaned["timeout"] = max(5.0, min(t, MAX_COLAB_TIMEOUT_SEC))
        except (TypeError, ValueError):
            cleaned.pop("timeout", None)

    return cleaned


class _ColabStdioProxy:
    """Persistent stdio MCP client running on a dedicated asyncio event-loop thread.

    Keeping `stdio_client` + `ClientSession` inside one single asyncio task avoids
    anyio cancel-scope cross-task errors under Starlette/uvicorn/pytest while still
    allowing concurrent multiplexed requests (e.g. `get_colab_status` or
    `interrupt_colab_kernel` while `run_colab_code` is running).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ready = threading.Event()
        self._stop_event: Optional[asyncio.Event] = None
        self._session: Optional[ClientSession] = None
        self._startup_error: Optional[str] = None
        self._errlog_fh: Any = None

    def _build_env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV_VARS}
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def _ensure_started(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and self._session is not None:
                return
            self._shutdown_locked()

            info = get_colab_availability()
            if not info.get("available"):
                raise RuntimeError(str(info.get("message") or "Colab Monitor 無法使用"))

            self._ready.clear()
            self._startup_error = None
            self._thread = threading.Thread(
                target=self._run_loop,
                args=(info,),
                name="colab-monitor-stdio-proxy",
                daemon=True,
            )
            self._thread.start()

        if not self._ready.wait(timeout=30.0):
            self.shutdown()
            raise RuntimeError("啟動 Colab Monitor stdio MCP server 逾時 (30s)")
        if self._startup_error:
            err = self._startup_error
            self.shutdown()
            raise RuntimeError(f"啟動 Colab Monitor stdio MCP server 失敗: {err}")

    def _run_loop(self, info: dict[str, Any]) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._session_main(info))
        except Exception as exc:
            self._startup_error = str(exc)
            self._ready.set()
        finally:
            self._session = None
            self._stop_event = None
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()
            self._loop = None
            if self._errlog_fh is not None:
                try:
                    self._errlog_fh.close()
                except Exception:
                    pass
                self._errlog_fh = None

    async def _session_main(self, info: dict[str, Any]) -> None:
        plugin_dir = Path(info["plugin_dir"])
        data_dir = Path(info["data_dir"])
        python_exe = str(info["python"])
        server_dir = plugin_dir / "server"

        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        errlog_path = _LOG_DIR / "colab_monitor_mcp.log"
        errlog_fh = open(errlog_path, "a", encoding="utf-8", errors="replace")
        self._errlog_fh = errlog_fh

        params = StdioServerParameters(
            command=python_exe,
            args=["-u", "server.py", "--data-dir", str(data_dir)],
            cwd=str(server_dir),
            env=self._build_env(),
        )
        self._stop_event = asyncio.Event()
        try:
            async with stdio_client(params, errlog=errlog_fh) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    self._session = session
                    self._ready.set()
                    await self._stop_event.wait()
        finally:
            self._session = None
            if not self._ready.is_set():
                self._ready.set()

    def call_tool_sync(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        timeout: float = DEFAULT_COLAB_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        if tool_name not in ALLOWED_COLAB_TOOLS:
            return {
                "status": "error",
                "output": f"[Colab Bridge] 不支援的工具: '{tool_name}'",
                "exit_code": -1,
            }

        try:
            safe_args = _sanitize_tool_args(tool_name, arguments)
        except Exception as exc:
            return {
                "status": "error",
                "output": f"[Colab Bridge 參數/路徑錯誤] {exc}",
                "exit_code": -1,
            }

        t0 = time.monotonic()
        try:
            self._ensure_started()
            loop = self._loop
            session = self._session
            if loop is None or session is None:
                raise RuntimeError("Colab Monitor stdio session 未就緒")

            fut: Future[Any] = asyncio.run_coroutine_threadsafe(
                session.call_tool(tool_name, safe_args),
                loop,
            )
            call_timeout = max(15.0, float(timeout) + 30.0)
            result = fut.result(timeout=call_timeout)
        except FuturesTimeoutError:
            return {
                "status": "timeout",
                "output": (
                    f"[Colab Bridge 逾時] {tool_name} 超過 {timeout:.0f}s 未回應。"
                    f"若為長任務請改用 colab_run_async(tool='{tool_name}', args={{...}})，"
                    f"並可呼叫 interrupt_colab_kernel / get_colab_status / stop_colab_runtime 確認狀態。"
                ),
                "colab_tool": tool_name,
                "exit_code": -1,
            }
        except Exception as exc:
            # Reset session once on transport errors so next call reconnects cleanly
            msg = _redact_secrets(str(exc))
            if any(k in msg.lower() for k in ("closed", "broken pipe", "eof", "connection", "session")):
                self.shutdown()
            return {
                "status": "error",
                "output": f"[Colab Bridge 錯誤] {tool_name} 失敗: {msg}",
                "colab_tool": tool_name,
                "exit_code": -1,
            }

        elapsed = round(time.monotonic() - t0, 2)
        text_parts: list[str] = []
        for item in getattr(result, "content", None) or []:
            txt = getattr(item, "text", None)
            if txt is not None:
                text_parts.append(str(txt))
        output = _redact_secrets("\n".join(text_parts).strip())
        is_error = bool(getattr(result, "isError", False) or getattr(result, "is_error", False))

        if not output:
            structured = getattr(result, "structuredContent", None)
            if structured is not None:
                import json

                output = _redact_secrets(json.dumps(structured, ensure_ascii=False, indent=2))
            else:
                output = "(Colab tool returned empty output)"

        return {
            "status": "error" if is_error else "success",
            "output": output,
            "colab_tool": tool_name,
            "elapsed_time": f"{elapsed}s",
            "exit_code": 1 if is_error else 0,
        }

    def _shutdown_locked(self) -> None:
        loop = self._loop
        stop_ev = self._stop_event
        thread = self._thread
        self._session = None
        if loop is not None and stop_ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop_ev.set)
            except Exception:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._thread = None

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown_locked()


_PROXY = _ColabStdioProxy()
atexit.register(_PROXY.shutdown)


async def call_colab_tool(
    tool_name: str,
    arguments: Optional[dict[str, Any]] = None,
    timeout: Optional[float] = None,
) -> dict[str, Any]:
    args = dict(arguments or {})
    eff_timeout = float(timeout or args.get("timeout") or DEFAULT_COLAB_TIMEOUT_SEC)
    return await asyncio.to_thread(_PROXY.call_tool_sync, tool_name, args, eff_timeout)


def _format_elapsed(start_ts: float, end_ts: Optional[float] = None) -> str:
    dur = max(0.0, (end_ts or time.time()) - start_ts)
    if dur < 60:
        return f"{dur:.1f}s"
    mins, secs = divmod(int(dur), 60)
    return f"{mins}m {secs}s"


def _write_job_log(log_path: Path, text: str) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(text)
    except Exception:
        pass


def start_async_colab_tool(
    *,
    tool: str,
    args: Optional[dict[str, Any]] = None,
    timeout: Optional[float] = None,
    job_name: Optional[str] = None,
) -> dict[str, Any]:
    clean_tool = (tool or "").strip()
    if clean_tool not in ASYNC_ALLOWED_COLAB_TOOLS:
        return {
            "status": "error",
            "output": (
                f"[Colab Bridge] '{clean_tool}' 不支援或不需要背景執行。"
                f"支援 async 的工具: {sorted(ASYNC_ALLOWED_COLAB_TOOLS)}"
            ),
            "exit_code": -1,
        }

    raw_args = dict(args or {})
    try:
        safe_args = _sanitize_tool_args(clean_tool, raw_args)
    except Exception as exc:
        return {
            "status": "error",
            "output": f"[Colab Bridge 參數/路徑錯誤] {exc}",
            "exit_code": -1,
        }

    eff_timeout = float(timeout or safe_args.get("timeout") or DEFAULT_ASYNC_COLAB_TIMEOUT_SEC)
    eff_timeout = max(10.0, min(eff_timeout, MAX_COLAB_TIMEOUT_SEC))
    if clean_tool in {"run_colab_code", "run_colab_shell", "run_colab_notebook", "install_colab_packages"}:
        safe_args.setdefault("timeout", eff_timeout)

    job_id = f"colab_{uuid.uuid4().hex[:10]}"
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = _LOG_DIR / f"{job_id}.log"
    now = time.time()
    display_name = (job_name or f"colab:{clean_tool}").strip()
    started_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))

    job_record: dict[str, Any] = {
        "job_id": job_id,
        "colab_tool": clean_tool,
        "job_name": display_name,
        "status": "running",
        "exit_code": None,
        "started_at": started_str,
        "start_ts": now,
        "end_ts": None,
        "log_path": str(log_path),
        "session": str(safe_args.get("session") or ""),
        "account": str(safe_args.get("account") or ""),
        "cancelled": False,
        "result_output": "",
    }
    with _COLAB_JOBS_LOCK:
        _COLAB_JOBS[job_id] = job_record

    _write_job_log(
        log_path,
        f"[{started_str}] Starting {clean_tool} (timeout={eff_timeout:.0f}s)\n",
    )

    def _worker() -> None:
        res = _PROXY.call_tool_sync(clean_tool, safe_args, timeout=eff_timeout)
        end_ts = time.time()
        out_text = str(res.get("output") or "")
        exit_code = res.get("exit_code")
        raw_status = str(res.get("status") or "error").lower()
        with _COLAB_JOBS_LOCK:
            rec = _COLAB_JOBS.get(job_id)
            if rec is None:
                return
            if rec.get("cancelled"):
                rec["status"] = "cancelled"
            elif raw_status == "success":
                rec["status"] = "completed"
            elif raw_status == "timeout":
                rec["status"] = "timeout"
            else:
                rec["status"] = "failed"
            rec["exit_code"] = exit_code
            rec["end_ts"] = end_ts
            rec["result_output"] = out_text
            final_status = rec["status"]
            elapsed_sec = round(max(0.0, end_ts - rec["start_ts"]), 2)
        _write_job_log(
            log_path,
            f"\n[{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(end_ts))}] "
            f"Finished status={final_status} exit_code={exit_code}\n{out_text}\n",
        )
        try:
            import notifier
            notifier.emit_job_event(
                source="colab",
                job_id=job_id,
                job_name=display_name,
                tool=clean_tool,
                status=final_status,
                exit_code=exit_code,
                elapsed_seconds=elapsed_sec,
                summary_log=out_text,
            )
        except Exception:
            pass

    thread = threading.Thread(target=_worker, name=f"colab-job-{job_id}", daemon=True)
    thread.start()

    return {
        "status": "success",
        "job_id": job_id,
        "job_status": "running",
        "colab_tool": clean_tool,
        "output": (
            f"已在背景啟動 Colab 任務: {job_id} ({clean_tool}, timeout={eff_timeout:.0f}s)。\n"
            f"請使用 poll_job_status(job_id='{job_id}') 查詢進度與結果；"
            f"如需中斷執行可呼叫 kill_job(job_id='{job_id}')（注意：kill_job 只會中斷 kernel，若要釋放雲端 VM 停止計費請呼叫 stop_colab_runtime）。"
        ),
        "exit_code": 0,
    }


def poll_colab_job(job_id: str) -> dict[str, Any]:
    with _COLAB_JOBS_LOCK:
        rec = _COLAB_JOBS.get(job_id)
        if rec is None:
            return {
                "status": "not_found",
                "job_id": job_id,
                "output": f"[Colab Bridge] 找不到背景任務 ID: '{job_id}'（可能伺服器已重啟）。可呼叫 get_colab_status 確認雲端實況。",
                "exit_code": -1,
            }
        snap = dict(rec)

    elapsed = _format_elapsed(snap["start_ts"], snap["end_ts"])
    log_text = ""
    log_path = Path(snap["log_path"])
    if log_path.is_file():
        try:
            raw = log_path.read_text(encoding="utf-8", errors="replace")
            max_chars = int(getattr(config, "MAX_OUTPUT_CHARS", 8000))
            log_text = raw[-max_chars:] if len(raw) > max_chars else raw
        except Exception:
            pass
    if not log_text:
        log_text = snap.get("result_output") or f"任務 {job_id} 正在執行中 ({snap['colab_tool']})..."

    job_status = snap["status"]
    return {
        "status": "success" if job_status in {"running", "completed"} else job_status,
        "job_id": job_id,
        "job_status": job_status,
        "job_exit_code": snap.get("exit_code"),
        "colab_tool": snap["colab_tool"],
        "elapsed_time": elapsed,
        "output": log_text,
        "exit_code": 0 if job_status in {"running", "completed"} else (snap.get("exit_code") or 1),
    }


def stop_colab_job(job_id: str) -> dict[str, Any]:
    with _COLAB_JOBS_LOCK:
        rec = _COLAB_JOBS.get(job_id)
        if rec is None:
            return {
                "status": "not_found",
                "job_id": job_id,
                "output": f"[Colab Bridge] 找不到背景任務 ID: '{job_id}'。",
                "exit_code": -1,
            }
        rec["cancelled"] = True
        was_running = rec["status"] == "running"
        tool_name = rec["colab_tool"]
        session = rec.get("session", "")
        account = rec.get("account", "")
        if was_running:
            rec["status"] = "cancelled"
            rec["end_ts"] = time.time()

    interrupt_note = ""
    if was_running and tool_name in _INTERRUPTIBLE_TOOLS:
        intr_args: dict[str, Any] = {}
        if session:
            intr_args["session"] = session
        if account:
            intr_args["account"] = account
        res = _PROXY.call_tool_sync("interrupt_colab_kernel", intr_args, timeout=20.0)
        interrupt_note = f"\n已嘗試發送 kernel 中斷訊號：{res.get('output', '')}"

    return {
        "status": "success",
        "job_id": job_id,
        "job_status": "cancelled",
        "output": (
            f"已標記取消 Colab 背景任務 {job_id} ({tool_name})。{interrupt_note}\n"
            f"提醒：這不會自動銷毀雲端 VM。如不再需要伺服器，請務必呼叫 stop_colab_runtime 停止計費。"
        ),
        "exit_code": 0,
    }


def list_colab_jobs(limit: int = 10) -> list[dict[str, Any]]:
    with _COLAB_JOBS_LOCK:
        items = sorted(_COLAB_JOBS.values(), key=lambda r: r["start_ts"], reverse=True)[: max(1, limit)]
        return [
            {
                "job_id": r["job_id"],
                "colab_tool": r["colab_tool"],
                "job_name": r["job_name"],
                "status": r["status"],
                "elapsed_time": _format_elapsed(r["start_ts"], r["end_ts"]),
                "started_at": r["started_at"],
            }
            for r in items
        ]
