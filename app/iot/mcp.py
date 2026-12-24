"""Optional per-connection xiaozhi JSON-RPC client. Discovery never blocks speech."""

from collections.abc import Awaitable, Callable
from itertools import count


class DeviceTools:
    def __init__(self, send: Callable[[dict], Awaitable[None]]):
        self.send = send
        self.names: set[str] = set()
        self._ids = count(1)
        self._pending: tuple[int, str] | None = None
        self._cursors: set[str] = set()

    async def _request(self, method: str, params: dict) -> None:
        request_id = next(self._ids)
        if method != "tools/call":
            self._pending = (request_id, method)
        await self.send({"type": "mcp", "payload": {
            "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
        }})

    async def initialize(self) -> None:
        await self._request("initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "kids-english-agent", "version": "1.0"},
        })

    async def receive(self, payload: object) -> None:
        if (not self._pending or not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0"
                or type(payload.get("id")) is not int or payload["id"] != self._pending[0]):
            return
        _, method = self._pending
        self._pending = None
        result = payload.get("result")
        if "error" in payload or not isinstance(result, dict):
            return
        if method == "initialize":
            await self._request("tools/list", {})
            return
        tools = result.get("tools")
        if not isinstance(tools, list):
            return
        for tool in tools:
            if isinstance(tool, dict) and isinstance(tool.get("name"), str) and len(tool["name"]) <= 128:
                self.names.add(tool["name"])
        cursor = result.get("nextCursor")
        if (isinstance(cursor, str) and 0 < len(cursor) <= 256 and cursor not in self._cursors
                and len(self._cursors) < 32):
            self._cursors.add(cursor)
            await self._request("tools/list", {"cursor": cursor})

    async def celebrate(self) -> None:
        if "self.led.set_mood" in self.names:
            await self._request("tools/call", {
                "name": "self.led.set_mood", "arguments": {"mood": "warm_happy", "duration_ms": 3000},
            })
