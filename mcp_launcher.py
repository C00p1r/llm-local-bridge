"""Unified launcher for LLM Local Bridge MCP Server + Cloudflare Tunnel + GitHub auto-updater.

Features:
1. Starts `cloudflared` automatically (Quick Tunnel by default, or named/token tunnel)
   and captures the live `https://*.trycloudflare.com` URL without manual copy-paste.
2. Starts `mcp_server.py` using the project `.venv` Python with the detected `--public-url`
   and `--auth-mode oauth` (default, stateless Streamable HTTP).
3. Polls GitHub for new commits (default every 60s), safely pulls via `git pull --ff-only`
   (refusing to overwrite uncommitted tracked local edits unless `--force-reset` is passed),
   and restarts ONLY `mcp_server.py` while keeping `cloudflared` and its HTTPS URL alive.
4. Auto-restarts `mcp_server.py` on unexpected exit, and cleanly stops both processes on Ctrl+C.

Usage examples:
  python mcp_launcher.py                          # Quick Tunnel + OAuth MCP + GitHub watcher
  python mcp_launcher.py --auth-mode bearer       # Quick Tunnel + Bearer MCP
  python mcp_launcher.py --public-url https://mcp.example.com --no-tunnel
  python mcp_launcher.py --no-auto-update         # Disable GitHub polling
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import httpx

import config

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_REPO = "C00p1r/llm-local-bridge"
DEFAULT_BRANCH = "main"
DEFAULT_POLL_INTERVAL = 60
DEFAULT_WATCH_DEBOUNCE = 1.5
DEFAULT_PORT = int(os.getenv("MCP_PORT", "8001"))

_WATCH_IGNORED_NAMES = {"mcp_launcher.py"}

_TRYCLOUDFLARE_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)
_GITHUB_REMOTE_RE = re.compile(
    r"github\.com[:/](?P<owner>[^/]+)/(?P<repo>[^/\s]+?)(?:\.git)?$",
    re.IGNORECASE,
)


def _get_python_executable() -> str:
    venv_py = BASE_DIR / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        return str(venv_py.resolve())
    return sys.executable


def find_cloudflared() -> Optional[str]:
    found = shutil.which("cloudflared")
    if found:
        return found
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "cloudflared" / "cloudflared.exe",
        Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
        Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
    ]
    for p in candidates:
        if p.is_file():
            return str(p.resolve())
    return None


def detect_github_repo(base_dir: Path = BASE_DIR) -> str:
    try:
        res = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(base_dir),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode == 0:
            url = res.stdout.strip()
            m = _GITHUB_REMOTE_RE.search(url)
            if m:
                return f"{m.group('owner')}/{m.group('repo')}"
    except Exception:
        pass
    return DEFAULT_REPO


def detect_git_branch(base_dir: Path = BASE_DIR) -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(base_dir),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode == 0:
            branch = res.stdout.strip()
            if branch and branch != "HEAD":
                return branch
    except Exception:
        pass
    return DEFAULT_BRANCH


def get_local_head_sha(base_dir: Path = BASE_DIR) -> Optional[str]:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(base_dir),
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        return res.stdout.strip()
    except Exception:
        return None


def get_remote_head_sha(repo: str, branch: str) -> Optional[str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if config.GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {config.GITHUB_TOKEN}"
    url = f"https://api.github.com/repos/{repo}/commits/{branch}"
    try:
        res = httpx.get(url, headers=headers, timeout=10.0)
        if res.status_code == 200:
            return res.json().get("sha")
        print(f"[Launcher] 檢查遠端更新回傳 HTTP {res.status_code} ({repo}@{branch})")
    except Exception as e:
        print(f"[Launcher] 檢查遠端更新失敗: {e}")
    return None


def has_dirty_tracked_files(base_dir: Path = BASE_DIR) -> list[str]:
    """Return tracked files with uncommitted modifications (ignores untracked files)."""
    try:
        res = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            cwd=str(base_dir),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode == 0:
            return [line.strip() for line in res.stdout.splitlines() if line.strip()]
    except Exception:
        pass
    return []


def _parse_porcelain_paths(status_lines: list[str]) -> list[str]:
    paths: list[str] = []
    for line in status_lines:
        # Format: "M path" or "MM path" or "R  old -> new" (already stripped by caller)
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        p = parts[1].strip()
        if " -> " in p:
            old_p, new_p = p.split(" -> ", 1)
            paths.extend([old_p.strip().replace("\\", "/"), new_p.strip().replace("\\", "/")])
        else:
            paths.append(p.strip().strip('"').replace("\\", "/"))
    return sorted(set(p for p in paths if p))


def get_remote_changed_files(branch: str, base_dir: Path = BASE_DIR) -> tuple[bool, list[str], str]:
    """Return (ok, changed_paths, error_msg) between HEAD and origin/<branch>."""
    res = subprocess.run(
        ["git", "diff", "--name-only", f"HEAD..origin/{branch}"],
        cwd=str(base_dir),
        capture_output=True,
        text=True,
        timeout=15,
    )
    if res.returncode != 0:
        return False, [], res.stderr.strip() or "git diff 失敗"
    files = sorted({line.strip().replace("\\", "/") for line in res.stdout.splitlines() if line.strip()})
    return True, files, ""


def pull_latest(
    branch: str,
    *,
    force_reset: bool = False,
    strategy: str = "safe",
    base_dir: Path = BASE_DIR,
) -> tuple[bool, str]:
    """Pull latest commits safely.

    Strategies:
    - 'safe':     `git pull --ff-only`; skip if any tracked file has local edits.
    - 'stash-ff': fetch first; if remote changes do NOT overlap dirty tracked files,
                  stash those tracked files, `git pull --ff-only`, then `git stash pop`.
    - 'reset':    `git reset --hard origin/<branch>` (same as force_reset=True).

    Returns (updated, message).
    """
    eff_strategy = "reset" if force_reset else (strategy or "safe").strip().lower()
    dirty_lines = has_dirty_tracked_files(base_dir)
    dirty_paths = _parse_porcelain_paths(dirty_lines)

    if eff_strategy == "safe" and dirty_lines:
        preview = ", ".join(dirty_lines[:5])
        extra = f" 等共 {len(dirty_lines)} 項" if len(dirty_lines) > 5 else ""
        return (
            False,
            f"偵測到本地有未提交的追蹤檔修改 ({preview}{extra})，已跳過自動拉取以免覆蓋你的程式。請先 commit/stash、使用 --update-strategy stash-ff、或加上 --force-reset。",
        )

    fetch_res = subprocess.run(
        ["git", "fetch", "origin", branch],
        cwd=str(base_dir),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if fetch_res.returncode != 0:
        return False, f"git fetch 失敗: {fetch_res.stderr.strip()}"

    if eff_strategy == "reset":
        reset_res = subprocess.run(
            ["git", "reset", "--hard", f"origin/{branch}"],
            cwd=str(base_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if reset_res.returncode != 0:
            return False, f"git reset --hard 失敗: {reset_res.stderr.strip()}"
        return True, f"已強制對齊 origin/{branch}"

    if eff_strategy == "stash-ff" and dirty_paths:
        diff_ok, remote_files, diff_err = get_remote_changed_files(branch, base_dir)
        if not diff_ok:
            return False, f"無法比對遠端變更檔案（已跳過 stash-ff）: {diff_err}"
        overlap = sorted(set(dirty_paths) & set(remote_files))
        if overlap:
            preview = ", ".join(overlap[:5])
            extra = f" 等共 {len(overlap)} 個檔案" if len(overlap) > 5 else ""
            return (
                False,
                f"遠端更新與本地未提交修改重疊 ({preview}{extra})，已安全跳過以免衝突。請先手動 commit/merge。",
            )
        stash_res = subprocess.run(
            ["git", "stash", "push", "-m", "mcp-launcher-auto-stash", "--", *dirty_paths],
            cwd=str(base_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if stash_res.returncode != 0:
            return False, f"git stash push 失敗: {stash_res.stderr.strip()}"

        pull_res = subprocess.run(
            ["git", "pull", "--ff-only", "origin", branch],
            cwd=str(base_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
        pop_res = subprocess.run(
            ["git", "stash", "pop"],
            cwd=str(base_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if pull_res.returncode != 0:
            extra_warn = f"（stash pop 異常: {pop_res.stderr.strip()}）" if pop_res.returncode != 0 else ""
            return False, f"git pull --ff-only 失敗（可能分支已分岔）{extra_warn}: {pull_res.stderr.strip()}"
        if pop_res.returncode != 0:
            return (
                True,
                f"已拉取 origin/{branch}，但 git stash pop 發生異常（已保留在 stash 中，請手動 `git stash list` 檢查）: {pop_res.stderr.strip()}",
            )
        return True, f"已安全 stash-ff 拉取 origin/{branch}（保留本地未衝突修改: {', '.join(dirty_paths[:4])}）"

    pull_res = subprocess.run(
        ["git", "pull", "--ff-only", "origin", branch],
        cwd=str(base_dir),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if pull_res.returncode != 0:
        return False, f"git pull --ff-only 失敗（可能分支已分岔）: {pull_res.stderr.strip()}"
    return True, f"已安全拉取 origin/{branch} 最新內容"


def collect_local_watch_state(base_dir: Path = BASE_DIR) -> dict[Path, tuple[int, int]]:
    """Collect (mtime_ns, size) for runtime Python sources and .env."""
    state: dict[Path, tuple[int, int]] = {}
    targets: list[Path] = []
    try:
        targets.extend(p for p in base_dir.glob("*.py") if p.name not in _WATCH_IGNORED_NAMES)
        handlers_dir = base_dir / "handlers"
        if handlers_dir.is_dir():
            targets.extend(handlers_dir.glob("*.py"))
        env_file = base_dir / ".env"
        if env_file.is_file():
            targets.append(env_file)
    except Exception:
        return state

    for path in targets:
        try:
            st = path.stat()
            state[path.resolve()] = (st.st_mtime_ns, st.st_size)
        except OSError:
            continue
    return state


def get_launcher_stat(base_dir: Path = BASE_DIR) -> Optional[tuple[int, int]]:
    p = base_dir / "mcp_launcher.py"
    try:
        st = p.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def validate_python_files(paths: list[Path]) -> Optional[str]:
    """Syntax-check changed Python files without creating .pyc artifacts."""
    for path in paths:
        if path.suffix.lower() != ".py" or not path.is_file():
            continue
        try:
            src = path.read_text(encoding="utf-8")
            compile(src, str(path), "exec")
        except SyntaxError as exc:
            return f"{path.name}:{exc.lineno}: {exc.msg}"
        except Exception as exc:
            return f"{path.name}: {exc}"
    return None


def _stop_process(proc: Optional[subprocess.Popen], label: str, timeout: float = 5.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    print(f"[Launcher] 正在停止 {label} (PID {proc.pid})...")
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=3.0)
        except Exception:
            pass


def start_cloudflared_tunnel(
    cloudflared_bin: str,
    local_port: int,
    *,
    tunnel_token: str = "",
    tunnel_name: str = "",
    public_url: str = "",
    wait_url_timeout: float = 30.0,
) -> tuple[subprocess.Popen, str]:
    """Start cloudflared and wait for its HTTPS URL (for Quick Tunnel)."""
    if tunnel_token:
        cmd = [cloudflared_bin, "tunnel", "run", "--token", tunnel_token]
        mode_label = "Token Tunnel"
    elif tunnel_name:
        cmd = [cloudflared_bin, "tunnel", "run", tunnel_name]
        mode_label = f"Named Tunnel ({tunnel_name})"
    else:
        cmd = [cloudflared_bin, "tunnel", "--url", f"http://127.0.0.1:{local_port}"]
        mode_label = "Quick Tunnel"

    print(f"[Launcher] 啟動 Cloudflare {mode_label}...")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    found_url_event = threading.Event()
    detected_url: list[str] = []

    def _pump_output() -> None:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.rstrip()
            if not detected_url:
                m = _TRYCLOUDFLARE_RE.search(line)
                if m:
                    detected_url.append(m.group(0))
                    found_url_event.set()
            if line and ("trycloudflare.com" in line or "ERR" in line or "Registered tunnel connection" in line):
                print(f"[cloudflared] {line}")

    reader = threading.Thread(target=_pump_output, daemon=True)
    reader.start()

    if tunnel_token or tunnel_name:
        # Give named/token tunnel a moment to catch immediate config errors
        time.sleep(2.0)
        if proc.poll() is not None:
            raise RuntimeError(f"cloudflared 啟動失敗 (exit code {proc.returncode})")
        return proc, public_url.rstrip("/")

    if not found_url_event.wait(timeout=wait_url_timeout):
        if proc.poll() is not None:
            raise RuntimeError(f"cloudflared 提早結束 (exit code {proc.returncode})")
        raise RuntimeError(f"等待 Cloudflare Quick Tunnel 網址逾時 ({wait_url_timeout}s)")

    return proc, detected_url[0].rstrip("/")


def build_mcp_command(
    *,
    python_exe: str,
    host: str,
    port: int,
    mcp_path: str,
    auth_mode: str,
    public_url: str,
    allow_any_host: bool,
    stateful: bool,
) -> list[str]:
    cmd = [
        python_exe,
        str(BASE_DIR / "mcp_server.py"),
        "--host",
        host,
        "--port",
        str(port),
        "--path",
        mcp_path,
        "--auth-mode",
        auth_mode,
    ]
    if public_url:
        cmd.extend(["--public-url", public_url])
    if allow_any_host:
        cmd.append("--allow-any-host")
    if stateful:
        cmd.append("--stateful")
    return cmd


def _env_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="One-command launcher for Cloudflare Tunnel + MCP Server + GitHub auto-update."
    )
    parser.add_argument("--host", default=os.getenv("MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--path", default=os.getenv("MCP_PATH", "/mcp"))
    parser.add_argument(
        "--auth-mode",
        choices=["oauth", "bearer", "none"],
        default=os.getenv("MCP_AUTH_MODE", "oauth").strip().lower(),
        help="MCP authentication mode (default: oauth).",
    )
    parser.add_argument(
        "--public-url",
        default=os.getenv("MCP_PUBLIC_URL", "").strip(),
        help="Fixed public HTTPS URL (required when using --no-tunnel / --tunnel-name / --tunnel-token).",
    )
    parser.add_argument(
        "--tunnel-token",
        default=os.getenv("MCP_CLOUDFLARED_TOKEN", "").strip(),
        help="Cloudflare Tunnel token for a persistent named tunnel.",
    )
    parser.add_argument(
        "--tunnel-name",
        default=os.getenv("MCP_CLOUDFLARED_NAME", "").strip(),
        help="Local cloudflared named tunnel name.",
    )
    parser.add_argument(
        "--no-tunnel",
        action="store_true",
        help="Do not start cloudflared (only run MCP server + optional GitHub auto-update).",
    )
    parser.add_argument(
        "--stateful",
        action="store_true",
        help="Pass --stateful to mcp_server.py (default is stateless so restarts don't drop sessions).",
    )
    parser.add_argument(
        "--no-auto-update",
        action="store_true",
        default=not _env_bool("MCP_AUTO_UPDATE", True),
        help="Disable GitHub update polling.",
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=int(os.getenv("MCP_UPDATE_INTERVAL", str(DEFAULT_POLL_INTERVAL))),
        help=f"GitHub polling interval in seconds (default: {DEFAULT_POLL_INTERVAL}).",
    )
    parser.add_argument(
        "--repo",
        default=os.getenv("MCP_UPDATE_REPO", "").strip(),
        help="GitHub repo (owner/repo); auto-detected from git remote origin if omitted.",
    )
    parser.add_argument(
        "--branch",
        default=os.getenv("MCP_UPDATE_BRANCH", "").strip(),
        help="GitHub branch to track; auto-detected from current git branch if omitted.",
    )
    parser.add_argument(
        "--force-reset",
        action="store_true",
        help="Use `git reset --hard origin/<branch>` on update (WARNING: discards uncommitted local edits).",
    )
    parser.add_argument(
        "--update-strategy",
        choices=["safe", "stash-ff", "reset"],
        default=os.getenv("MCP_UPDATE_STRATEGY", "safe").strip().lower() or "safe",
        help="GitHub auto-update strategy: safe (default), stash-ff (only if no file overlap), or reset.",
    )
    parser.add_argument(
        "--no-watch-local",
        action="store_true",
        default=not _env_bool("MCP_WATCH_LOCAL", True),
        help="Disable local file watcher auto-restart for mcp_server.py.",
    )
    parser.add_argument(
        "--watch-debounce",
        type=float,
        default=float(os.getenv("MCP_WATCH_DEBOUNCE", str(DEFAULT_WATCH_DEBOUNCE))),
        help=f"Debounce window in seconds for local file changes (default: {DEFAULT_WATCH_DEBOUNCE}).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> None:
    args = parse_args(argv)
    python_exe = _get_python_executable()
    auto_update = not args.no_auto_update
    update_strategy = "reset" if args.force_reset else args.update_strategy
    watch_local = not args.no_watch_local
    watch_debounce = max(0.5, float(args.watch_debounce))
    poll_interval = max(15, int(args.poll_interval))
    repo = args.repo or detect_github_repo()
    branch = args.branch or detect_git_branch()
    norm_path = args.path if args.path.startswith("/") else f"/{args.path}"

    print("=" * 64)
    print(" LLM Local Bridge — MCP Unified Launcher")
    print("=" * 64)
    print(f" Repo / Branch : {repo} @ {branch}")
    print(f" Auto-update   : {'ON (every ' + str(poll_interval) + 's, strategy=' + update_strategy + ')' if auto_update else 'OFF'}")
    print(f" Local watch   : {'ON (debounce ' + f'{watch_debounce:.1f}' + 's, syntax-guarded)' if watch_local else 'OFF'}")
    print(f" Auth mode     : {args.auth_mode}")
    print(f" Local bind    : http://{args.host}:{args.port}{norm_path}")

    # Optional pre-start update check
    if auto_update:
        local_sha = get_local_head_sha()
        remote_sha = get_remote_head_sha(repo, branch)
        if local_sha and remote_sha and local_sha != remote_sha:
            print(f"[Launcher] 啟動前偵測到遠端更新: {local_sha[:7]} -> {remote_sha[:7]}")
            ok, msg = pull_latest(branch, force_reset=args.force_reset, strategy=update_strategy)
            print(f"[Launcher] {msg}")
            if ok:
                # Re-exec launcher itself so updated launcher/dependencies take effect immediately
                print("[Launcher] 已更新，重新啟動 launcher...")
                os.execv(python_exe, [python_exe, str(Path(__file__).resolve()), *(argv if argv is not None else sys.argv[1:])])

    tunnel_proc: Optional[subprocess.Popen] = None
    mcp_proc: Optional[subprocess.Popen] = None
    public_url = args.public_url.rstrip("/")
    allow_any_host = False

    try:
        if not args.no_tunnel:
            cf_bin = find_cloudflared()
            if not cf_bin:
                print(
                    "[Launcher] ERROR: 找不到 cloudflared 執行檔。請先安裝 cloudflared 或加上 --no-tunnel。",
                    file=sys.stderr,
                )
                sys.exit(1)
            tunnel_proc, detected = start_cloudflared_tunnel(
                cf_bin,
                args.port,
                tunnel_token=args.tunnel_token,
                tunnel_name=args.tunnel_name,
                public_url=public_url,
            )
            if detected:
                public_url = detected
            if not args.tunnel_token and not args.tunnel_name:
                allow_any_host = True
            print("-" * 64)
            print(f" Cloudflare HTTPS : {public_url or '(named/token tunnel)'}")
            if public_url:
                print(f" Gemini Connector : {public_url}{norm_path}")
                print(f" Health Check     : {public_url}/health")
            print("-" * 64)
        else:
            if public_url:
                print(f" Public URL       : {public_url}{norm_path}")

        mcp_cmd = build_mcp_command(
            python_exe=python_exe,
            host=args.host,
            port=args.port,
            mcp_path=norm_path,
            auth_mode=args.auth_mode,
            public_url=public_url,
            allow_any_host=allow_any_host,
            stateful=args.stateful,
        )

        mcp_started_at = 0.0

        def start_mcp(reason: str = "initial") -> subprocess.Popen:
            nonlocal mcp_started_at
            env = os.environ.copy()
            env["MCP_GIT_SHA"] = (get_local_head_sha() or "")[:12]
            env["MCP_GIT_DIRTY"] = "1" if has_dirty_tracked_files() else "0"
            env["MCP_STARTED_AT"] = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())
            env["MCP_RELOAD_REASON"] = reason
            print(f"[Launcher] 啟動 mcp_server.py (reason={reason}, sha={env['MCP_GIT_SHA'][:7] or 'unknown'}, dirty={env['MCP_GIT_DIRTY']})...")
            mcp_started_at = time.time()
            return subprocess.Popen(mcp_cmd, cwd=str(BASE_DIR), env=env)

        mcp_proc = start_mcp("initial")
        last_check_ts = time.time()
        last_skipped_sha: Optional[str] = None
        last_skipped_dirty: tuple[str, ...] = ()

        # Local file watcher state
        watch_baseline = collect_local_watch_state()
        launcher_baseline = get_launcher_stat()
        launcher_warned_stat: Optional[tuple[int, int]] = None
        pending_watch_state: Optional[dict[Path, tuple[int, int]]] = None
        pending_change_ts = 0.0
        last_syntax_err_sig: Optional[str] = None
        crash_streak = 0

        def _restart_mcp(reason: str) -> None:
            nonlocal mcp_proc, watch_baseline, pending_watch_state, last_syntax_err_sig, crash_streak
            _stop_process(mcp_proc, "mcp_server.py")
            watch_baseline = collect_local_watch_state()
            pending_watch_state = None
            last_syntax_err_sig = None
            crash_streak = 0
            mcp_proc = start_mcp(reason)

        while True:
            time.sleep(0.5 if watch_local else 2.0)

            # Check tunnel health
            if tunnel_proc is not None and tunnel_proc.poll() is not None:
                print(f"[Launcher] WARNING: cloudflared 已結束 (code={tunnel_proc.returncode})，正在重新啟動...")
                cf_bin = find_cloudflared()
                if cf_bin:
                    tunnel_proc, new_url = start_cloudflared_tunnel(
                        cf_bin,
                        args.port,
                        tunnel_token=args.tunnel_token,
                        tunnel_name=args.tunnel_name,
                        public_url=public_url,
                    )
                    if new_url and new_url != public_url:
                        public_url = new_url
                        print(f"[Launcher] 新 Tunnel URL: {public_url}{norm_path}（請更新 Gemini Web Connector 網址）")
                        mcp_cmd = build_mcp_command(
                            python_exe=python_exe,
                            host=args.host,
                            port=args.port,
                            mcp_path=norm_path,
                            auth_mode=args.auth_mode,
                            public_url=public_url,
                            allow_any_host=allow_any_host,
                            stateful=args.stateful,
                        )
                        _restart_mcp("tunnel-url-change")

            # Auto-restart mcp_server if it crashes unexpectedly (with backoff on crash loop)
            if mcp_proc.poll() is not None:
                uptime = time.time() - mcp_started_at
                if uptime < 5.0:
                    crash_streak += 1
                else:
                    crash_streak = 0
                delay = min(30.0, 3.0 * (2 ** max(0, crash_streak - 1)))
                print(f"[Launcher] WARNING: mcp_server.py 已結束 (code={mcp_proc.returncode}, uptime={uptime:.1f}s)，{delay:.0f} 秒後重啟...")
                time.sleep(delay)
                mcp_proc = start_mcp("crash-restart")
                watch_baseline = collect_local_watch_state()

            # Reset crash streak once healthy
            if crash_streak > 0 and (time.time() - mcp_started_at) >= 10.0:
                crash_streak = 0

            # Local file watcher (syntax-guarded hot restart, preserves Cloudflare Tunnel)
            if watch_local:
                cur_launcher_stat = get_launcher_stat()
                if (
                    cur_launcher_stat is not None
                    and launcher_baseline is not None
                    and cur_launcher_stat != launcher_baseline
                    and cur_launcher_stat != launcher_warned_stat
                ):
                    launcher_warned_stat = cur_launcher_stat
                    print("[Launcher] 偵測到 mcp_launcher.py 本機已變更（為保留 Cloudflare Tunnel 網址不會自動重啟 launcher，請於方便時手動重啟）。")

                cur_state = collect_local_watch_state()
                if cur_state != watch_baseline:
                    if pending_watch_state != cur_state:
                        pending_watch_state = cur_state
                        pending_change_ts = time.time()
                    elif (time.time() - pending_change_ts) >= watch_debounce:
                        changed_paths = sorted(
                            {
                                p
                                for p in (set(cur_state) | set(watch_baseline))
                                if cur_state.get(p) != watch_baseline.get(p)
                            },
                            key=lambda p: str(p),
                        )
                        syntax_err = validate_python_files(changed_paths)
                        if syntax_err:
                            err_sig = f"{syntax_err}|{changed_paths}"
                            if err_sig != last_syntax_err_sig:
                                last_syntax_err_sig = err_sig
                                print(f"[Launcher] 偵測到本地變更但有語法錯誤，暫緩重啟（保持舊服務運作）: {syntax_err}")
                            watch_baseline = cur_state
                            pending_watch_state = None
                        else:
                            names = ", ".join(
                                str(p.relative_to(BASE_DIR)) if p.is_relative_to(BASE_DIR) else p.name
                                for p in changed_paths[:6]
                            )
                            extra = f" 等 {len(changed_paths)} 檔" if len(changed_paths) > 6 else ""
                            print(f"[Launcher] 偵測到本地程式碼更新 ({names}{extra})，正在熱重啟 mcp_server.py（保留 Cloudflare Tunnel）...")
                            _restart_mcp("local-change")
                else:
                    pending_watch_state = None

            # Poll GitHub for updates
            if auto_update and (time.time() - last_check_ts >= poll_interval):
                last_check_ts = time.time()
                local_sha = get_local_head_sha()
                remote_sha = get_remote_head_sha(repo, branch)
                if local_sha and remote_sha and local_sha != remote_sha:
                    cur_dirty = tuple(has_dirty_tracked_files())
                    # Retry immediately if working tree state changed (e.g. user committed/stashed)
                    if remote_sha == last_skipped_sha and cur_dirty == last_skipped_dirty:
                        continue
                    print(f"[Launcher] 發現 GitHub 新 Commit: {local_sha[:7]} -> {remote_sha[:7]} (strategy={update_strategy})")
                    ok, msg = pull_latest(branch, force_reset=args.force_reset, strategy=update_strategy)
                    print(f"[Launcher] {msg}")
                    if ok:
                        last_skipped_sha = None
                        last_skipped_dirty = ()
                        print("[Launcher] 更新完成，重啟 mcp_server.py（保留 Cloudflare Tunnel 不中斷）...")
                        _restart_mcp("github-update")
                    else:
                        last_skipped_sha = remote_sha
                        last_skipped_dirty = cur_dirty
    except KeyboardInterrupt:
        print("\n[Launcher] 收到中斷訊號，正在關閉所有服務...")
    finally:
        _stop_process(mcp_proc, "mcp_server.py")
        _stop_process(tunnel_proc, "cloudflared")
        print("[Launcher] 已全部停止。")


if __name__ == "__main__":
    main()
