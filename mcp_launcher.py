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
DEFAULT_PORT = int(os.getenv("MCP_PORT", "8001"))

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


def pull_latest(branch: str, *, force_reset: bool = False, base_dir: Path = BASE_DIR) -> tuple[bool, str]:
    """Pull latest commits safely.

    Returns (updated, message). Never runs `reset --hard` unless `force_reset=True`.
    """
    if not force_reset:
        dirty = has_dirty_tracked_files(base_dir)
        if dirty:
            preview = ", ".join(dirty[:5])
            extra = f" 等共 {len(dirty)} 項" if len(dirty) > 5 else ""
            return (
                False,
                f"偵測到本地有未提交的追蹤檔修改 ({preview}{extra})，已跳過自動拉取以免覆蓋你的程式。請先 commit/stash 或加上 --force-reset。",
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

    if force_reset:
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
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> None:
    args = parse_args(argv)
    python_exe = _get_python_executable()
    auto_update = not args.no_auto_update
    poll_interval = max(15, int(args.poll_interval))
    repo = args.repo or detect_github_repo()
    branch = args.branch or detect_git_branch()
    norm_path = args.path if args.path.startswith("/") else f"/{args.path}"

    print("=" * 64)
    print(" LLM Local Bridge — MCP Unified Launcher")
    print("=" * 64)
    print(f" Repo / Branch : {repo} @ {branch}")
    print(f" Auto-update   : {'ON (every ' + str(poll_interval) + 's, ' + ('reset --hard' if args.force_reset else 'safe ff-only') + ')' if auto_update else 'OFF'}")
    print(f" Auth mode     : {args.auth_mode}")
    print(f" Local bind    : http://{args.host}:{args.port}{norm_path}")

    # Optional pre-start update check
    if auto_update:
        local_sha = get_local_head_sha()
        remote_sha = get_remote_head_sha(repo, branch)
        if local_sha and remote_sha and local_sha != remote_sha:
            print(f"[Launcher] 啟動前偵測到遠端更新: {local_sha[:7]} -> {remote_sha[:7]}")
            ok, msg = pull_latest(branch, force_reset=args.force_reset)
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

        def start_mcp() -> subprocess.Popen:
            print("[Launcher] 啟動 mcp_server.py...")
            return subprocess.Popen(mcp_cmd, cwd=str(BASE_DIR))

        mcp_proc = start_mcp()
        last_check_ts = time.time()
        last_skipped_sha: Optional[str] = None

        while True:
            time.sleep(2.0)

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
                        _stop_process(mcp_proc, "mcp_server.py")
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
                        mcp_proc = start_mcp()

            # Auto-restart mcp_server if it crashes unexpectedly
            if mcp_proc.poll() is not None:
                print(f"[Launcher] WARNING: mcp_server.py 已結束 (code={mcp_proc.returncode})，3 秒後重啟...")
                time.sleep(3.0)
                mcp_proc = start_mcp()

            # Poll GitHub for updates
            if auto_update and (time.time() - last_check_ts >= poll_interval):
                last_check_ts = time.time()
                local_sha = get_local_head_sha()
                remote_sha = get_remote_head_sha(repo, branch)
                if local_sha and remote_sha and local_sha != remote_sha:
                    if remote_sha == last_skipped_sha:
                        continue
                    print(f"[Launcher] 發現 GitHub 新 Commit: {local_sha[:7]} -> {remote_sha[:7]}")
                    ok, msg = pull_latest(branch, force_reset=args.force_reset)
                    print(f"[Launcher] {msg}")
                    if ok:
                        last_skipped_sha = None
                        print("[Launcher] 更新完成，重啟 mcp_server.py（保留 Cloudflare Tunnel 不中斷）...")
                        _stop_process(mcp_proc, "mcp_server.py")
                        mcp_proc = start_mcp()
                    else:
                        # Avoid spamming the same warning every poll cycle
                        last_skipped_sha = remote_sha
    except KeyboardInterrupt:
        print("\n[Launcher] 收到中斷訊號，正在關閉所有服務...")
    finally:
        _stop_process(mcp_proc, "mcp_server.py")
        _stop_process(tunnel_proc, "cloudflared")
        print("[Launcher] 已全部停止。")


if __name__ == "__main__":
    main()
