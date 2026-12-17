"""SinkHub: device state reaches non-MQTT sinks (the local API) with or without MQTT, and the model stays the truth."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from cync_lan import server as server_mod
from cync_lan import state as st
from cync_lan.devices.device import CyncDevice
from cync_lan.sinks import SinkHub
from cync_lan.structs import EntityState, FanSpeed, GlobalObject

g = GlobalObject()

RGB_BULB, WHITE_BULB, PLUG, FAN = 6, 5, 64, 81


class RecordingSink:
    def __init__(self):
        self.events = []

    async def entity_changed(self, node, sub_id, extra=None):
        entity = node.entities[sub_id]
        self.events.append(("entity", node.id, sub_id, {**st.entity_snapshot(node, entity), **(extra or {})}))

    async def availability_changed(self, node, online):
        self.events.append(("availability", node.id, online))

    async def bridge_status(self, key, value):
        self.events.append(("bridge", key, value))


class BrokenSink:
    async def entity_changed(self, node, sub_id, extra=None):
        raise RuntimeError("consumer bug")

    async def availability_changed(self, node, online):
        raise RuntimeError("consumer bug")

    async def bridge_status(self, key, value):
        raise RuntimeError("consumer bug")


def device(dev_id, dev_type):
    return CyncDevice(dev_id, dev_type=dev_type, name=f"dev{dev_id}", home_id=9,
                      entities={0: EntityState(dev_id=dev_id, sub_id=0, name=f"dev{dev_id}")})


@pytest_asyncio.fixture
async def hub():
    server_mod.nCyncServer._instance = None
    g.tasks = []
    sink = RecordingSink()
    hub = SinkHub(sinks=[sink])
    devices = {1: device(1, RGB_BULB), 2: device(2, WHITE_BULB), 3: device(3, PLUG), 4: device(4, FAN)}
    for d in devices.values():
        d._online = True
    srv = server_mod.nCyncServer(devices, sinks=hub)
    g.ncync_server = srv
    yield hub, sink, devices
    for t in g.tasks:
        t.cancel()
    g.tasks = []


async def test_ack_updates_model_and_reaches_the_api_sink_without_mqtt(hub):
    hub, sink, devs = hub
    assert hub.mqtt is None
    assert await hub.update_brightness(devs[1], 40) is True
    assert devs[1].entities[0].brightness == 40
    assert sink.events[-1][:3] == ("entity", 1, 0)
    assert sink.events[-1][3]["brightness"] == 40


async def test_rgb_then_temperature_snapshots(hub):
    hub, sink, devs = hub
    await hub.update_entity_power(devs[1], 1)
    await hub.update_rgb(devs[1], (255, 10, 0))
    snap = sink.events[-1][3]
    assert snap["on"] is True and snap["color_mode"] == "rgb" and snap["rgb"] == [255, 10, 0]
    await hub.update_temperature(devs[1], 100)
    snap = sink.events[-1][3]
    assert snap["color_mode"] == "color_temp" and snap["kelvin"] == st.kelvin_range(devs[1])[1]


async def test_temperature_on_a_device_without_tunable_white_is_refused(hub):
    hub, sink, devs = hub
    devs[3]._supports_temperature = False
    assert await hub.update_temperature(devs[3], 50) is False
    assert sink.events == []


async def test_unknown_sub_id_is_refused_and_not_sent(hub):
    hub, sink, devs = hub
    assert await hub.update_brightness(devs[1], 10, sub_id=5) is False
    assert sink.events == []


async def test_plug_and_fan_snapshots(hub):
    hub, sink, devs = hub
    await hub.update_entity_power(devs[3], 1)
    assert sink.events[-1][3] == {"on": True}
    await hub.update_fan_speed(devs[4], FanSpeed.MEDIUM)
    snap = sink.events[-1][3]
    assert snap["percentage"] == FanSpeed.MEDIUM.to_perc() and snap["preset"] == "medium"
    await hub.update_fan_percent(devs[4], 90)
    assert sink.events[-1][3]["preset"] == "max"


async def test_effect_override(hub):
    hub, sink, devs = hub
    await hub.update_effect(devs[1], "rainbow")
    assert sink.events[-1][3]["effect"] == "rainbow"


async def test_device_reported_state_reaches_the_sink(hub):
    hub, sink, devs = hub
    state = EntityState(dev_id=2, sub_id=0, name="dev2", power=1, brightness=77, temperature=50)
    assert await devs[2].handle_entity_update(state, from_pkt="0x83") is True
    entity_events = [e for e in sink.events if e[0] == "entity"]
    assert entity_events[-1][3]["brightness"] == 77 and entity_events[-1][3]["color_mode"] == "color_temp"


async def test_report_for_unknown_device_returns_false_without_mqtt(hub):
    hub, sink, _ = hub
    assert await hub.parse_entity_state(EntityState(dev_id=99, sub_id=0, name="?")) is False


async def test_going_offline_reaches_the_sink(hub):
    hub, sink, devs = hub
    devs[2].online = False
    await asyncio.gather(*g.tasks)
    assert ("availability", 2, False) in sink.events


async def test_bridge_status_without_mqtt(hub):
    hub, sink, _ = hub
    await hub.bridge_status("tcp_devices_connected", 3)
    assert sink.events[-1] == ("bridge", "tcp_devices_connected", 3)


async def test_bridge_status_with_mqtt_keeps_the_old_topics():
    mqtt = SimpleNamespace(publish=AsyncMock(), topic="cync_lan")
    hub = SinkHub(mqtt=mqtt)
    await hub.bridge_status("tcp_server_running", True)
    await hub.bridge_status("apps_connected", 2)
    assert [c.args for c in mqtt.publish.await_args_list] == [
        ("cync_lan/status/bridge/tcp_server/running", b"ON"),
        ("cync_lan/status/bridge/apps/connected", b"2"),
    ]


async def test_a_broken_sink_does_not_stop_the_others(hub):
    hub, sink, devs = hub
    hub.sinks.insert(0, BrokenSink())
    assert await hub.update_brightness(devs[1], 20) is True
    assert sink.events[-1][3]["brightness"] == 20


async def test_offline_revote_runs_with_only_an_api_sink(hub):
    """revote_offline used to be skipped whenever MQTT was absent; with an API sink it must still run."""
    hub, _, devs = hub
    srv = g.ncync_server
    srv.tcp_connections = {}
    for d in devs.values():
        d.revote_stale = lambda live_ips: True
    assert await srv.revote_offline() == len(devs)


async def test_mqtt_disabled_by_setting(monkeypatch):
    from cync_lan import const

    monkeypatch.setenv("CYNC_MQTT_ENABLED", "no")
    import importlib

    reloaded = importlib.reload(const)
    try:
        assert reloaded.CYNC_MQTT_ENABLED is False
    finally:
        monkeypatch.delenv("CYNC_MQTT_ENABLED")
        importlib.reload(const)


@pytest.mark.parametrize("perc,preset", [(0, "off"), (25, "low"), (50, "medium"), (75, "high"), (76, "max")])
def test_fan_buckets(perc, preset):
    assert st.fan_speed_for(perc).value == preset


async def test_brightness_ack_records_power_like_the_mqtt_path(hub):
    """A Cync light set to a non-zero brightness is on (MQTT already announces ON); the shared model must agree,
    or the local API reports an acked brightness command as 'off'."""
    hub, sink, devs = hub
    assert devs[2].entities[0].power == 0
    await hub.update_brightness(devs[2], 60)
    assert devs[2].entities[0].power == 1
    assert sink.events[-1][3]["on"] is True
    await hub.update_brightness(devs[2], 0)
    assert devs[2].entities[0].power == 0 and sink.events[-1][3]["on"] is False
