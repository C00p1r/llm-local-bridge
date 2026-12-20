"""MCP server adapter for LLM Local Bridge.

Exposes all existing LLM Local Bridge tools (sandboxed bash, transient scripts,
async jobs, workspace file read/write/replace/patch_and_test, code search,
AST outline, Git/GitHub actions, workspace pinning/memory) over standard MCP:

- Streamable HTTP (default, required by Gemini Web custom MCP connectors)
- SSE (optional legacy transport)
- stdio (optional local transport for Antigravity / Claude Desktop / Gemini CLI)

Run examples:
  python mcp_server.py                          # Streamable HTTP on 127.0.0.1:8001/mcp (Bearer auth)
  python mcp_server.py --auth-mode oauth \\
      --public-url https://your-domain.example  # OAuth 2.1 + PKCE + DCR for Gemini Web
  python mcp_server.py --transport stdio        # Local stdio MCP server
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hmac
import inspect
import json
import os
import platform
import secrets
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Annotated, Any, Optional
from urllib.parse import urlparse

import uvicorn
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import Field
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

import config
import github_client
import memory_manager
from handlers import register_all_handlers
from mcp_auth import BearerTokenMiddleware, SingleOwnerOAuthProvider
from tools import TOOL_CATALOG, TOOL_HANDLERS, validate_tool_parameters

# Tools that modify workspace files / pinned project state
MUTATING_TOOLS = {
    "file_write",
    "file_replace",
    "patch_and_test",
    "run_script",
    "set_active_project",
}

READ_ONLY_TOOLS = {
    "file_read",
    "read_image",
    "list_dir",
    "get_outline",
    "grep_code",
    "search_codebase",
    "find_definition",
    "find_references",
    "git_diff",
    "git_status",
    "git_log",
    "git_blame",
    "get_workspace_state",
    "poll_job_status",
    "list_jobs",
    "list_tool",
    "list_host_tools",
    "get_colab_status",
    "inspect_colab_runtime",
    "colab_list_files",
    "get_colab_web_url",
}

DESTRUCTIVE_TOOLS = {
    "execute_command",
    "run_script",
    "execute_async",
    "kill_job",
    "run_host_tool",
    "run_host_tool_async",
    "file_write",
    "file_replace",
    "patch_and_test",
    "git_pull",
    "git_push",
    "git_checkout",
    "git_clean",
    "create_colab_runtime",
    "stop_colab_runtime",
    "restart_colab_kernel",
    "interrupt_colab_kernel",
    "run_colab_code",
    "run_colab_shell",
    "run_colab_notebook",
    "install_colab_packages",
    "colab_upload_file",
    "colab_download_file",
    "colab_delete_file",
    "set_billing_day",
    "colab_run_async",
}

OPEN_WORLD_TOOLS = {
    "run_host_tool",
    "run_host_tool_async",
    "git_clone",
    "git_fetch",
    "git_pull",
    "git_push",
    "create_colab_runtime",
    "stop_colab_runtime",
    "run_colab_code",
    "run_colab_shell",
    "run_colab_notebook",
    "install_colab_packages",
    "colab_upload_file",
    "colab_download_file",
    "colab_delete_file",
    "colab_run_async",
}

# Extra existing handler from github_client.py that is exposed in server.py (/git/fetch)
EXTRA_TOOL_SPECS = [
    {
        "name": "git_fetch",
        "description": "從遠端儲存庫抓取最新參照 (git fetch)",
        "parameters": {
            "subfolder": {
                "type": "str",
                "required": False,
                "default": "",
                "description": "工作區子資料夾",
            },
            "remote": {
                "type": "str",
                "required": False,
                "default": "origin",
                "description": "遠端主機名稱",
            },
        },
    }
]

_TYPE_MAP: dict[str, Any] = {
    "str": str,
    "string": str,
    "int": int,
    "integer": int,
    "float": float,
    "bool": bool,
    "boolean": bool,
    "dict": dict[str, Any],
    "list": list[Any],
    "list[str]": list[str],
    "list[int]": list[int],
}

_SERVER_INSTRUCTIONS = (
    "LLM Local Bridge MCP server. Provides sandboxed bash/script execution "
    "(Docker --network none), async background jobs, safe workspace file "
    "read/write/replace/patch_and_test, code search/AST navigation, "
    "host-side Git/GitHub operations, and allowlisted Windows host CLI tools. "
    "AUTONOMOUS MULTI-STEP EXECUTION: "
    "When the user gives a multi-step task or a high-level goal, chain all necessary "
    "tool calls continuously within the same turn until the goal is finished or truly blocked. "
    "Do NOT stop after a single tool call to report partial progress, announce your next step, "
    "or ask 'Should I proceed?' / '要我繼續嗎？' for routine, read-only, reversible, or explicitly requested steps. "
    "Batch independent read-only lookups in parallel. "
    "If a tool call fails due to a transient error, typo, wrong flag, or missing path, "
    "diagnose and retry/fix immediately in the same turn instead of pausing to ask. "
    "Only stop to ask the user when: (1) an irreversible/external action was NOT explicitly requested "
    "(e.g., git_push, deleting user data, public YouTube upload), (2) requirements are genuinely ambiguous, "
    "or (3) you remain blocked after retrying. "
    "IMPORTANT: For Windows host executables/scripts (gflow, youtube-uploader, ffmpeg, ffprobe, "
    "qa-vision, yt-dlp, ingest-sources, split-and-score, etc.), NEVER use execute_command "
    "(which runs inside an offline Linux Docker container). "
    "Use list_host_tools to inspect availability and run_host_tool(tool=..., args=[...]) "
    "for fast (<45s) commands. "
    "LONG-RUNNING HOST JOBS (IMPORTANT to avoid Cloudflare 502 / HTTP timeouts): "
    "For bench-proxy-res, split-and-score, ingest-sources, gflow, youtube-uploader, heavy ffmpeg, "
    "or multi-image qa-vision, ALWAYS use run_host_tool_async(tool=..., args=[...]) instead of run_host_tool, "
    "then poll with poll_job_status(job_id=...) (or kill_job(job_id=...)). "
    "Do NOT run multiple heavy media/benchmark tools in parallel. "
    "COLAB MONITOR (Google Colab cloud GPU/CPU/TPU): "
    "Use get_colab_status / create_colab_runtime / run_colab_code / run_colab_shell / run_colab_notebook / "
    "install_colab_packages / colab_upload_file / colab_download_file / stop_colab_runtime directly — no VS Code needed. "
    "All local paths for Colab tools are restricted to WORKSPACE_DIR (colab_download_file defaults into the active workspace project). "
    "For Colab operations expected to exceed 45s, ALWAYS use colab_run_async(tool=..., args={...}) and poll with poll_job_status(job_id=...) "
    "to avoid Cloudflare 502 timeouts. Right-size hardware (CPU for setup, T4/L4 for standard GPU, A100 only when needed). "
    "ALWAYS stop Colab runtimes (auto_stop=True or stop_colab_runtime) when done after saving outputs, and confirm burn rate returns to 0.00/hr via get_colab_status. "
    "To visually inspect local images (.png, .jpg, .webp, .gif, etc.), always use read_image(path=...) instead of file_read. "
    "Prefer grep_code / find_definition / get_outline before reading large files. "
    "Do not run git commands via execute_command; use the dedicated git_* tools."
)


def _check_docker_status() -> dict[str, Any]:
    try:
        res = subprocess.run(
            ["docker", "info"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            return {"available": True, "message": "Docker 運行中"}
        return {
            "available": False,
            "message": f"Docker 未啟動或無回應: {res.stderr.strip()}",
        }
    except FileNotFoundError:
        return {"available": False, "message": "系統未偵測到 Docker 指令"}
    except Exception as e:
        return {"available": False, "message": f"Docker 檢查異常: {e}"}


def _ensure_handlers_registered() -> None:
    register_all_handlers()
    if "git_fetch" not in TOOL_HANDLERS:
        async def _handle_git_fetch(params: dict[str, Any]) -> dict[str, Any]:
            return await github_client.handle_github_action("fetch", params)

        TOOL_HANDLERS["git_fetch"] = _handle_git_fetch


def _iter_tool_specs() -> list[dict[str, Any]]:
    seen: set[str] = set()
    specs: list[dict[str, Any]] = []
    for category_tools in TOOL_CATALOG.values():
        for spec in category_tools:
            name = spec.get("name", "")
            if name and name not in seen and name in TOOL_HANDLERS:
                seen.add(name)
                specs.append(spec)
    for spec in EXTRA_TOOL_SPECS:
        name = spec.get("name", "")
        if name and name not in seen and name in TOOL_HANDLERS:
            seen.add(name)
            specs.append(spec)
    return specs


def _build_annotations(tool_name: str) -> ToolAnnotations:
    is_read_only = tool_name in READ_ONLY_TOOLS
    return ToolAnnotations(
        read_only_hint=is_read_only,
        destructive_hint=(False if is_read_only else (tool_name in DESTRUCTIVE_TOOLS)),
        idempotent_hint=is_read_only,
        open_world_hint=(tool_name in OPEN_WORLD_TOOLS),
    )


_EPHEMERAL_IMAGE_TTL_SEC = 15 * 60  # 15 minutes
_EPHEMERAL_IMAGE_MAX_ITEMS = 50
_EPHEMERAL_IMAGE_MAX_BYTES = 50 * 1024 * 1024  # 50 MB RAM cap

_MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
}


class EphemeralImageStore:
    """In-memory store for short-lived, unguessable image preview URLs (/img/<token>).

    Allows Gemini Web (which may strip MCP ImageContent blocks before reaching the
    model) to render local images via HTTPS Markdown links or URL fetching without
    writing any files into workspace/.
    """

    def __init__(
        self,
        ttl_sec: int = _EPHEMERAL_IMAGE_TTL_SEC,
        max_items: int = _EPHEMERAL_IMAGE_MAX_ITEMS,
        max_bytes: int = _EPHEMERAL_IMAGE_MAX_BYTES,
    ) -> None:
        self._ttl_sec = ttl_sec
        self._max_items = max_items
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._items: OrderedDict[str, tuple[bytes, str, float]] = OrderedDict()
        self._total_bytes = 0

    def _evict_locked(self, now: float) -> None:
        expired = [k for k, (_b, _m, exp) in self._items.items() if exp <= now]
        for k in expired:
            data, _m, _e = self._items.pop(k)
            self._total_bytes -= len(data)
        while self._items and (
            len(self._items) > self._max_items or self._total_bytes > self._max_bytes
        ):
            _k, (data, _m, _e) = self._items.popitem(last=False)
            self._total_bytes -= len(data)

    def put(self, data: bytes, mime_type: str) -> str:
        ext = _MIME_TO_EXT.get(mime_type, ".bin")
        key = f"{secrets.token_urlsafe(24)}{ext}"
        now = time.time()
        with self._lock:
            self._evict_locked(now)
            self._items[key] = (data, mime_type, now + self._ttl_sec)
            self._total_bytes += len(data)
            self._evict_locked(now)
        return key

    def get(self, key: str) -> Optional[tuple[bytes, str]]:
        now = time.time()
        with self._lock:
            self._evict_locked(now)
            entry = self._items.get(key)
            if not entry:
                return None
            data, mime_type, exp = entry
            if exp <= now:
                self._items.pop(key, None)
                self._total_bytes -= len(data)
                return None
            self._items.move_to_end(key)
            return data, mime_type


def _format_tool_result(
    tool_name: str,
    res: Any,
    *,
    image_store: Optional[EphemeralImageStore] = None,
    preview_base_url: str = "",
) -> CallToolResult:
    if not isinstance(res, dict):
        return CallToolResult(
            content=[TextContent(type="text", text=str(res))],
            is_error=False,
        )

    status = str(res.get("status", "")).lower()
    exit_code = res.get("exit_code")
    is_error = (status in {"error", "failed", "timeout", "not_found"}) or (
        exit_code is not None and exit_code != 0
    )

    # Prefer concise human/LLM-readable output when present
    if tool_name == "list_tool":
        text = json.dumps(res, ensure_ascii=False, indent=2)
    elif "output" in res and res["output"] is not None:
        parts = [str(res["output"])]
        meta: dict[str, Any] = {}
        for key in (
            "status",
            "exit_code",
            "job_id",
            "job_status",
            "job_exit_code",
            "elapsed_time",
            "active_project",
            "total_lines",
            "range",
            "git_branch",
            "git_dirty",
            "rolled_back",
            "host_tool",
            "colab_tool",
        ):
            if key in res and res[key] is not None:
                meta[key] = res[key]
        if meta:
            meta_line = " | ".join(f"{k}={v}" for k, v in meta.items())
            parts.append(f"\n[Meta] {meta_line}")
        text = "\n".join(parts)
    else:
        text = json.dumps(res, ensure_ascii=False, indent=2)

    content: list[Any] = []
    preview_lines: list[str] = []
    images = res.get("images")
    if isinstance(images, list):
        for img in images:
            if isinstance(img, dict) and img.get("data") and img.get("mime_type"):
                b64_data = str(img["data"])
                mime_type = str(img["mime_type"])
                content.append(
                    ImageContent(
                        type="image",
                        data=b64_data,
                        mime_type=mime_type,
                    )
                )
                if image_store is not None and preview_base_url:
                    try:
                        raw_bytes = base64.b64decode(b64_data)
                        key = image_store.put(raw_bytes, mime_type)
                        url = f"{preview_base_url.rstrip('/')}/img/{key}"
                        alt = str(img.get("filename") or "image")
                        ttl_min = max(1, image_store._ttl_sec // 60)
                        preview_lines.append(
                            f"\nPreview URL ({ttl_min} min TTL, no auth header needed): {url}\n"
                            f"Markdown: ![{alt}]({url})\n"
                            f"[Hint] If your MCP client strips ImageContent blocks, render the Markdown link above for the user or fetch the Preview URL if supported."
                        )
                    except Exception:
                        pass

    if preview_lines:
        text = text + "\n".join(preview_lines)
    content.append(TextContent(type="text", text=text))

    return CallToolResult(
        content=content,
        is_error=is_error,
    )


def _make_tool_callable(
    spec: dict[str, Any],
    *,
    image_store: Optional[EphemeralImageStore] = None,
    preview_base_url: str = "",
):
    tool_name = spec["name"]
    param_specs: dict[str, dict[str, Any]] = spec.get("parameters", {})

    async def _invoke(**kwargs: Any) -> CallToolResult:
        # Drop None values for optional parameters so existing handlers use defaults
        cleaned: dict[str, Any] = {}
        for key, val in kwargs.items():
            pmeta = param_specs.get(key, {})
            if val is None and not pmeta.get("required", False):
                if "default" in pmeta and pmeta["default"] is None:
                    cleaned[key] = None
                continue
            cleaned[key] = val

        is_valid, err_msg = validate_tool_parameters(tool_name, cleaned)
        if not is_valid:
            return CallToolResult(
                content=[TextContent(type="text", text=err_msg)],
                is_error=True,
            )

        handler = TOOL_HANDLERS[tool_name]
        try:
            if inspect.iscoroutinefunction(handler):
                res = await handler(cleaned)
            else:
                res = handler(cleaned)
        except Exception as exc:
            return CallToolResult(
                content=[
                    TextContent(
                        type="text",
                        text=f"[Bridge MCP Error] {tool_name} 執行異常: {exc}",
                    )
                ],
                is_error=True,
            )

        if tool_name in MUTATING_TOOLS:
            try:
                memory_manager.schedule_background_snapshot()
            except Exception:
                pass

        if isinstance(res, dict):
            res.setdefault("active_project", config.get_active_project())
        return _format_tool_result(
            tool_name,
            res,
            image_store=image_store,
            preview_base_url=preview_base_url,
        )

    # Dynamically construct typed Signature & annotations from TOOL_CATALOG
    sig_params: list[inspect.Parameter] = []
    annotations: dict[str, Any] = {}

    for pname, pmeta in param_specs.items():
        base_type = _TYPE_MAP.get(str(pmeta.get("type", "str")).lower(), str)
        desc = str(pmeta.get("description", ""))
        required = bool(pmeta.get("required", False))
        has_default = "default" in pmeta
        default_val = pmeta.get("default", inspect.Parameter.empty)

        if required:
            annotated = Annotated[base_type, Field(description=desc)]
            param_default: Any = inspect.Parameter.empty
        elif has_default and isinstance(default_val, list):
            # Avoid anyOf[array, null] which strict MCP clients (e.g. Gemini Web) may reject
            annotated = Annotated[
                base_type, Field(default_factory=lambda v=default_val: list(v), description=desc)
            ]
            param_default = inspect.Parameter.empty
        elif has_default and isinstance(default_val, dict):
            annotated = Annotated[
                base_type, Field(default_factory=lambda v=default_val: dict(v), description=desc)
            ]
            param_default = inspect.Parameter.empty
        elif has_default and default_val is not None:
            annotated = Annotated[base_type, Field(description=desc)]
            param_default = default_val
        else:
            annotated = Annotated[Optional[base_type], Field(description=desc)]
            param_default = None

        sig_params.append(
            inspect.Parameter(
                pname,
                kind=inspect.Parameter.KEYWORD_ONLY,
                default=param_default,
                annotation=annotated,
            )
        )
        annotations[pname] = annotated

    annotations["return"] = CallToolResult
    _invoke.__name__ = tool_name
    _invoke.__doc__ = spec.get("description", "")
    _invoke.__signature__ = inspect.Signature(
        parameters=sig_params, return_annotation=CallToolResult
    )
    _invoke.__annotations__ = annotations
    return _invoke


def _read_only_workspace_context() -> str:
    """Build a read-only workspace snapshot without writing to workspace/."""
    workspace_dir = config.WORKSPACE_DIR
    tree = memory_manager.get_directory_tree(workspace_dir)
    tree_str = memory_manager.format_tree_text(tree)
    return (
        f"[WORKSPACE CONTEXT (read-only snapshot)]\n"
        f"- OS: {platform.system()} ({platform.release()})\n"
        f"- Python: {sys.version.split()[0]}\n"
        f"- Workspace Root: {workspace_dir}\n"
        f"- Active Project: {config.get_active_project() or '(root)'}\n"
        f"- Scoped Path: {config.get_scoped_workspace_dir()}\n\n"
        f"[DIRECTORY TREE]\n"
        f"{tree_str if tree_str else '(Empty)'}\n"
    )


def build_transport_security(
    public_url: str = "",
    allowed_hosts_env: str = "",
    allow_any_host: bool = False,
) -> TransportSecuritySettings:
    if allow_any_host or allowed_hosts_env.strip() == "*":
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)

    hosts = {"127.0.0.1:*", "localhost:*", "[::1]:*", "127.0.0.1", "localhost"}
    origins = {
        "http://127.0.0.1:*",
        "http://localhost:*",
        "http://[::1]:*",
        *config.ALLOWED_ORIGINS,
    }

    if public_url:
        parsed = urlparse(public_url)
        if parsed.netloc:
            hosts.add(parsed.netloc)
            if parsed.scheme and parsed.hostname:
                origins.add(f"{parsed.scheme}://{parsed.netloc}")

    if allowed_hosts_env:
        for item in allowed_hosts_env.split(","):
            h = item.strip()
            if h:
                hosts.add(h)

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=sorted(hosts),
        allowed_origins=sorted(origins),
    )


def create_mcp_server(
    *,
    auth_mode: str = "bearer",
    auth_token: str = "",
    public_url: str = "",
    host: str = "127.0.0.1",
    port: int = 8001,
    mcp_path: str = "/mcp",
    oauth_state_file: Optional[Path] = None,
    oauth_client_id: str = "",
    oauth_client_secret: str = "",
    oauth_redirect_uris: Optional[list[str]] = None,
    enable_image_preview_urls: bool = True,
) -> tuple[MCPServer, Optional[SingleOwnerOAuthProvider]]:
    _ensure_handlers_registered()

    oauth_provider: Optional[SingleOwnerOAuthProvider] = None
    auth_settings = None
    base_url = (public_url or f"http://{host}:{port}").rstrip("/")
    image_store = EphemeralImageStore() if enable_image_preview_urls else None
    preview_base_url = base_url if enable_image_preview_urls else ""

    if auth_mode == "oauth":
        norm_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"
        resource_url = f"{base_url}{norm_path}"
        oauth_provider = SingleOwnerOAuthProvider(
            passphrase=auth_token,
            issuer_url=base_url,
            resource_server_url=resource_url,
            state_file=oauth_state_file,
            static_client_id=oauth_client_id,
            static_client_secret=oauth_client_secret,
            static_redirect_uris=oauth_redirect_uris,
        )
        auth_settings = oauth_provider.build_auth_settings()

    mcp = MCPServer(
        name="llm-local-bridge",
        title="LLM Local Bridge",
        description="Sandboxed bash, workspace files, code search, and Git/GitHub tools for Gemini Web.",
        instructions=_SERVER_INSTRUCTIONS,
        version="1.0.0",
        auth_server_provider=oauth_provider,
        auth=auth_settings,
    )

    # Register all existing bridge tools (+ git_fetch)
    specs = _iter_tool_specs()
    for spec in specs:
        fn = _make_tool_callable(
            spec,
            image_store=image_store,
            preview_base_url=preview_base_url,
        )
        mcp.add_tool(
            fn,
            name=spec["name"],
            description=spec.get("description", ""),
            annotations=_build_annotations(spec["name"]),
            structured_output=False,
        )

    # Ephemeral signed preview route for local images (no disk writes, 15-min TTL)
    if image_store is not None:
        @mcp.custom_route("/img/{img_key}", methods=["GET", "HEAD"])
        async def _serve_ephemeral_image(request: Request) -> Response:
            img_key = request.path_params.get("img_key", "")
            entry = image_store.get(img_key)
            if entry is None:
                return JSONResponse(
                    {"error": "not_found", "message": "Image preview expired or not found."},
                    status_code=404,
                )
            data, mime_type = entry
            headers = {
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
                "X-Robots-Tag": "noindex, nofollow",
                "Content-Length": str(len(data)),
            }
            if request.method == "HEAD":
                return Response(status_code=200, media_type=mime_type, headers=headers)
            return Response(content=data, status_code=200, media_type=mime_type, headers=headers)

    # Read-only workspace context resource
    @mcp.resource(
        "bridge://workspace/context",
        name="workspace_context",
        title="Workspace Context",
        description="Read-only snapshot of the current workspace structure and active project.",
        mime_type="text/plain",
    )
    def workspace_context_resource() -> str:
        return _read_only_workspace_context()

    # Public health endpoint
    @mcp.custom_route("/health", methods=["GET"])
    async def health_check(_request: Request) -> Response:
        import colab_bridge
        import notifier

        docker_status = await asyncio.to_thread(_check_docker_status)
        colab_status = colab_bridge.get_colab_availability()
        notif_status = notifier.get_notifier_status()
        return JSONResponse(
            {
                "status": "ok",
                "server": "llm-local-bridge-mcp",
                "auth_mode": auth_mode,
                "tool_count": len(specs),
                "docker": docker_status,
                "colab": colab_status,
                "notifier": {
                    "tampermonkey_online": notif_status["tampermonkey_online"],
                    "connected_clients": notif_status["connected_clients"],
                    "pending_count": notif_status["pending_count"],
                    "desktop_fallback_enabled": notif_status["desktop_fallback_enabled"],
                },
                "runtime": {
                    "git_sha": os.getenv("MCP_GIT_SHA", ""),
                    "git_dirty": os.getenv("MCP_GIT_DIRTY", "") == "1",
                    "started_at": os.getenv("MCP_STARTED_AT", ""),
                    "reload_reason": os.getenv("MCP_RELOAD_REASON", "direct"),
                },
            }
        )

    # Authenticated async-job notification endpoints (Tampermonkey auto-type + local fallback)
    def _verify_notify_auth(request: Request) -> Optional[Response]:
        if auth_mode == "none":
            return None
        expected_tokens = [t for t in (os.getenv("MCP_NOTIFY_TOKEN", "").strip(), auth_token.strip()) if t]
        if not expected_tokens:
            return JSONResponse({"error": "notify_auth_unconfigured"}, status_code=403)
        auth_header = request.headers.get("authorization", "")
        candidate = ""
        if auth_header.lower().startswith("bearer "):
            candidate = auth_header[7:].strip()
        if not candidate:
            candidate = request.headers.get("x-api-key", "").strip()
        if not candidate or not any(
            hmac.compare_digest(candidate.encode("utf-8"), exp.encode("utf-8"))
            for exp in expected_tokens
        ):
            return JSONResponse({"error": "unauthorized", "message": "Invalid Bearer token"}, status_code=401)
        return None

    @mcp.custom_route("/events/poll", methods=["GET"])
    async def _events_poll(request: Request) -> Response:
        import notifier

        err_resp = _verify_notify_auth(request)
        if err_resp is not None:
            return err_resp
        qp = request.query_params
        payload = notifier.poll_events(
            client_id=qp.get("client_id", ""),
            visible=qp.get("visible", "0").lower() in ("1", "true", "yes"),
            has_conv=qp.get("has_conv", "0").lower() in ("1", "true", "yes"),
            auto_send=qp.get("auto_send", "1").lower() in ("1", "true", "yes"),
            url=qp.get("url", ""),
        )
        return JSONResponse(payload)

    @mcp.custom_route("/events/ack", methods=["POST"])
    async def _events_ack(request: Request) -> Response:
        import notifier

        err_resp = _verify_notify_auth(request)
        if err_resp is not None:
            return err_resp
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        res = notifier.ack_event(
            event_id=str(body.get("event_id", "")),
            delivered=bool(body.get("delivered", False)),
            reason=str(body.get("reason", "")),
            client_id=str(body.get("client_id", "")),
            release_lease=bool(body.get("release_lease", False)),
        )
        status_code = 404 if res.get("status") == "not_found" else (400 if res.get("status") == "error" else 200)
        return JSONResponse(res, status_code=status_code)

    @mcp.custom_route("/events/status", methods=["GET"])
    async def _events_status(request: Request) -> Response:
        import notifier

        err_resp = _verify_notify_auth(request)
        if err_resp is not None:
            return err_resp
        return JSONResponse(notifier.get_notifier_status())

    @mcp.custom_route("/events/test", methods=["POST"])
    async def _events_test(request: Request) -> Response:
        import notifier

        err_resp = _verify_notify_auth(request)
        if err_resp is not None:
            return err_resp
        ev = notifier.emit_job_event(
            source="test",
            job_id=f"test_{int(time.time()) % 100000}",
            job_name="notification-self-test",
            tool="notifier",
            status="COMPLETED",
            exit_code=0,
            elapsed_seconds=0.1,
            summary_log="Tampermonkey 自動打字 + Windows Toast fallback 測試成功。",
        )
        return JSONResponse({"status": "ok", "event": ev})

    # OAuth login / consent routes and root protected-resource metadata fallback
    if oauth_provider is not None:
        mcp.custom_route("/oauth/login", methods=["GET"])(
            oauth_provider.handle_login_get
        )
        mcp.custom_route("/oauth/login", methods=["POST"])(
            oauth_provider.handle_login_post
        )
        base_url = (public_url or f"http://{host}:{port}").rstrip("/")
        norm_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"
        resource_meta_payload = {
            "resource": f"{base_url}{norm_path}",
            "authorization_servers": [f"{base_url}/"],
            "bearer_methods_supported": ["header"],
        }

        @mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
        async def _root_protected_resource_meta(_request: Request) -> Response:
            return JSONResponse(
                resource_meta_payload,
                headers={"Cache-Control": "public, max-age=3600"},
            )

    return mcp, oauth_provider


def create_http_app(
    *,
    transport: str = "streamable-http",
    auth_mode: str = "bearer",
    auth_token: str = "",
    public_url: str = "",
    host: str = "127.0.0.1",
    port: int = 8001,
    mcp_path: str = "/mcp",
    allowed_hosts: str = "",
    allow_any_host: bool = False,
    stateless_http: bool = False,
    json_response: bool = False,
    oauth_state_file: Optional[Path] = None,
    oauth_client_id: str = "",
    oauth_client_secret: str = "",
    oauth_redirect_uris: Optional[list[str]] = None,
):
    mcp, _provider = create_mcp_server(
        auth_mode=auth_mode,
        auth_token=auth_token,
        public_url=public_url,
        host=host,
        port=port,
        mcp_path=mcp_path,
        oauth_state_file=oauth_state_file,
        oauth_client_id=oauth_client_id,
        oauth_client_secret=oauth_client_secret,
        oauth_redirect_uris=oauth_redirect_uris,
    )

    transport_security = build_transport_security(
        public_url=public_url,
        allowed_hosts_env=allowed_hosts,
        allow_any_host=allow_any_host,
    )

    if transport == "sse":
        app = mcp.sse_app(
            mount_path="/",
            transport_security=transport_security,
            host=host,
        )
    else:
        app = mcp.streamable_http_app(
            streamable_http_path=mcp_path,
            json_response=json_response,
            stateless_http=stateless_http,
            transport_security=transport_security,
            host=host,
        )

    # In bearer mode, protect MCP routes while leaving /health, /img/<token>,
    # and /events/* (which validates MCP_NOTIFY_TOKEN / auth_token itself) accessible
    if auth_mode == "bearer":
        app.add_middleware(
            BearerTokenMiddleware,
            expected_token=auth_token,
            public_paths={"/health"},
            public_prefixes=("/img/", "/events/"),
        )

    # CORS middleware for web clients / Gemini DevMode
    cors_origins = list(config.ALLOWED_ORIGINS)
    extra_cors = os.getenv("MCP_CORS_ORIGINS", "")
    if extra_cors:
        cors_origins.extend(
            o.strip() for o in extra_cors.split(",") if o.strip()
        )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id", "WWW-Authenticate"],
    )

    return app


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    default_auth_mode = os.getenv("MCP_AUTH_MODE", "bearer").strip().lower()
    default_port = int(os.getenv("MCP_PORT", "8001"))
    default_path = os.getenv("MCP_PATH", "/mcp").strip() or "/mcp"
    default_public_url = os.getenv("MCP_PUBLIC_URL", "").strip()
    default_allowed_hosts = os.getenv("MCP_ALLOWED_HOSTS", "").strip()
    default_state_file = os.getenv(
        "MCP_OAUTH_STATE_FILE",
        str(Path(__file__).resolve().parent / ".mcp_oauth_state.json"),
    )

    parser = argparse.ArgumentParser(
        description="Run LLM Local Bridge as an MCP Server (for Gemini Web Connector or local clients)."
    )
    parser.add_argument(
        "--transport",
        choices=["streamable-http", "sse", "stdio"],
        default=os.getenv("MCP_TRANSPORT", "streamable-http"),
        help="MCP transport protocol (default: streamable-http for Gemini Web).",
    )
    parser.add_argument(
        "--host",
        default=os.getenv("MCP_HOST", "127.0.0.1"),
        help="Bind host for HTTP transports (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help=f"Bind port for HTTP transports (default: {default_port}).",
    )
    parser.add_argument(
        "--path",
        default=default_path,
        help="Streamable HTTP endpoint path (default: /mcp).",
    )
    parser.add_argument(
        "--auth-mode",
        choices=["bearer", "oauth", "none"],
        default=default_auth_mode,
        help="Authentication mode for HTTP transports (default: bearer).",
    )
    parser.add_argument(
        "--public-url",
        default=default_public_url,
        help="Public HTTPS base URL (e.g. https://bridge.example.com) required for remote OAuth/Host validation.",
    )
    parser.add_argument(
        "--allowed-hosts",
        default=default_allowed_hosts,
        help="Comma-separated extra Host headers allowed (or '*' to disable DNS rebinding check).",
    )
    parser.add_argument(
        "--allow-any-host",
        action="store_true",
        help="Disable DNS rebinding Host validation (useful behind dynamic tunnels like quick trycloudflare).",
    )
    parser.add_argument(
        "--stateless",
        action="store_true",
        help="Run Streamable HTTP in stateless mode (now the default; kept for backwards compatibility).",
    )
    parser.add_argument(
        "--stateful",
        action="store_true",
        help="Use in-memory stateful Streamable HTTP sessions (not recommended behind restarts).",
    )
    parser.add_argument(
        "--json-response",
        action="store_true",
        help="Return JSON responses instead of SSE streams on Streamable HTTP.",
    )
    parser.add_argument(
        "--oauth-state-file",
        default=default_state_file,
        help="Path to persist OAuth clients & hashed tokens (default: .mcp_oauth_state.json).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> None:
    args = parse_args(argv)
    auth_token = os.getenv("MCP_AUTH_TOKEN") or config.SESSION_TOKEN

    if args.transport == "stdio":
        mcp, _ = create_mcp_server(auth_mode="none", enable_image_preview_urls=False)
        mcp.run(transport="stdio")
        return

    if args.auth_mode in {"bearer", "oauth"} and not auth_token:
        print(
            "[MCP] ERROR: auth_mode requires MCP_AUTH_TOKEN or SESSION_TOKEN.",
            file=sys.stderr,
        )
        sys.exit(1)

    if args.auth_mode == "none" and (
        args.host not in {"127.0.0.1", "localhost", "::1"} or args.public_url
    ):
        print(
            "[MCP] WARNING: Running with --auth-mode none on a non-loopback or public URL "
            "exposes shell/file/Git tools without authentication!",
            file=sys.stderr,
        )

    redirect_uris_env = os.getenv("MCP_OAUTH_REDIRECT_URIS", "").strip()
    redirect_uris = (
        [u.strip() for u in redirect_uris_env.split(",") if u.strip()]
        if redirect_uris_env
        else None
    )

    stateless_http = not args.stateful
    state_path = Path(args.oauth_state_file) if args.oauth_state_file else None
    app = create_http_app(
        transport=args.transport,
        auth_mode=args.auth_mode,
        auth_token=auth_token,
        public_url=args.public_url,
        host=args.host,
        port=args.port,
        mcp_path=args.path,
        allowed_hosts=args.allowed_hosts,
        allow_any_host=args.allow_any_host,
        stateless_http=stateless_http,
        json_response=args.json_response,
        oauth_state_file=state_path,
        oauth_client_id=os.getenv("MCP_OAUTH_CLIENT_ID", "").strip(),
        oauth_client_secret=os.getenv("MCP_OAUTH_CLIENT_SECRET", "").strip(),
        oauth_redirect_uris=redirect_uris,
    )

    display_base = (args.public_url or f"http://{args.host}:{args.port}").rstrip("/")
    norm_path = args.path if args.path.startswith("/") else f"/{args.path}"
    docker_check = _check_docker_status()

    print(f"[MCP] LLM Local Bridge MCP Server starting ({args.transport})")
    print(f"[MCP] Local bind : http://{args.host}:{args.port}{norm_path}")
    print(f"[MCP] Public URL : {display_base}{norm_path}")
    print(f"[MCP] Health     : {display_base}/health")
    print(f"[MCP] Auth mode  : {args.auth_mode}")
    print(f"[MCP] Session    : {'stateless' if stateless_http else 'stateful'}")
    if args.auth_mode == "oauth":
        print(
            f"[MCP] OAuth meta : {display_base}/.well-known/oauth-authorization-server"
        )
        print(
            "[MCP] OAuth passphrase source: MCP_AUTH_TOKEN (fallback: SESSION_TOKEN)"
        )
    elif args.auth_mode == "bearer":
        print("[MCP] Bearer auth enabled (source: MCP_AUTH_TOKEN / SESSION_TOKEN)")
    print(
        f"[MCP] Docker     : {'OK' if docker_check['available'] else 'WARNING - ' + docker_check['message']}"
    )
    print(f"[MCP] Workspace  : {config.WORKSPACE_DIR}")
    print(f"[MCP] Tools      : {len(_iter_tool_specs())} registered")

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
