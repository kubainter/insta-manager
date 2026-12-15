import asyncio
import os
import sys
import uvicorn

# On Windows the default SelectorEventLoop does NOT support subprocess pipes —
# asyncio.create_subprocess_exec raises NotImplementedError, which silently
# breaks all MCP stdio calls (Agy / BoteX health probes and copy generation).
# ProactorEventLoop is required for subprocess support on Windows.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())


if __name__ == "__main__":
    # Guardrail against infinite reload loops on Windows when saving DB or generated images
    reload_excludes = [
        "publisher.db*",
        "*.db",
        "*.db-journal",
        "*.db-wal",
        "exports/*",
        "assets/covers/*",
        "assets/uploads/*",
        "__pycache__/*",
        "*.log",
    ]

    app_host = os.getenv("APP_HOST", "127.0.0.1")
    app_port = int(os.getenv("APP_PORT", "8000"))

    print(f"Starting Insta Manager server on http://{app_host}:{app_port} ...")
    uvicorn.run(
        "main:app",
        host=app_host,
        port=app_port,
        reload=True,
        reload_excludes=reload_excludes,
    )
