import re
from typing import Dict, Any
from tools import register_tool, TOOL_CATALOG, SUPPORTED_TOOLS
import sandbox
import file_manager
import executor
import memory_manager
import job_manager

_HOST_TOOL_REDIRECT_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:python(?:3)?\s+)?(?:[\"']?[^\s;&|\"']*[\\/])?(gflow(?:-cli)?|flow|youtube-uploader|youtube-upload|ytu|ffmpeg|ffprobe|qa[-_]vision)(?:\.exe|\.py)?(?=\s|$|[;&|])",
    re.IGNORECASE,
)

def _detect_host_tool_in_command(cmd: str) -> str:
    match = _HOST_TOOL_REDIRECT_RE.search(cmd)
    return match.group(1).lower() if match else ""

def register_core_handlers():
    @register_tool("execute_command")
    async def _handle_execute_command(params: Dict[str, Any]):
        cmd = params.get("command", "").strip()
        if cmd.startswith("git ") or cmd == "git":
            return {
                "status": "error",
                "output": "[Bridge 格式防護] 禁止透過 execute_command 執行 git 指令。請改用專屬的 git 工具 (如 git_status, git_diff, git_log, git_blame, git_branch, git_clean, git_pull, git_push, git_clone) 以確保工作區安全性。",
                "exit_code": -1
            }
        host_tool_hit = _detect_host_tool_in_command(cmd)
        if host_tool_hit:
            return {
                "status": "error",
                "output": (
                    f"[Bridge 主機工具導向] '{host_tool_hit}' 是 Windows 主機工具，不存在於斷網的 Docker Linux 沙盒中。"
                    f"請改用 run_host_tool(tool='{host_tool_hit}', args=[...]) 直接於 Windows 主機執行"
                    f"（或先呼叫 list_host_tools 查看可用工具）。"
                    f"若你目前看不到 list_host_tools / run_host_tool，代表用戶端快取了舊版 31 工具清單，請在 Gemini Web 重新連結或重新整理 MCP Connector 並開新對話以載入最新 33 個工具。"
                ),
                "exit_code": -1
            }
        timeout = params.get("timeout", 30)
        return await sandbox.run_shell_command(cmd, timeout=timeout)

    @register_tool("run_script")
    async def _handle_run_script(params: Dict[str, Any]):
        code = params.get("code", "")
        language = params.get("language", "python")
        timeout = params.get("timeout", 30)
        return await sandbox.run_transient_script(code=code, language=language, timeout=timeout)

    @register_tool("file_write")
    async def _handle_file_write(params: Dict[str, Any]):
        path = params.get("path", "")
        content = params.get("content", "")
        return file_manager.write_workspace_file(path, content)

    @register_tool("file_replace")
    async def _handle_file_replace(params: Dict[str, Any]):
        path = params.get("path", "")
        target = params.get("target", "")
        replacement = params.get("replacement", "")
        return file_manager.replace_file_content(path, target, replacement)

    @register_tool("patch_and_test")
    async def _handle_patch_and_test(params: Dict[str, Any]):
        path = params.get("path", "")
        target = params.get("target", "")
        replacement = params.get("replacement", "")
        test_cmd = params.get("test_command", "")
        timeout = params.get("timeout", 30)
        auto_rollback = params.get("auto_rollback", False)
        return await executor.patch_and_test_file(path, target, replacement, test_cmd, timeout=timeout, auto_rollback=auto_rollback)

    @register_tool("file_read")
    async def _handle_file_read(params: Dict[str, Any]):
        path = params.get("path", "")
        start_line = params.get("start_line")
        end_line = params.get("end_line")
        return file_manager.read_workspace_file(path, start_line=start_line, end_line=end_line)

    @register_tool("read_image")
    async def _handle_read_image(params: Dict[str, Any]):
        path = params.get("path", "")
        max_dimension = params.get("max_dimension", 1600)
        quality = params.get("quality", 85)
        return file_manager.read_workspace_image(
            path,
            max_dimension=max_dimension,
            quality=quality,
        )

    @register_tool("set_active_project")
    async def _handle_set_active_project(params: Dict[str, Any]):
        from config import set_active_project, get_scoped_workspace_dir
        project_path = params.get("project_path", "")
        res = set_active_project(project_path)
        if res.get("status") == "success":
            memory_manager.schedule_background_snapshot()
            return {
                "status": "success",
                "output": f"{res.get('message')}\n當前工作邊界: {res.get('current_scope')}",
                "active_project": res.get("active_project"),
                "current_scope": res.get("current_scope"),
                "exit_code": 0
            }
        else:
            return {
                "status": "error",
                "output": f"[Bridge] 設定專案目錄失敗: {res.get('message')}",
                "exit_code": -1
            }

    @register_tool("get_workspace_state")
    async def _handle_get_workspace_state(params: Dict[str, Any]):
        from config import get_active_project, get_scoped_workspace_dir, WORKSPACE_DIR
        import shutil, subprocess
        active = get_active_project()
        scoped_dir = get_scoped_workspace_dir()
        git_bin = shutil.which("git")
        branch = "none"
        is_dirty = False
        if git_bin and (scoped_dir / ".git").exists():
            try:
                b_res = subprocess.run([git_bin, "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(scoped_dir), capture_output=True, text=True, timeout=5)
                if b_res.returncode == 0:
                    branch = b_res.stdout.strip()
                s_res = subprocess.run([git_bin, "status", "--porcelain"], cwd=str(scoped_dir), capture_output=True, text=True, timeout=5)
                if s_res.returncode == 0 and s_res.stdout.strip():
                    is_dirty = True
            except Exception:
                pass
        return {
            "status": "success",
            "active_project": active,
            "scoped_path": str(scoped_dir),
            "workspace_root": str(WORKSPACE_DIR),
            "git_branch": branch,
            "git_dirty": is_dirty,
            "output": f"專案狀態: active_project='{active}' (路徑: {scoped_dir}), Git 分支='{branch}', Dirty={is_dirty}",
            "exit_code": 0
        }

    @register_tool("capture_memory")
    async def _handle_capture_memory(params: Dict[str, Any]):
        snapshot = await memory_manager.async_capture_snapshot()
        return {"status": "success", "output": "專案架構快照已更新", "snapshot": snapshot}

    @register_tool("list_tool")
    async def _handle_list_tool(params: Dict[str, Any]):
        category = params.get("category", "").strip().lower()
        if category:
            matched_tools = TOOL_CATALOG.get(category, [])
            return {
                "status": "success",
                "category": category,
                "total_tools": len(matched_tools),
                "tools": matched_tools,
                "exit_code": 0
            }
        return {
            "status": "success",
            "total_tools": len(SUPPORTED_TOOLS),
            "tools": TOOL_CATALOG,
            "exit_code": 0
        }

    @register_tool("execute_async")
    async def _handle_execute_async(params: Dict[str, Any]):
        cmd = params.get("command", "").strip()
        job_name = params.get("job_name")
        log_file = params.get("log_file")
        timeout = params.get("timeout")
        notify = params.get("notify_on_complete", True)
        return job_manager.start_async_job(
            command=cmd,
            job_name=job_name,
            log_file=log_file,
            notify_on_complete=notify,
            timeout=timeout
        )

    @register_tool("poll_job_status")
    async def _handle_poll_job_status(params: Dict[str, Any]):
        job_id = str(params.get("job_id", ""))
        if job_id.startswith("host_"):
            import host_tools
            return host_tools.poll_host_job(job_id)
        if job_id.startswith("colab_"):
            import colab_bridge
            return colab_bridge.poll_colab_job(job_id)
        return job_manager.poll_job(job_id)

    @register_tool("kill_job")
    async def _handle_kill_job(params: Dict[str, Any]):
        job_id = str(params.get("job_id", ""))
        if job_id.startswith("host_"):
            import host_tools
            return host_tools.stop_host_job(job_id)
        if job_id.startswith("colab_"):
            import asyncio
            import colab_bridge
            return await asyncio.to_thread(colab_bridge.stop_colab_job, job_id)
        return job_manager.stop_async_job(job_id)

    @register_tool("list_jobs")
    async def _handle_list_jobs(params: Dict[str, Any]):
        import colab_bridge
        import host_tools
        limit = int(params.get("limit", 10))
        res = job_manager.list_async_jobs(limit=limit)
        host_jobs = host_tools.list_host_jobs(limit=limit)
        colab_jobs = colab_bridge.list_colab_jobs(limit=limit)
        if host_jobs or colab_jobs:
            res = dict(res)
            lines = [str(res.get("output", ""))]
            if host_jobs:
                lines.append(f"\nWindows 主機背景任務 ({len(host_jobs)} 項):")
                for s in host_jobs:
                    lines.append(
                        f"- [{s['status']}] ID: {s['job_id']} | 工具: {s['host_tool']} | 名稱: {s['job_name']} | 耗時: {s['elapsed_time']} | 啟動時間: {s['started_at']}"
                    )
                res["host_jobs"] = host_jobs
                res["total_jobs"] = int(res.get("total_jobs", 0)) + len(host_jobs)
            if colab_jobs:
                lines.append(f"\nGoogle Colab 背景任務 ({len(colab_jobs)} 項):")
                for s in colab_jobs:
                    lines.append(
                        f"- [{s['status']}] ID: {s['job_id']} | 工具: {s['colab_tool']} | 名稱: {s['job_name']} | 耗時: {s['elapsed_time']} | 啟動時間: {s['started_at']}"
                    )
                res["colab_jobs"] = colab_jobs
                res["total_jobs"] = int(res.get("total_jobs", 0)) + len(colab_jobs)
            res["output"] = "\n".join(lines).strip()
        return res
