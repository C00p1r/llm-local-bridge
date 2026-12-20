from typing import Any, Dict

import colab_bridge
from tools import register_tool


def register_colab_handlers():
    for tool_name in sorted(colab_bridge.ALLOWED_COLAB_TOOLS):
        def _make_handler(name: str):
            async def _handler(params: Dict[str, Any]):
                return await colab_bridge.call_colab_tool(name, params)
            return _handler

        register_tool(tool_name)(_make_handler(tool_name))

    @register_tool("colab_run_async")
    async def _handle_colab_run_async(params: Dict[str, Any]):
        return colab_bridge.start_async_colab_tool(
            tool=str(params.get("tool", "")),
            args=params.get("args") or {},
            timeout=params.get("timeout"),
            job_name=params.get("job_name"),
        )
