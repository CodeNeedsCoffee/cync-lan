"""HA integration tests: run with the .venv-ha environment (pytest-homeassistant-custom-component).

    .venv-ha/bin/python -m pytest tests_ha -q -c tests_ha/pytest.ini

They start the REAL cync-lan LocalApi on 127.0.0.1 with fake devices, so the integration is tested against the
actual server, not a mock of it.
"""
import asyncio
from types import SimpleNamespace

import pytest

from cync_lan import api as api_mod
from cync_lan import server as server_mod
from cync_lan.devices.device import CyncDevice
from cync_lan.sinks import SinkHub
from cync_lan.structs import EntityState, GlobalObject

TOKEN = "ha-test-token"
RGB_BULB, WHITE_BULB, PLUG, FAN = 6, 5, 64, 81


@pytest.fixture
def expected_lingering_timers() -> bool:
    """The fake bridge's aiohttp server keeps WebSocket heartbeat timers a moment after a close; they belong to
    the test's server, not to the integration."""
    return True


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def _device(dev_id, dev_type, name):
    d = CyncDevice(dev_id, dev_type=dev_type, name=name, home_id=7,
                   entities={0: EntityState(dev_id=dev_id, sub_id=0, name=name)})
    d._online = True
    return d


class FakeMesh:
    """Stands in for the Cync mesh: ACKs each command (mode 'ack') or stays silent ('silent')."""

    def __init__(self):
        self.mode = "ack"
        self.sent = []

    async def send_command(self, node, op, cmd_, sub_id, payload, m_cb, lp):
        self.sent.append((node.id, sub_id, payload))
        fut = asyncio.get_running_loop().create_future()
        if self.mode == "ack":
            fut.set_result(True)
            if callable(m_cb.callback):
                await m_cb.callback()
        return fut


@pytest.fixture
async def bridge(monkeypatch, socket_enabled):
    g = GlobalObject()
    server_mod.nCyncServer._instance = None
    g.tasks = []
    mesh = FakeMesh()
    monkeypatch.setattr(CyncDevice, "send_command",
                        lambda self, *a: mesh.send_command(self, *a))
    devices = {1: _device(1, RGB_BULB, "Desk Light"), 2: _device(2, WHITE_BULB, "Hall Light"),
               3: _device(3, PLUG, "Coffee Plug"), 4: _device(4, FAN, "Bedroom Fan")}
    hub = SinkHub()
    srv = server_mod.nCyncServer(devices, sinks=hub)
    g.ncync_server = srv
    api = api_mod.LocalApi(srv, TOKEN, host="127.0.0.1", port=0, command_timeout=0.5)
    hub.add_sink(api)
    runner = api_mod.web.AppRunner(api.make_app())
    await runner.setup()
    site = api_mod.web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    yield SimpleNamespace(api=api, hub=hub, mesh=mesh, devices=devices, port=port, runner=runner, site=site)
    await api.stop()
    await runner.cleanup()
    for t in g.tasks:
        t.cancel()
    g.tasks = []
