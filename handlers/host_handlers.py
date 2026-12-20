from typing import Any, Dict

import host_tools
from tools import register_tool


def register_host_handlers():
    @register_tool("list_host_tools")
    async def _handle_list_host_tools(params: Dict[str, Any]):
        return host_tools.list_host_tools()

    @register_tool("run_host_tool")
    async def _handle_run_host_tool(params: Dict[str, Any]):
        tool = params.get("tool", "")
        args = params.get("args") or []
        cwd = params.get("cwd", "")
        timeout = params.get("timeout")
        return await host_tools.run_host_tool(
            tool=tool,
            args=args,
            cwd=cwd,
            timeout=timeout,
        )

    @register_tool("run_host_tool_async")
    async def _handle_run_host_tool_async(params: Dict[str, Any]):
        tool = params.get("tool", "")
        args = params.get("args") or []
        cwd = params.get("cwd", "")
        timeout = params.get("timeout")
        job_name = params.get("job_name")
        return host_tools.start_async_host_tool(
            tool=tool,
            args=args,
            cwd=cwd,
            timeout=timeout,
            job_name=job_name,
        )
