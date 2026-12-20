"""Allowlisted Windows host CLI tool runner.

Allows LLM Local Bridge (and its MCP server) to invoke specific host-side
executables that cannot run inside the offline Linux Docker sandbox — such as
`gflow.exe`, `youtube-uploader.exe`, `ffmpeg.exe`, `ffprobe.exe`, and
`qa-vision` (`workspace/ai-slop/qa_vision.py`) — without disabling
`--network none` on `execute_command`.

Security properties:
- Strict executable/script allowlist (no arbitrary commands).
- Direct subprocess execution (`shell=False`, no `cmd.exe` / `powershell.exe`).
- `cwd` is locked to the active scoped workspace directory.
- For `qa-vision`, positional image paths and `--out` are restricted strictly
  to `WORKSPACE_DIR`.
- Bridge secrets (`SESSION_TOKEN`, `MCP_AUTH_TOKEN`, `GITHUB_TOKEN`,
  `MCP_OAUTH_CLIENT_SECRET`) are stripped from the child process environment.
- Output redacts `GEMINI_API_KEY` / `GOOGLE_API_KEY` values and `AIza...` keys.
- Tree-kill on timeout so orphaned child processes do not linger on Windows.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import config

DEFAULT_HOST_TIMEOUT_SEC = 120
DEFAULT_ASYNC_HOST_TIMEOUT_SEC = 600
MAX_HOST_TIMEOUT_SEC = 3600

_HOST_JOBS: dict[str, dict[str, Any]] = {}
_HOST_JOBS_LOCK = threading.Lock()
_HOST_LOG_DIR = Path(config.current_dir) / ".bridge_host_logs"

# Env vars stripped before spawning host CLI tools (least privilege)
_REDACTED_ENV_VARS = {
    "SESSION_TOKEN",
    "MCP_AUTH_TOKEN",
    "GITHUB_TOKEN",
    "MCP_OAUTH_CLIENT_SECRET",
}

_API_KEY_PATTERN = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")

_QA_VISION_FLAGS_WITH_VALUE = {"--mode", "--action", "--model", "--sleep", "--out"}
_QA_VISION_PATH_FLAGS = {"--out"}


def _get_bridge_python() -> str:
    venv_py = Path(config.current_dir) / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        return str(venv_py.resolve())
    return sys.executable


# Built-in allowlist: canonical name -> metadata
_BUILTIN_TOOLS: dict[str, dict[str, Any]] = {
    "gflow": {
        "aliases": ["gflow", "gflow.exe", "flow", "flow.exe", "gflow-cli", "gflow-cli.exe"],
        "env_var": "HOST_TOOL_GFLOW",
        "candidates": [
            "gflow",
            "gflow.exe",
            str(Path.home() / ".local" / "bin" / "gflow.exe"),
        ],
        "description": "Google Flow Veo I2V CLI on Windows host",
    },
    "youtube-uploader": {
        "aliases": [
            "youtube-uploader",
            "youtube-uploader.exe",
            "youtube-upload",
            "youtube-upload.exe",
            "ytu",
            "ytu.exe",
        ],
        "env_var": "HOST_TOOL_YOUTUBE_UPLOADER",
        "candidates": [
            "youtube-uploader",
            "youtube-uploader.exe",
            "youtube-upload",
            "ytu",
            str(
                Path(config.WORKSPACE_DIR)
                / "youtube-uploader"
                / ".venv"
                / "Scripts"
                / "youtube-uploader.exe"
            ),
            str(
                Path(config.current_dir)
                / "workspace"
                / "youtube-uploader"
                / ".venv"
                / "Scripts"
                / "youtube-uploader.exe"
            ),
            str(
                Path(r"C:\Codes\Python\youtube-uploader\.venv\Scripts\youtube-uploader.exe")
            ),
            str(
                Path(config.current_dir).parent
                / "youtube-uploader"
                / ".venv"
                / "Scripts"
                / "youtube-uploader.exe"
            ),
        ],
        "description": "YouTube uploader CLI on Windows host (uploads, listing, thumbnails, metadata)",
    },
    "ffmpeg": {
        "aliases": ["ffmpeg", "ffmpeg.exe"],
        "env_var": "HOST_TOOL_FFMPEG",
        "candidates": ["ffmpeg", "ffmpeg.exe"],
        "description": "FFmpeg media processor on Windows host",
    },
    "ffprobe": {
        "aliases": ["ffprobe", "ffprobe.exe"],
        "env_var": "HOST_TOOL_FFPROBE",
        "candidates": ["ffprobe", "ffprobe.exe"],
        "description": "FFprobe media inspector on Windows host",
    },
    "qa-vision": {
        "aliases": ["qa-vision", "qa_vision", "qa-vision.py", "qa_vision.py"],
        "env_var": "HOST_TOOL_QA_VISION",
        "script": True,
        "default_timeout": 180,
        "candidates": [
            str(Path(config.WORKSPACE_DIR) / "ai-slop" / "qa_vision.py"),
            str(Path(config.current_dir) / "workspace" / "ai-slop" / "qa_vision.py"),
        ],
        "description": "Gemini Flash visual QA script (workspace/ai-slop/qa_vision.py; reads ai-slop/.env, default timeout 180s)",
    },
    "yt-dlp": {
        "aliases": ["yt-dlp", "yt-dlp.exe", "yt_dlp"],
        "env_var": "HOST_TOOL_YT_DLP",
        "default_timeout": 180,
        "candidates": [
            "yt-dlp",
            "yt-dlp.exe",
            str(Path.home() / ".local" / "bin" / "yt-dlp.exe"),
        ],
        "description": "yt-dlp media downloader CLI on Windows host",
    },
    "ingest-sources": {
        "aliases": ["ingest-sources", "ingest_sources", "ingest_sources.py"],
        "env_var": "HOST_TOOL_INGEST_SOURCES",
        "script": True,
        "default_timeout": 300,
        "candidates": [
            str(Path(config.WORKSPACE_DIR) / "ai-slop" / "ingest_sources.py"),
            str(Path(config.current_dir) / "workspace" / "ai-slop" / "ingest_sources.py"),
        ],
        "description": "ai-slop Shorts/TikTok asset ingest script (workspace/ai-slop/ingest_sources.py, default timeout 300s)",
    },
    "split-and-score": {
        "aliases": ["split-and-score", "split_and_score", "split_and_score.py"],
        "env_var": "HOST_TOOL_SPLIT_AND_SCORE",
        "script": True,
        "default_timeout": 300,
        "candidates": [
            str(Path(config.WORKSPACE_DIR) / "ai-slop" / "split_and_score.py"),
            str(Path(config.current_dir) / "workspace" / "ai-slop" / "split_and_score.py"),
        ],
        "description": "ai-slop FFmpeg scene splitter & Gemini Flash scorer (workspace/ai-slop/split_and_score.py, default timeout 300s)",
    },
    "bench-proxy-res": {
        "aliases": ["bench-proxy-res", "bench_proxy_res", "bench_proxy_res.py"],
        "env_var": "HOST_TOOL_BENCH_PROXY_RES",
        "script": True,
        "default_timeout": 300,
        "candidates": [
            str(Path(config.WORKSPACE_DIR) / "ai-slop" / "bench_proxy_res.py"),
            str(Path(config.current_dir) / "workspace" / "ai-slop" / "bench_proxy_res.py"),
        ],
        "description": "ai-slop proxy resolution benchmark script (workspace/ai-slop/bench_proxy_res.py, default timeout 300s)",
    },
    "stitch-ranking": {
        "aliases": ["stitch-ranking", "stitch_ranking", "stitch_ranking.py"],
        "env_var": "HOST_TOOL_STITCH_RANKING",
        "script": True,
        "default_timeout": 300,
        "candidates": [
            str(Path(config.WORKSPACE_DIR) / "ai-slop" / "stitch_ranking.py"),
            str(Path(config.current_dir) / "workspace" / "ai-slop" / "stitch_ranking.py"),
        ],
        "description": "ai-slop 1080x1920 Ranking Short stitcher (workspace/ai-slop/stitch_ranking.py, default timeout 300s)",
    },
}


def _normalize_name(name: str) -> str:
    clean = (name or "").strip().lower()
    for suffix in (".exe", ".py"):
        if clean.endswith(suffix):
            clean = clean[: -len(suffix)]
    return clean


def _load_extra_tools() -> dict[str, dict[str, Any]]:
    """Load optional user-configured tools from HOST_EXTRA_TOOLS JSON env var."""
    raw = os.getenv("HOST_EXTRA_TOOLS", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(parsed, dict):
        return {}
    extras: dict[str, dict[str, Any]] = {}
    for k, v in parsed.items():
        if not isinstance(k, str) or not isinstance(v, str) or not v.strip():
            continue
        canon = _normalize_name(k)
        extras[canon] = {
            "aliases": [canon, f"{canon}.exe"],
            "env_var": "",
            "candidates": [v.strip()],
            "description": f"Custom host tool ({canon})",
        }
    return extras


def _get_registry() -> dict[str, dict[str, Any]]:
    registry = dict(_BUILTIN_TOOLS)
    registry.update(_load_extra_tools())
    return registry


def _resolve_canonical_name(raw_name: str, registry: dict[str, dict[str, Any]]) -> Optional[str]:
    norm = _normalize_name(raw_name)
    raw_low = (raw_name or "").strip().lower()
    for canon, meta in registry.items():
        aliases = {_normalize_name(a) for a in meta.get("aliases", [])} | {canon}
        if norm in aliases or raw_low in {a.lower() for a in meta.get("aliases", [])}:
            return canon
    return None


def _find_executable(meta: dict[str, Any]) -> Optional[str]:
    env_var = meta.get("env_var", "")
    if env_var:
        override = os.getenv(env_var, "").strip()
        if override:
            p = Path(override)
            if p.is_file():
                return str(p.resolve())
            found = shutil.which(override)
            if found:
                return found

    for cand in meta.get("candidates", []):
        p = Path(cand)
        if p.is_absolute():
            if p.is_file():
                return str(p.resolve())
        else:
            found = shutil.which(cand)
            if found:
                return found
    return None


def list_host_tools() -> dict[str, Any]:
    """List allowlisted Windows host tools and whether each executable is available."""
    registry = _get_registry()
    tools_info = []
    lines = ["Windows 主機可用白名單工具 (透過 run_host_tool 呼叫，不經過 Docker Linux 沙盒):"]
    for canon, meta in registry.items():
        exe_path = _find_executable(meta)
        available = exe_path is not None
        tools_info.append(
            {
                "name": canon,
                "available": available,
                "path": exe_path,
                "description": meta.get("description", ""),
            }
        )
        status_mark = "OK" if available else "NOT FOUND"
        path_display = exe_path or "(未找到執行檔)"
        lines.append(f"- {canon} [{status_mark}]: {path_display} — {meta.get('description', '')}")

    return {
        "status": "success",
        "tools": tools_info,
        "output": "\n".join(lines),
        "exit_code": 0,
    }


def _resolve_safe_cwd(cwd: str = "") -> tuple[Path, Optional[str]]:
    target, base_scope = config.resolve_scoped_path(cwd)
    try:
        target.relative_to(base_scope)
    except ValueError:
        return target, f"[Host Security] 工作目錄超出當前專案邊界 ({base_scope}): {cwd}"
    if not target.exists() or not target.is_dir():
        return target, f"[Host] 工作目錄不存在: {cwd or str(base_scope)}"
    return target, None


def _is_within_dir(raw_path: str, base_dir: Path, root_dir: Path) -> bool:
    # For glob patterns, inspect the non-wildcard prefix directory
    cleaned = raw_path.strip()
    if any(ch in cleaned for ch in ("*", "?", "[")):
        prefix = re.split(r"[*?\[]", cleaned, maxsplit=1)[0]
        check_target = prefix or "."
    else:
        check_target = cleaned
    p = Path(check_target)
    resolved = p.resolve() if p.is_absolute() else (base_dir / p).resolve()
    try:
        resolved.relative_to(root_dir.resolve())
        return True
    except ValueError:
        return False


def _validate_qa_vision_args(args: list[str], cwd_path: Path) -> Optional[str]:
    root = Path(config.WORKSPACE_DIR).resolve()
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            i += 1
            continue
        if tok.startswith("--"):
            if "=" in tok:
                flag, val = tok.split("=", 1)
                if flag not in _QA_VISION_FLAGS_WITH_VALUE:
                    return f"[Host Security] qa-vision 不支援的參數: {flag}"
                if flag in _QA_VISION_PATH_FLAGS and not _is_within_dir(val, cwd_path, root):
                    return f"[Host Security] qa-vision {flag} 路徑超出 workspace 邊界: {val}"
                i += 1
                continue
            if tok in _QA_VISION_FLAGS_WITH_VALUE:
                if i + 1 >= len(args):
                    return f"[Host Parameter Error] qa-vision 參數 {tok} 缺少數值。"
                val = args[i + 1]
                if tok in _QA_VISION_PATH_FLAGS and not _is_within_dir(val, cwd_path, root):
                    return f"[Host Security] qa-vision {tok} 路徑超出 workspace 邊界: {val}"
                i += 2
                continue
            if tok in ("-h", "--help"):
                i += 1
                continue
            return f"[Host Security] qa-vision 不支援的參數: {tok}"
        elif tok.startswith("-") and tok not in ("-h",):
            return f"[Host Security] qa-vision 不支援的參數: {tok}"
        else:
            if tok == "-h":
                i += 1
                continue
            if not _is_within_dir(tok, cwd_path, root):
                return f"[Host Security] qa-vision 圖片路徑超出 workspace 邊界: {tok}"
            i += 1
    return None


def _collect_secret_values(extra_env_file: Optional[Path] = None) -> list[str]:
    secrets_found: set[str] = set()
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "SESSION_TOKEN", "MCP_AUTH_TOKEN", "GITHUB_TOKEN"):
        val = os.environ.get(var, "").strip()
        if len(val) >= 8:
            secrets_found.add(val)
    if extra_env_file and extra_env_file.is_file():
        try:
            for line in extra_env_file.read_text(encoding="utf-8-sig").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                if k.strip() in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                    val = v.strip().strip('"').strip("'")
                    if len(val) >= 8:
                        secrets_found.add(val)
        except Exception:
            pass
    return sorted(secrets_found, key=len, reverse=True)


def _redact_secrets(text: str, extra_env_file: Optional[Path] = None) -> str:
    if not text:
        return text
    redacted = _API_KEY_PATTERN.sub("[REDACTED_API_KEY]", text)
    for secret in _collect_secret_values(extra_env_file):
        redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _truncate_output(text: str, limit: int = config.MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head_len = limit // 4
    tail_len = limit - head_len - 80
    omitted = len(text) - head_len - tail_len
    return (
        f"{text[:head_len]}\n\n"
        f"... [Output truncated: {omitted} chars omitted] ...\n\n"
        f"{text[-tail_len:]}"
    )


def _kill_process_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _build_child_env() -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items() if k not in _REDACTED_ENV_VARS
    }
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


async def run_host_tool(
    tool: str,
    args: Optional[list[str]] = None,
    cwd: str = "",
    timeout: Optional[int] = None,
) -> dict[str, Any]:
    """Execute an allowlisted Windows host CLI tool directly (shell=False)."""
    registry = _get_registry()
    canon = _resolve_canonical_name(tool, registry)
    if not canon:
        allowed = ", ".join(sorted(registry.keys()))
        return {
            "status": "error",
            "output": (
                f"[Host Security] 工具 '{tool}' 不在主機白名單內。\n"
                f"允許的主機工具: [{allowed}]\n"
                f"（如需新增其他主機工具，請在 .env 設定 HOST_EXTRA_TOOLS。）"
            ),
            "exit_code": -1,
        }

    meta = registry[canon]
    exe_path = _find_executable(meta)
    if not exe_path:
        env_var = meta.get("env_var", "")
        hint = f" 或在 .env 設定 {env_var}=<執行檔完整路徑>" if env_var else ""
        return {
            "status": "error",
            "output": f"[Host] 在 Windows 主機上找不到 '{canon}' 執行檔。請確認已安裝{hint}。",
            "exit_code": -1,
        }

    cwd_path, cwd_err = _resolve_safe_cwd(cwd)
    if cwd_err:
        return {"status": "error", "output": cwd_err, "exit_code": -1}

    safe_args: list[str] = []
    if args is not None:
        if not isinstance(args, list):
            return {
                "status": "error",
                "output": "[Host Parameter Error] args 必須是字串陣列 (list[str])。",
                "exit_code": -1,
            }
        safe_args = [str(a) for a in args]

    if canon == "qa-vision":
        arg_err = _validate_qa_vision_args(safe_args, cwd_path)
        if arg_err:
            return {"status": "error", "output": arg_err, "exit_code": -1}

    is_script = bool(meta.get("script"))
    extra_env_file = Path(exe_path).resolve().parent / ".env" if is_script else None
    cmd_argv = [_get_bridge_python(), exe_path, *safe_args] if is_script else [exe_path, *safe_args]

    default_to = int(meta.get("default_timeout", DEFAULT_HOST_TIMEOUT_SEC))
    try:
        effective_timeout = max(1, min(int(timeout if timeout is not None else default_to), MAX_HOST_TIMEOUT_SEC))
    except Exception:
        effective_timeout = default_to

    child_env = _build_child_env()

    try:
        process = await asyncio.create_subprocess_exec(
            *cmd_argv,
            cwd=str(cwd_path),
            env=child_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=effective_timeout,
            )
        except asyncio.TimeoutError:
            _kill_process_tree(process.pid)
            try:
                process.kill()
            except Exception:
                pass
            await process.wait()
            return {
                "status": "timeout",
                "output": f"[Host] {canon} 執行逾時 ({effective_timeout}s)，已終止行程。",
                "exit_code": -1,
            }

        out_decoded = stdout.decode("utf-8", errors="replace")
        err_decoded = stderr.decode("utf-8", errors="replace")
        combined = out_decoded
        if err_decoded:
            combined += (f"\n[STDERR]\n{err_decoded}" if combined else f"[STDERR]\n{err_decoded}")
        combined = _redact_secrets(combined.strip(), extra_env_file=extra_env_file)
        combined = _truncate_output(combined) or "[Empty Output]"

        header = f"[Host] {canon} ({exe_path}) | cwd={cwd_path}"
        return {
            "status": "success" if process.returncode == 0 else "failed",
            "host_tool": canon,
            "executable": exe_path,
            "cwd": str(cwd_path),
            "output": f"{header}\n{combined}",
            "exit_code": process.returncode,
        }
    except Exception as e:
        return {
            "status": "error",
            "output": f"[Host] 執行 {canon} 異常: {_redact_secrets(str(e), extra_env_file=extra_env_file)}",
            "exit_code": -1,
        }


def _tail_redacted_log(log_path: Path, n_lines: int = 30, extra_env_file: Optional[Path] = None) -> str:
    if not log_path.exists():
        return ""
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        raw = "".join(lines[-n_lines:]).strip()
        return _truncate_output(_redact_secrets(raw, extra_env_file=extra_env_file))
    except Exception as e:
        return f"[讀取記錄失敗: {e}]"


def _host_job_supervisor(
    job_id: str,
    proc: subprocess.Popen,
    log_path: Path,
    timeout: int,
    extra_env_file: Optional[Path],
) -> None:
    start_ts = time.time()
    timed_out = False
    killed = False
    returncode = -1
    try:
        while proc.poll() is None:
            elapsed = time.time() - start_ts
            with _HOST_JOBS_LOCK:
                job = _HOST_JOBS.get(job_id)
                if job and job.get("status") == "KILLED":
                    killed = True
                    break
                if job:
                    job["elapsed_seconds"] = round(elapsed, 1)
            if elapsed > timeout:
                timed_out = True
                _kill_process_tree(proc.pid)
                try:
                    proc.kill()
                except Exception:
                    pass
                break
            time.sleep(0.5)

        if not killed and not timed_out:
            returncode = proc.returncode if proc.returncode is not None else 0
        else:
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            returncode = 137 if killed else 124
    except Exception as e:
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"\n[Host Async Error] 監控程序異常: {e}\n")
        except Exception:
            pass
    finally:
        elapsed = round(time.time() - start_ts, 2)
        if timed_out or killed:
            try:
                with open(log_path, "a", encoding="utf-8") as f:
                    if timed_out:
                        f.write(f"\n[Host Async] 任務執行逾時 ({timeout}s)，已終止行程樹。\n")
                    elif killed:
                        f.write(f"\n[Host Async] 任務已依指令終止 (Killed)。耗時: {elapsed}s\n")
            except Exception:
                pass
        # Redact secret values persisted in log file on completion
        if log_path.exists():
            try:
                raw = log_path.read_text(encoding="utf-8", errors="replace")
                clean = _redact_secrets(raw, extra_env_file=extra_env_file)
                if clean != raw:
                    log_path.write_text(clean, encoding="utf-8")
            except Exception:
                pass

        summary = _tail_redacted_log(log_path, n_lines=25, extra_env_file=extra_env_file)
        with _HOST_JOBS_LOCK:
            job = _HOST_JOBS.get(job_id)
            if job:
                if killed:
                    job["status"] = "KILLED"
                elif timed_out:
                    job["status"] = "TIMEOUT"
                else:
                    job["status"] = "COMPLETED" if returncode == 0 else "FAILED"
                job["exit_code"] = returncode
                job["elapsed_seconds"] = elapsed
                job["summary_log"] = summary
                job["completed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")


def start_async_host_tool(
    tool: str,
    args: Optional[list[str]] = None,
    cwd: str = "",
    timeout: Optional[int] = None,
    job_name: Optional[str] = None,
) -> dict[str, Any]:
    """Start an allowlisted Windows host tool in the background and return immediately."""
    registry = _get_registry()
    canon = _resolve_canonical_name(tool, registry)
    if not canon:
        allowed = ", ".join(sorted(registry.keys()))
        return {
            "status": "error",
            "output": (
                f"[Host Security] 工具 '{tool}' 不在主機白名單內。\n"
                f"允許的主機工具: [{allowed}]"
            ),
            "exit_code": -1,
        }

    meta = registry[canon]
    exe_path = _find_executable(meta)
    if not exe_path:
        return {
            "status": "error",
            "output": f"[Host] 在 Windows 主機上找不到 '{canon}' 執行檔。",
            "exit_code": -1,
        }

    cwd_path, cwd_err = _resolve_safe_cwd(cwd)
    if cwd_err:
        return {"status": "error", "output": cwd_err, "exit_code": -1}

    safe_args: list[str] = []
    if args is not None:
        if not isinstance(args, list):
            return {
                "status": "error",
                "output": "[Host Parameter Error] args 必須是字串陣列 (list[str])。",
                "exit_code": -1,
            }
        safe_args = [str(a) for a in args]

    if canon == "qa-vision":
        arg_err = _validate_qa_vision_args(safe_args, cwd_path)
        if arg_err:
            return {"status": "error", "output": arg_err, "exit_code": -1}

    is_script = bool(meta.get("script"))
    extra_env_file = Path(exe_path).resolve().parent / ".env" if is_script else None
    cmd_argv = [_get_bridge_python(), exe_path, *safe_args] if is_script else [exe_path, *safe_args]

    default_to = max(DEFAULT_ASYNC_HOST_TIMEOUT_SEC, int(meta.get("default_timeout", DEFAULT_HOST_TIMEOUT_SEC)))
    try:
        effective_timeout = max(1, min(int(timeout if timeout is not None else default_to), MAX_HOST_TIMEOUT_SEC))
    except Exception:
        effective_timeout = default_to

    job_id = f"host_{uuid.uuid4().hex[:8]}"
    name = (job_name or "").strip() or f"{canon}_{job_id[-4:]}"
    _HOST_LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = _HOST_LOG_DIR / f"{job_id}.log"

    banner = (
        f"[Host Async Job: {job_id} | Tool: {canon} | Name: {name}]\n"
        f"Executable: {exe_path}\n"
        f"CWD: {cwd_path}\n"
        f"Args: {safe_args}\n"
        f"Started at: {time.strftime('%Y-%m-%d %H:%M:%S')} | Timeout: {effective_timeout}s\n"
        f"{'-' * 50}\n"
    )
    log_path.write_text(banner, encoding="utf-8")

    child_env = _build_child_env()
    try:
        log_fp = open(log_path, "a", encoding="utf-8", errors="replace")
        try:
            proc = subprocess.Popen(
                cmd_argv,
                cwd=str(cwd_path),
                env=child_env,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
            )
        finally:
            log_fp.close()
    except Exception as e:
        return {
            "status": "error",
            "output": f"[Host] 啟動背景任務 {canon} 失敗: {_redact_secrets(str(e), extra_env_file=extra_env_file)}",
            "exit_code": -1,
        }

    with _HOST_JOBS_LOCK:
        _HOST_JOBS[job_id] = {
            "job_id": job_id,
            "job_name": name,
            "host_tool": canon,
            "pid": proc.pid,
            "proc": proc,
            "status": "RUNNING",
            "exit_code": None,
            "log_file": str(log_path),
            "extra_env_file": extra_env_file,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "start_timestamp": time.time(),
            "elapsed_seconds": 0.0,
            "timeout": effective_timeout,
        }

    t = threading.Thread(
        target=_host_job_supervisor,
        args=(job_id, proc, log_path, effective_timeout, extra_env_file),
        daemon=True,
    )
    t.start()

    return {
        "status": "success",
        "job_id": job_id,
        "job_name": name,
        "job_status": "RUNNING",
        "host_tool": canon,
        "pid": proc.pid,
        "log_file": str(log_path),
        "timeout": effective_timeout,
        "output": (
            f"已在 Windows 主機背景啟動 {canon} [job_id: {job_id}, PID: {proc.pid}, Timeout: {effective_timeout}s]。\n"
            f"請使用 poll_job_status(job_id='{job_id}') 查詢進度與輸出；如需中止請呼叫 kill_job(job_id='{job_id}')。"
        ),
        "exit_code": 0,
    }


def poll_host_job(job_id: str) -> dict[str, Any]:
    with _HOST_JOBS_LOCK:
        job = _HOST_JOBS.get(job_id)
    if not job:
        return {
            "status": "not_found",
            "output": f"找不到主機背景任務 ID: {job_id}",
            "exit_code": -1,
        }

    if job["status"] == "RUNNING":
        elapsed = round(time.time() - job["start_timestamp"], 1)
    else:
        elapsed = job.get("elapsed_seconds", 0.0)
    if elapsed >= 60:
        m, s = divmod(int(elapsed), 60)
        elapsed_str = f"{m}m {s}s ({elapsed}s)"
    else:
        elapsed_str = f"{elapsed}s"

    tail = _tail_redacted_log(
        Path(job["log_file"]),
        n_lines=30,
        extra_env_file=job.get("extra_env_file"),
    )
    return {
        "status": "success",
        "job_id": job_id,
        "job_name": job["job_name"],
        "host_tool": job["host_tool"],
        "job_status": job["status"],
        "pid": job["pid"],
        "exit_code": 0,
        "job_exit_code": job.get("exit_code"),
        "elapsed_seconds": elapsed,
        "elapsed_time": elapsed_str,
        "summary_log": tail,
        "output": (
            f"主機任務 [{job['host_tool']}] 狀態: {job['status']} | 已耗時: {elapsed_str} (PID: {job['pid']})\n"
            f"最新輸出日誌:\n{tail or '(尚無輸出)'}"
        ),
    }


def stop_host_job(job_id: str) -> dict[str, Any]:
    with _HOST_JOBS_LOCK:
        job = _HOST_JOBS.get(job_id)
    if not job:
        return {
            "status": "not_found",
            "output": f"找不到主機背景任務 ID: {job_id}",
            "exit_code": -1,
        }
    if job["status"] != "RUNNING":
        return {
            "status": "already_terminated",
            "job_id": job_id,
            "job_status": job["status"],
            "output": f"主機任務 {job_id} 目前狀態為 {job['status']}，無需終止。",
            "exit_code": 0,
        }

    with _HOST_JOBS_LOCK:
        job["status"] = "KILLED"
    proc: subprocess.Popen = job["proc"]
    _kill_process_tree(proc.pid)
    try:
        proc.kill()
    except Exception:
        pass
    elapsed = round(time.time() - job["start_timestamp"], 1)
    with _HOST_JOBS_LOCK:
        job["elapsed_seconds"] = elapsed
        job["exit_code"] = 137
        job["completed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return {
        "status": "success",
        "job_id": job_id,
        "job_name": job["job_name"],
        "host_tool": job["host_tool"],
        "job_status": "KILLED",
        "elapsed_seconds": elapsed,
        "output": f"已終止 Windows 主機背景任務 [ID: {job_id}, Tool: {job['host_tool']}]，耗時: {elapsed}s。",
        "exit_code": 0,
    }


def list_host_jobs(limit: int = 10) -> list[dict[str, Any]]:
    with _HOST_JOBS_LOCK:
        items = list(_HOST_JOBS.values())
    now = time.time()
    out: list[dict[str, Any]] = []
    for j in reversed(items[-limit:]):
        el = round(now - j["start_timestamp"], 1) if j["status"] == "RUNNING" else j.get("elapsed_seconds", 0.0)
        m, s = divmod(int(el), 60)
        el_str = f"{m}m {s}s" if el >= 60 else f"{el}s"
        out.append(
            {
                "job_id": j["job_id"],
                "job_name": j["job_name"],
                "host_tool": j["host_tool"],
                "status": j["status"],
                "elapsed_time": el_str,
                "started_at": j.get("started_at"),
                "exit_code": j.get("exit_code"),
            }
        )
    return out
