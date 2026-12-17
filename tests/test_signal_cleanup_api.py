"""SIGTERM cleanup must stop the local API even when there is no device list (no server to stop it)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from cync_lan import utils
from cync_lan.structs import GlobalObject

g = GlobalObject()


async def test_cleanup_closes_the_api_without_a_server(monkeypatch):
    api = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr(g, "ncync_server", None)
    monkeypatch.setattr(g, "export_server", None)
    monkeypatch.setattr(g, "cloud_api", None)
    monkeypatch.setattr(g, "mqtt_client", None)
    monkeypatch.setattr(g, "cync_lan", SimpleNamespace(api=api))
    monkeypatch.setattr(g, "tasks", [])
    await utils._async_signal_cleanup()
    api.aclose.assert_awaited_once()
