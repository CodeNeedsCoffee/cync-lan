# Home Assistant integration (no MQTT)

`custom_components/cync_lan` connects Home Assistant to a cync-lan bridge over its local WebSocket API
(see [api.md](api.md)). No MQTT broker and no Cync cloud are needed once the bridge has the device list.

## Bridge side

Set these in the bridge's environment:

```
CYNC_API_TOKEN=<a long random string>   # turns the API on
CYNC_MQTT_ENABLED=no                     # optional: run without a broker
```

The API listens on port 23780 (`CYNC_API_PORT`). Check it works with `curl http://<bridge>:23780/api/health`.

## Home Assistant side

1. Copy `custom_components/cync_lan` into `<config>/custom_components/` and restart Home Assistant.
2. Go to **Settings → Devices & services → Add integration → Cync LAN**.
3. Enter the bridge host, the port and the token.

What you get:

| Cync device | HA entity | Notes |
|---|---|---|
| bulbs, strips, dimmers | `light` | brightness, white temperature, RGB and effects, as the device supports |
| plugs, on/off switches | `switch` | |
| fan controllers | `fan` | percentage and presets low/medium/high/max |

- Entities are named after the device, so "Desk Light" becomes `light.desk_light`.
- State is pushed by the bridge (`local_push`). A command returns once the mesh ACKs it. Without an ACK the service
  call fails with a `timeout` error.
- An entity is unavailable when its device is offline in the mesh, or while Home Assistant is disconnected from the
  bridge. The integration reconnects by itself and reloads when the bridge reports new devices.
- If the token changes, Home Assistant asks for the new one (re-authentication).
- Diagnostics (on the integration's page) download the device snapshot. The token and MAC addresses are redacted.

## Moving from the cloud `cync` integration

The cloud integration names entities the same way, so the IDs can carry over:

1. Disable or delete the cloud **Cync** integration. Its entities free up `light.desk_light` and the other IDs.
2. Add **Cync LAN**. Entities get the same IDs when the device names match the Cync app.
3. If an ID gets a `_2` suffix, the old entity still exists. Delete it in **Settings → Entities**, then rename the new one.

## Tests

The integration tests run the real bridge API on 127.0.0.1 against fake devices. They need Home Assistant's test
harness, kept in its own virtualenv so it can't clash with the bridge's pinned dependencies:

```
python3 -m venv .venv-ha
.venv-ha/bin/pip install pytest-homeassistant-custom-component
.venv-ha/bin/pip install -e .
.venv-ha/bin/python -m pytest tests_ha -c tests_ha/pytest.ini -q
```
