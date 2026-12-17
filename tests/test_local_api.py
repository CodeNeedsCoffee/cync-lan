"""Local WebSocket API: auth, snapshot, commands (ACK / timeout / no bridge / validation) and pushed events."""

import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from cync_lan import api as api_mod
from cync_lan import server as server_mod
from cync_lan import state as st
from cync_lan.devices.device import CyncDevice
from cync_lan.sinks import SinkHub
from cync_lan.structs import EntityState, GlobalObject

g = GlobalObject()
TOKEN = "s3cret-token"
RGB_BULB, WHITE_BULB, PLUG, FAN = 6, 5, 64, 81


def device(dev_id, dev_type, name):
    d = CyncDevice(dev_id, dev_type=dev_type, name=name, home_id=7,
                   entities={0: EntityState(dev_id=dev_id, sub_id=0, name=name)})
    d._online = True
    return d


class FakeMesh:
    """Stands in for send_command: records each packet and ACKs per mode ('ack', 'silent', 'no_bridge')."""

    def __init__(self):
        self.mode = "ack"
        self.sent = []

    async def send_command(self, node, op, cmd_, sub_id, payload, m_cb, lp):
        if self.mode == "no_bridge":
            return None
        self.sent.append((node.id, op, sub_id, payload))
        fut = asyncio.get_running_loop().create_future()
        if self.mode == "ack":
            fut.set_result(True)
            if callable(m_cb.callback):
                await m_cb.callback()
        return fut


@pytest_asyncio.fixture
async def env(monkeypatch):
    server_mod.nCyncServer._instance = None
    g.tasks = []
    mesh = FakeMesh()
    monkeypatch.setattr(CyncDevice, "send_command",
                        lambda self, op, cmd_, sub_id, payload, m_cb, lp: mesh.send_command(self, op, cmd_, sub_id, payload, m_cb, lp))
    devices = {1: device(1, RGB_BULB, "Desk"), 2: device(2, WHITE_BULB, "Hall"), 3: device(3, PLUG, "Plug"),
               4: device(4, FAN, "Fan")}
    hub = SinkHub()
    srv = server_mod.nCyncServer(devices, sinks=hub)
    g.ncync_server = srv
    api = api_mod.LocalApi(srv, TOKEN, command_timeout=0.3)
    hub.add_sink(api)
    client = TestClient(TestServer(api.make_app()))
    await client.start_server()
    yield SimpleNamespace(api=api, client=client, mesh=mesh, devices=devices)
    await api.stop()
    await client.close()
    for t in g.tasks:
        t.cancel()
    g.tasks = []


async def connect(env, token=TOKEN):
    ws = await env.client.ws_connect("/api/ws")
    await ws.send_json({"type": "auth", "token": token})
    return ws, await ws.receive_json()


_IDS = iter(range(1, 1_000_000))


async def request(ws, msg):
    """Send a request and return its result, collecting any events that arrive first."""
    msg = {**msg, "id": next(_IDS)}
    await ws.send_json(msg)
    events = []
    while True:
        reply = await asyncio.wait_for(ws.receive_json(), timeout=2)
        if reply.get("type") == "result" and reply.get("id") == msg["id"]:
            return reply, events
        events.append(reply)


async def test_health_needs_no_auth(env):
    resp = await env.client.get("/api/health")
    assert resp.status == 200 and (await resp.json())["status"] == "ok"


async def test_wrong_token_is_rejected(env):
    ws, reply = await connect(env, token="nope")
    assert reply == {"type": "auth_invalid"}
    await ws.receive()
    assert ws.closed and env.api.clients == set()


async def test_no_auth_message_times_out(env, monkeypatch):
    monkeypatch.setattr(api_mod, "AUTH_TIMEOUT", 0.1)
    ws = await env.client.ws_connect("/api/ws")
    msg = await ws.receive()
    assert ws.closed or msg.type.name in ("CLOSE", "CLOSED")


async def test_requests_before_auth_are_not_served(env):
    ws = await env.client.ws_connect("/api/ws")
    await ws.send_json({"type": "get_snapshot", "id": 1})
    assert (await ws.receive_json())["type"] == "auth_invalid"


def test_token_is_required():
    with pytest.raises(ValueError):
        api_mod.LocalApi(SimpleNamespace(), "")


async def test_snapshot_describes_devices(env):
    ws, reply = await connect(env)
    assert reply["type"] == "auth_ok" and reply["api"] == api_mod.API_VERSION
    result, _ = await request(ws, {"type": "get_snapshot"})
    assert result["success"]
    devs = {d["device_id"]: d for d in result["result"]["devices"]}
    assert devs[1]["kind"] == "light" and devs[1]["capabilities"]["rgb"] and "effects" in devs[1]["capabilities"]
    assert devs[2]["capabilities"]["color_temp"] and not devs[2]["capabilities"]["rgb"]
    assert devs[3]["kind"] == "switch" and devs[4]["kind"] == "fan"
    assert devs[1]["entities"][0]["state"]["on"] is False and devs[1]["home_id"] == 7


async def test_turn_on_with_brightness_updates_model_and_pushes_event(env):
    ws, _ = await connect(env)
    result, events = await request(ws, {"type": "command", "device_id": 2, "action": "turn_on", "brightness": 40})
    assert result == {"type": "result", "id": result["id"], "success": True, "result": {"acked": True}}
    assert env.devices[2].entities[0].brightness == 40
    changed = [e for e in events if e.get("event") == "state_changed" and e["device_id"] == 2]
    assert changed and changed[-1]["state"]["brightness"] == 40


async def test_kelvin_with_brightness_is_one_packet(env):
    ws, _ = await connect(env)
    max_k = st.kelvin_range(env.devices[2])[1]
    result, _ = await request(ws, {"type": "command", "device_id": 2, "action": "turn_on", "brightness": 80, "kelvin": max_k})
    assert result["success"]
    assert len(env.mesh.sent) == 1
    _, op, _, payload = env.mesh.sent[0]
    assert payload[3] == 80 and payload[4] == 100  # brightness and white temp in the same packet


async def test_colour_without_brightness_switches_on_first(env):
    ws, _ = await connect(env)
    result, _ = await request(ws, {"type": "command", "device_id": 1, "action": "turn_on", "rgb": [255, 0, 10]})
    assert result["success"] and len(env.mesh.sent) == 2
    assert env.devices[1].entities[0].red == 255


async def test_plug_and_fan(env):
    ws, _ = await connect(env)
    assert (await request(ws, {"type": "command", "device_id": 3, "action": "turn_on"}))[0]["success"]
    assert env.devices[3].entities[0].power == 1
    result, events = await request(ws, {"type": "command", "device_id": 4, "action": "set_fan", "preset": "high"})
    assert result["success"]
    assert [e for e in events if e.get("event") == "state_changed"][-1]["state"]["preset"] == "high"


@pytest.mark.parametrize("cmd,code", [
    ({"device_id": 99, "action": "turn_on"}, "not_found"),
    ({"device_id": 2, "sub_id": 5, "action": "turn_on"}, "not_found"),
    ({"device_id": 2, "action": "explode"}, "invalid"),
    ({"device_id": 2, "action": "turn_on", "brightness": 300}, "invalid"),
    ({"device_id": 2, "action": "turn_on", "brightness": True}, "invalid"),
    ({"device_id": 2, "action": "turn_on", "rgb": [1, 2, 3]}, "not_supported"),
    ({"device_id": 1, "action": "turn_on", "rgb": [1, 2]}, "invalid"),
    ({"device_id": 1, "action": "turn_on", "kelvin": 2700, "brightness": 999}, "invalid"),
    ({"device_id": 1, "action": "turn_on", "effect": "not-a-show"}, "not_supported"),
    ({"device_id": 3, "action": "turn_on", "brightness": 10}, "not_supported"),
    ({"device_id": 2, "action": "set_fan", "percentage": 10}, "not_supported"),
    ({"device_id": 4, "action": "set_fan", "preset": "turbo"}, "invalid"),
])
async def test_invalid_commands_send_nothing(env, cmd, code):
    ws, _ = await connect(env)
    result, _ = await request(ws, {"type": "command", **cmd})
    assert result["success"] is False and result["error"]["code"] == code
    assert env.mesh.sent == []


async def test_no_ack_reports_timeout(env):
    env.mesh.mode = "silent"
    ws, _ = await connect(env)
    result, _ = await request(ws, {"type": "command", "device_id": 2, "action": "turn_off"})
    assert result["error"]["code"] == "timeout"


async def test_no_bridge_connected(env):
    env.mesh.mode = "no_bridge"
    ws, _ = await connect(env)
    result, _ = await request(ws, {"type": "command", "device_id": 2, "action": "turn_off"})
    assert result["error"]["code"] == "no_bridge"


async def test_a_waiting_command_does_not_block_other_requests(env):
    env.mesh.mode = "silent"
    ws, _ = await connect(env)
    await ws.send_json({"type": "command", "device_id": 2, "action": "turn_off", "id": "slow"})
    pong, _ = await request(ws, {"type": "ping"})
    assert pong["result"] == "pong"
    slow = await asyncio.wait_for(ws.receive_json(), timeout=2)
    assert slow["id"] == "slow" and slow["error"]["code"] == "timeout"


async def test_availability_and_bridge_events(env):
    ws, _ = await connect(env)
    await request(ws, {"type": "ping"})  # make sure the client is registered
    env.devices[2].online = False
    await asyncio.gather(*g.tasks)
    await g.ncync_server.sinks.bridge_status("tcp_devices_connected", 2)
    got = [await asyncio.wait_for(ws.receive_json(), timeout=2) for _ in range(2)]
    assert {"type": "event", "event": "availability_changed", "device_id": 2, "online": False} in got
    assert {"type": "event", "event": "bridge_status", "key": "tcp_devices_connected", "value": 2} in got


async def test_unknown_request_type_and_garbage(env):
    ws, _ = await connect(env)
    result, _ = await request(ws, {"type": "reboot_everything"})
    assert result["error"]["code"] == "unknown_type"
    await ws.send_str("not json")
    assert (await ws.receive_json())["error"]["code"] == "invalid"


async def test_stopping_the_server_stops_the_api():
    """SIGTERM cleanup stops the server (not the API): the API task waited forever and the process never exited."""
    server_mod.nCyncServer._instance = None
    hub = SinkHub()
    srv = server_mod.nCyncServer({}, sinks=hub)
    api = api_mod.LocalApi(srv, TOKEN, host="127.0.0.1", port=0)
    hub.add_sink(api)
    api.start_task = asyncio.create_task(api.start())
    await asyncio.sleep(0.1)
    assert not api.start_task.done()
    await srv.stop()
    await asyncio.wait_for(asyncio.gather(api.start_task, return_exceptions=True), timeout=2)
    assert api.start_task.cancelled()
