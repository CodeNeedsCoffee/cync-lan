"""A device reconnecting while in MITM mode must not leave the old session's tasks running.

The server keeps the session object for a MITM device and calls existing_init(), which replaced self.tasks with an empty
Tasks() without cancelling anything: the old receive / cleanup / watcher / mesh-refresh tasks kept running on the dead
socket, and the live cloud proxy task was forgotten, so is_proxy_good() said "restart" and a second proxy was started.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cync_lan import server as server_mod
from cync_lan.devices.session import CyncTCPSession
from cync_lan.sinks import SinkHub
from cync_lan.structs import GlobalObject

g = GlobalObject()


async def forever():
    await asyncio.Event().wait()


async def test_existing_init_cancels_old_device_tasks_and_keeps_the_proxy(monkeypatch):
    server_mod.nCyncServer._instance = None
    g.ncync_server = server_mod.nCyncServer({}, sinks=SinkHub())
    writer = SimpleNamespace(get_extra_info=lambda name: ("10.0.0.9", 1), close=lambda: None, is_closing=lambda: False)
    s = CyncTCPSession(asyncio.StreamReader(), writer, "10.0.0.9")
    s.mitm_mode = True
    s.cloud_reader, s.cloud_writer = object(), object()  # a live cloud connection
    old = {name: asyncio.create_task(forever()) for name in
           ("receive", "callback_cleanup", "dev_conn_watcher", "mesh_refresh", "proxy_task", "proxy_conn_watcher")}
    for name, task in old.items():
        setattr(s.tasks, name, task)
    start_proxy = AsyncMock()
    monkeypatch.setattr(s, "start_proxy", start_proxy)
    monkeypatch.setattr(s, "stop_proxy", AsyncMock())

    await s.existing_init()
    await asyncio.sleep(0)

    for name in ("receive", "callback_cleanup", "dev_conn_watcher", "mesh_refresh"):
        assert old[name].cancelled(), f"old {name} task still running"
    assert s.tasks.proxy_task is old["proxy_task"] and not old["proxy_task"].done()
    assert s.tasks.proxy_conn_watcher is old["proxy_conn_watcher"]
    start_proxy.assert_not_awaited()  # the live proxy was kept, not restarted
    for t in old.values():
        t.cancel()
    await asyncio.gather(*old.values(), return_exceptions=True)
