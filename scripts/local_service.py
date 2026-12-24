"""Serve a test application on a pre-bound loopback port until the caller is done."""

import asyncio
import socket
from contextlib import asynccontextmanager

import httpx
import uvicorn


@asynccontextmanager
async def loopback_service(app, port: int = 0):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
        address = f"127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="error", ws="websockets-sansio", proxy_headers=False,
            access_log=False, timeout_graceful_shutdown=10,
        ))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(20):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Local gateway did not start")
                    await asyncio.sleep(0.01)
            async with httpx.AsyncClient(base_url=f"http://{address}/api/admin/", trust_env=False,
                                         timeout=10) as api:
                yield f"ws://{address}/ws/device", api, task
        finally:
            server.should_exit = True
            await task
