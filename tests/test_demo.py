"""Exercise the same entry points a reviewer runs, with no test server shortcuts."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import Settings
from app.main import create_app
from scripts.demo import MAIN, enroll
from scripts.local_service import loopback_service

ROOT = Path(__file__).resolve().parents[1]


def test_clean_run_ignores_environment_and_removes_data(tmp_path):
    cwd = tmp_path / "project"
    scratch = tmp_path / "scratch"
    cwd.mkdir()
    scratch.mkdir()
    # Invalid settings would stop the normal app at import. Never touch either path.
    ignored = cwd / ".env"
    ignored.write_text("TOY_DEVICE_TOKENS=bad-json\nMOCK_MODE=false\n")
    env = {**os.environ, "PYTHONPATH": str(ROOT), "MOCK_MODE": "false",
           "WEBHOOK_URL": "invalid-url", "VOICE_PIPELINE_MODE": "cloud_cascade",
           "DATABASE_URL": "invalid-db", "DASHSCOPE_API_HOST": "invalid",
           "TOY_ADMIN_PASSWORD": "partial", "HIGHLIGHT_DIR": str(cwd / "private"),
           "TMP": str(scratch), "TEMP": str(scratch), "TMPDIR": str(scratch)}
    done = subprocess.run([sys.executable, "-X", "utf8", "-m", "scripts.demo", "--check",
                           "--clients", "4", "--json"], cwd=cwd, env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=80)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {
        "mode": "mock", "status": "passed", "concurrent_devices_verified": 4, "demo_pairs": 4,
        "interrupted": True, "hot_update": True, "followed_up": True, "review_level": 1,
        "clip_seconds": 1.8, "range_status": 206, "privacy_alert": True, "remaining_connections": 0,
    }
    assert list(cwd.iterdir()) == [ignored]
    assert not list(scratch.glob("english-demo-*"))


@pytest.mark.parametrize("options", [["--clients", "17"], ["--json", "--serve"], ["--port", "-1"]])
def test_reject_invalid_demo_modes(options):
    done = subprocess.run([sys.executable, "-m", "scripts.demo", *options], cwd=ROOT,
                          capture_output=True, timeout=10)
    assert done.returncode == 2


@pytest.mark.asyncio
async def test_cli_smoke_over_real_sockets_and_teardown(tmp_path):
    cfg = Settings(_env_file=None, mock_mode=True,
                   database_url=f"sqlite+aiosqlite:///{tmp_path.as_posix()}/smoke.db")
    async with loopback_service(create_app(cfg)) as (url, api, server):
        await enroll(api, MAIN)
        result = await asyncio.to_thread(
            subprocess.run, [sys.executable, "scripts/mock_toy_cli.py", "--smoke", "--url", url],
            cwd=ROOT, capture_output=True, timeout=30,
        )
        assert result.returncode == 0 and b"Smoke passed" in result.stdout, result.stderr
        async with asyncio.timeout(5):
            while True:
                data = (await api.get("devices/" + MAIN)).raise_for_status().json()
                if not data["online"] and data["memories"] and len(data["recent_turns"]) == 4:
                    break
                await asyncio.sleep(0.05)
        assert (await api.get("experience")).json()["pairs"] == 2
    assert server.done() and server.exception() is None
