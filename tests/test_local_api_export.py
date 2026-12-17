"""Device export over the local API (so Home Assistant can run it instead of the export web page)."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from cync_lan import api as api_mod

TOKEN = "tok"


def fake_cloud(logged_in=False, login_ok=True, export_ok=True):
    return SimpleNamespace(
        check_token=AsyncMock(return_value=logged_in),
        request_otp=AsyncMock(return_value=True),
        send_otp=AsyncMock(return_value=login_ok),
        export_config_file=AsyncMock(return_value=export_ok),
    )


@pytest_asyncio.fixture
async def make(monkeypatch):
    monkeypatch.setattr(api_mod, "RESTART_DELAY", 0)
    made = []

    async def _make(cloud, server=None):
        restarted = asyncio.Event()

        async def on_new_config():
            restarted.set()

        api = api_mod.LocalApi(server, TOKEN, cloud=cloud, on_new_config=on_new_config)
        client = TestClient(TestServer(api.make_app()))
        await client.start_server()
        ws = await client.ws_connect("/api/ws")
        await ws.send_json({"type": "auth", "token": TOKEN})
        assert (await ws.receive_json())["type"] == "auth_ok"
        made.append((api, client))
        return SimpleNamespace(api=api, ws=ws, restarted=restarted)

    yield _make
    for api, client in made:
        await api.stop()
        await client.close()


_IDS = iter(range(1, 1_000_000))


async def call(ws, msg):
    req_id = next(_IDS)
    await ws.send_json({**msg, "id": req_id})
    while True:
        reply = await asyncio.wait_for(ws.receive_json(), 2)
        if reply.get("id") == req_id:
            return reply


async def test_no_device_list_yet_snapshot_is_empty_and_says_so(make):
    t = await make(fake_cloud())
    snap = (await call(t.ws, {"type": "get_snapshot"}))["result"]
    assert snap["devices"] == [] and snap["bridge"]["has_config"] is False and snap["bridge"]["can_export"] is True
    err = (await call(t.ws, {"type": "command", "device_id": 1, "action": "turn_on"}))["error"]
    assert err["code"] == "not_found"


async def test_sign_in_with_code_exports_and_restarts(make, caplog):
    caplog.set_level(logging.DEBUG)
    cloud = fake_cloud()
    t = await make(cloud)
    assert (await call(t.ws, {"type": "export_status"}))["result"] == {"logged_in": False, "has_config": False}
    sent = await call(t.ws, {"type": "export_request_code", "email": " me@example.com "})
    assert sent["result"] == {"code_sent": True}
    assert cloud.request_otp.await_args.kwargs == {"email": "me@example.com"}
    done = await call(t.ws, {"type": "export_login", "email": "me@example.com", "password": "pw-s3cret", "code": "123456"})
    assert done["result"] == {"exported": True, "restarting": True}
    assert cloud.send_otp.await_args.args == ("123456",)
    assert cloud.send_otp.await_args.kwargs == {"email": "me@example.com", "password": "pw-s3cret"}
    await asyncio.wait_for(t.restarted.wait(), 2)
    assert "pw-s3cret" not in caplog.text and "123456" not in caplog.text


async def test_re_export_with_the_saved_login(make):
    cloud = fake_cloud(logged_in=True)
    t = await make(cloud)
    assert (await call(t.ws, {"type": "export_run"}))["result"]["exported"] is True
    cloud.send_otp.assert_not_awaited()
    await asyncio.wait_for(t.restarted.wait(), 2)


async def test_re_export_without_a_saved_login_asks_to_sign_in(make):
    t = await make(fake_cloud(logged_in=False))
    assert (await call(t.ws, {"type": "export_run"}))["error"]["code"] == "login_required"
    assert not t.restarted.is_set()


async def test_failures_do_not_restart(make):
    t = await make(fake_cloud(login_ok=False))
    r = await call(t.ws, {"type": "export_login", "email": "a@b.c", "password": "x", "code": "123456"})
    assert r["error"]["code"] == "login_failed"
    t2 = await make(fake_cloud(logged_in=True, export_ok=False))
    assert (await call(t2.ws, {"type": "export_run"}))["error"]["code"] == "export_failed"
    t3 = await make(SimpleNamespace(check_token=AsyncMock(return_value=True),
                                    export_config_file=AsyncMock(side_effect=OSError("disk full"))))
    assert (await call(t3.ws, {"type": "export_run"}))["error"]["code"] == "cloud_error"
    await asyncio.sleep(0.05)
    assert not (t.restarted.is_set() or t2.restarted.is_set() or t3.restarted.is_set())


async def test_input_is_checked_before_the_cloud_is_called(make):
    cloud = fake_cloud()
    t = await make(cloud)
    assert (await call(t.ws, {"type": "export_request_code"}))["error"]["code"] == "invalid"
    r = await call(t.ws, {"type": "export_login", "email": "a@b.c", "password": "x", "code": "12ab"})
    assert r["error"]["code"] == "invalid"
    r = await call(t.ws, {"type": "export_login", "email": "a@b.c", "code": "123456"})
    assert r["error"]["code"] == "invalid"
    cloud.request_otp.assert_not_awaited()
    cloud.send_otp.assert_not_awaited()


async def test_export_off_without_a_cloud_client(make):
    t = await make(None)
    assert (await call(t.ws, {"type": "export_status"}))["error"]["code"] == "not_supported"
