"""
Minimal MCP stdio client — lets the backend call local agent MCP servers
(Agy / BoteX) exactly the same way the IDE agent does, without pulling in
the full `mcp` SDK dependency.

Protocol: newline-delimited JSON-RPC 2.0 over stdin/stdout.
Handshake: initialize -> notifications/initialized -> tools/call.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2024-11-05"


class MCPAgentError(Exception):
    """Raised when an MCP agent server cannot be reached or a tool call fails."""
    pass


async def call_tool(
    command: str,
    args: List[str],
    tool_name: str,
    arguments: Dict[str, Any],
    timeout_s: float,
    env: Optional[Dict[str, str]] = None,
) -> str:
    """
    Spawns an MCP stdio server, performs the handshake, calls `tool_name`,
    and returns the textual result. The server process is always killed
    afterwards — one-shot sessions keep this stateless.
    
    This implementation uses standard synchronous subprocess wrapped in a thread
    to bypass the Uvicorn Windows SelectorEventLoop limitations which break 
    asyncio.create_subprocess_exec.
    """
    import subprocess
    import threading
    import time

    def _sync_call() -> str:
        proc = None
        try:
            proc = subprocess.Popen(
                [command] + args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=False,  # operate on bytes to handle newlines correctly
            )
            
            # Drain stderr in background
            def drain_stderr():
                while proc.stderr and proc.stderr.read(4096):
                    pass
            threading.Thread(target=drain_stderr, daemon=True).start()

            next_id = 0

            def rpc(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
                nonlocal next_id
                next_id += 1
                req_id = next_id
                payload = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n"
                
                # Check timeout before reading
                if time.time() > deadline:
                    raise TimeoutError()
                
                proc.stdin.write(payload.encode("utf-8"))
                proc.stdin.flush()
                
                while True:
                    if time.time() > deadline:
                        raise TimeoutError()
                    
                    line = proc.stdout.readline()
                    if not line:
                        raise MCPAgentError(f"MCP server closed stdout during '{method}'")
                    try:
                        msg = json.loads(line.decode("utf-8"))
                    except json.JSONDecodeError:
                        continue
                    
                    if msg.get("id") != req_id:
                        continue
                    if "error" in msg:
                        raise MCPAgentError(f"MCP error in '{method}': {msg['error']}")
                    return msg.get("result") or {}

            deadline = time.time() + timeout_s

            rpc(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "insta-manager", "version": "1.0"},
                },
            )
            
            proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            proc.stdin.flush()

            result = rpc("tools/call", {"name": tool_name, "arguments": arguments})

            structured = result.get("structuredContent") or {}
            if isinstance(structured.get("result"), str):
                return structured["result"]
            parts = [
                c.get("text", "")
                for c in result.get("content", [])
                if isinstance(c, dict) and c.get("type") == "text"
            ]
            return "\n".join(p for p in parts if p)
            
        except FileNotFoundError as e:
            raise MCPAgentError(f"MCP server command not found: {command} ({e})")
        finally:
            if proc is not None:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass

    try:
        # Wrap the whole synchronous workflow in to_thread, adding asyncio.timeout
        # around the thread join just in case the thread hangs completely.
        async with asyncio.timeout(timeout_s + 5.0):
            return await asyncio.to_thread(_sync_call)
    except TimeoutError as e:
        raise MCPAgentError(f"MCP '{tool_name}' timed out after {timeout_s}s") from e
