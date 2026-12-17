"""Cync LAN integration against the real LocalApi."""
import asyncio

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_PORT,
    CONF_TOKEN,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.cync_lan import client as client_mod
from custom_components.cync_lan.const import DOMAIN
from custom_components.cync_lan.diagnostics import async_get_config_entry_diagnostics
from custom_components.cync_lan.light import to_cync_brightness, to_ha_brightness

from .conftest import TOKEN


async def setup_entry(hass, bridge, token=TOKEN):
    entry = MockConfigEntry(domain=DOMAIN, unique_id="bridge-1",
                            data={CONF_HOST: "127.0.0.1", CONF_PORT: bridge.port, CONF_TOKEN: token})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def settle(hass, check, timeout=2.0):
    """Wait until check() is true: events travel over a real socket."""
    for _ in range(int(timeout / 0.02)):
        await hass.async_block_till_done()
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition never became true")


def test_brightness_scale():
    assert to_ha_brightness(0) == 0 and to_ha_brightness(1) == 3 and to_ha_brightness(100) == 255
    assert to_cync_brightness(1) == 1 and to_cync_brightness(255) == 100 and to_cync_brightness(0) == 0


async def test_config_flow(hass: HomeAssistant, bridge):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    bad = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: bridge.port, CONF_TOKEN: "wrong"})
    assert bad["errors"] == {"base": "invalid_auth"}
    down = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: 1, CONF_TOKEN: TOKEN})
    assert down["errors"] == {"base": "cannot_connect"}
    ok = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: bridge.port, CONF_TOKEN: TOKEN})
    assert ok["type"] is FlowResultType.CREATE_ENTRY and ok["data"][CONF_TOKEN] == TOKEN
    await hass.async_block_till_done()


async def test_entities_keep_the_cloud_integration_ids(hass, bridge):
    await setup_entry(hass, bridge)
    reg = er.async_get(hass)
    assert {e.entity_id for e in reg.entities.values()} == {
        "light.desk_light", "light.hall_light", "switch.coffee_plug", "fan.bedroom_fan"}
    desk = hass.states.get("light.desk_light")
    assert desk.state == STATE_OFF
    assert "rgb" in desk.attributes["supported_color_modes"] and desk.attributes["effect_list"]
    assert hass.states.get("light.hall_light").attributes["supported_color_modes"] == ["color_temp"]


async def test_light_commands_round_trip(hass, bridge):
    await setup_entry(hass, bridge)
    await hass.services.async_call("light", "turn_on",
                                   {"entity_id": "light.hall_light", "brightness": 128, "color_temp_kelvin": 3000},
                                   blocking=True)
    await settle(hass, lambda: hass.states.get("light.hall_light").state == STATE_ON)
    state = hass.states.get("light.hall_light")
    assert state.attributes["brightness"] == to_ha_brightness(to_cync_brightness(128))
    assert len(bridge.mesh.sent) == 1  # brightness + temperature in one packet
    await hass.services.async_call("light", "turn_on", {"entity_id": "light.desk_light", "rgb_color": [255, 0, 0]},
                                   blocking=True)
    await settle(hass, lambda: hass.states.get("light.desk_light").attributes.get("rgb_color") == (255, 0, 0))
    await hass.services.async_call("light", "turn_off", {"entity_id": "light.desk_light"}, blocking=True)
    await settle(hass, lambda: hass.states.get("light.desk_light").state == STATE_OFF)


async def test_switch_and_fan(hass, bridge):
    await setup_entry(hass, bridge)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.coffee_plug"}, blocking=True)
    await settle(hass, lambda: hass.states.get("switch.coffee_plug").state == STATE_ON)
    await hass.services.async_call("fan", "set_preset_mode", {"entity_id": "fan.bedroom_fan", "preset_mode": "high"},
                                   blocking=True)
    await settle(hass, lambda: hass.states.get("fan.bedroom_fan").attributes.get("preset_mode") == "high")


async def test_device_offline_makes_entity_unavailable(hass, bridge):
    await setup_entry(hass, bridge)
    bridge.devices[3].online = False
    await settle(hass, lambda: hass.states.get("switch.coffee_plug").state == STATE_UNAVAILABLE)
    bridge.devices[3].online = True
    await settle(hass, lambda: hass.states.get("switch.coffee_plug").state != STATE_UNAVAILABLE)


async def test_state_pushed_by_the_bridge(hass, bridge):
    """A change HA did not ask for (another client, the Cync app via the bridge) shows up in HA."""
    await setup_entry(hass, bridge)
    await bridge.hub.update_brightness(bridge.devices[2], 60)
    await settle(hass, lambda: hass.states.get("light.hall_light").attributes.get("brightness") == to_ha_brightness(60))


async def test_no_ack_raises(hass, bridge):
    await setup_entry(hass, bridge)
    bridge.mesh.mode = "silent"
    with pytest.raises(HomeAssistantError, match="timeout"):
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.coffee_plug"}, blocking=True)


async def test_bridge_restart_goes_unavailable_then_recovers(hass, bridge, monkeypatch):
    monkeypatch.setattr(client_mod, "RECONNECT_DELAYS", (0.05,))
    entry = await setup_entry(hass, bridge)
    await bridge.api.stop()  # closes the client sockets
    await bridge.site.stop()
    await settle(hass, lambda: hass.states.get("light.desk_light").state == STATE_UNAVAILABLE)
    # the bridge comes back on the same port
    site = __import__("aiohttp").web.TCPSite(bridge.runner, "127.0.0.1", bridge.port)
    await site.start()
    bridge.devices[1].entities[0].power = 1
    await settle(hass, lambda: hass.states.get("light.desk_light").state == STATE_ON, timeout=5)
    assert entry.state is ConfigEntryState.LOADED


async def test_wrong_token_starts_reauth(hass, bridge):
    entry = await setup_entry(hass, bridge, token="stale")
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert flows and flows[0]["context"]["source"] == "reauth"
    result = await hass.config_entries.flow.async_configure(flows[0]["flow_id"], {CONF_TOKEN: TOKEN})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_TOKEN] == TOKEN and entry.state is ConfigEntryState.LOADED


async def test_bridge_down_at_startup_retries(hass, bridge):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "127.0.0.1", CONF_PORT: 1, CONF_TOKEN: TOKEN})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_diagnostics_redact_the_token(hass, bridge):
    entry = await setup_entry(hass, bridge)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["entry"][CONF_TOKEN] == "**REDACTED**" and TOKEN not in str(diag)
    assert len(diag["devices"]) == 4


async def test_unload(hass, bridge):
    entry = await setup_entry(hass, bridge)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    await settle(hass, lambda: not bridge.api.clients)


async def test_first_setup_signs_in_and_exports(hass, empty_bridge):
    b = empty_bridge
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: b.port, CONF_TOKEN: TOKEN})
    assert result["step_id"] == "cloud_login"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "me@example.com", "password": "pw-s3cret"})
    assert result["step_id"] == "cloud_code"
    b.cloud.request_otp.assert_awaited_once_with(email="me@example.com")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert b.cloud.send_otp.await_args.kwargs == {"email": "me@example.com", "password": "pw-s3cret"}
    assert "pw-s3cret" not in str(result["data"]) and "email" not in result["data"]
    await asyncio.wait_for(b.restarted.wait(), 2)
    await hass.async_block_till_done()


async def test_first_setup_wrong_code_shows_an_error(hass, empty_bridge):
    b = empty_bridge
    b.cloud.send_otp.return_value = False
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: b.port, CONF_TOKEN: TOKEN})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "me@example.com", "password": "x"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "111111"})
    assert result["step_id"] == "cloud_code" and result["errors"] == {"base": "login_failed"}
    assert not b.restarted.is_set()
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()


async def test_configure_re_exports_with_the_saved_login(hass, bridge):
    entry = await setup_entry(hass, bridge)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU and set(result["menu_options"]) == {"reexport", "cloud_login"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "reexport"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    bridge.cloud.export_config_file.assert_awaited_once()
    await asyncio.wait_for(bridge.restarted.wait(), 2)


async def test_configure_without_a_saved_login_goes_to_sign_in(hass, bridge):
    bridge.cloud.check_token.return_value = False
    entry = await setup_entry(hass, bridge)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "cloud_login"
