"""Give in-process tests the same Host and peer as the loopback demo."""

from fastapi.testclient import TestClient


class LoopbackClient(TestClient):
    def __init__(self, app, **kwargs):
        kwargs.setdefault("client", ("127.0.0.1", 50000))
        kwargs.setdefault("base_url", "http://127.0.0.1")
        super().__init__(app, **kwargs)

    def websocket_connect(self, url, *args, **kwargs):
        # Starlette uses ws://testserver for relative WebSocket paths.
        if url.startswith("/"):
            url = "ws://127.0.0.1" + url
        return super().websocket_connect(url, *args, **kwargs)
