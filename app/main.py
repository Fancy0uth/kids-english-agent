"""FastAPI entry point for the IoT gateway."""

from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.access import AccessPolicy
from app.api.admin import router as admin_router
from app.config import Settings, settings
from app.core.device_registry import DeviceRegistry
from app.core.experience import Experience
from app.core.highlights import purge_expired
from app.db.database import engine, init_db, make_engine
from app.iot.ws_device import ws_device
from app.realtime.base import create_voice_provider

STATIC = Path(__file__).resolve().parent.parent / "static"


def create_app(config: Settings = settings, *, now=datetime.now) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        provider = create_voice_provider(config)
        bind = engine if config is settings else make_engine(config.database_url)
        state = app.state
        state.config = config
        state.now = now
        state.sessions = async_sessionmaker(bind, expire_on_commit=False)
        state.provider = provider
        state.registry = DeviceRegistry()
        state.experience = Experience()
        try:
            await init_db(bind)
            await purge_expired(state.sessions, config, now().date(), startup=True)
            yield
        finally:
            try:
                await state.registry.close_all()
            finally:
                await bind.dispose()

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(AccessPolicy, config=config)
    app.add_api_websocket_route("/ws/device", ws_device)
    app.include_router(admin_router, prefix="/api/admin")
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    async def home():
        return RedirectResponse("/admin")

    @app.get("/admin", include_in_schema=False)
    async def admin():
        return FileResponse(STATIC / "admin.html")

    @app.get("/health")
    async def status():
        return {"status": "ok", "mock_mode": config.mock_mode,
                "online_devices": len(app.state.registry.list_online())}

    return app


app = create_app()
