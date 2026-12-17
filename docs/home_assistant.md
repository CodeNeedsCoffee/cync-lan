# Home Assistant integration (no MQTT)

`custom_components/cync_lan` connects Home Assistant to a cync-lan bridge over its local WebSocket API
(see [api.md](api.md)). No MQTT broker and no Cync cloud are needed once the bridge has the device list.

## Bridge side

The bridge needs two secrets: `CYNC_API_TOKEN` turns the API on, and `CYNC_SECRET_KEY` lets it sign in to the Cync
cloud for the device export. Keep them in Docker secrets rather than the environment:

```yaml
services:
  cync-lan:
    image: ghcr.io/codeneedscoffee/cync-lan:stable
    restart: unless-stopped
    network_mode: host
    volumes:
      - ./config:/root/cync-lan/config
    environment:
      CYNC_MQTT_ENABLED: "no"
      CYNC_ENABLE_EXPORTER: "no"          # the export web page is not needed: HA runs the export
      CYNC_API_TOKEN_FILE: /run/secrets/cync_api_token
      CYNC_SECRET_KEY_FILE: /run/secrets/cync_secret_key
    secrets: [cync_api_token, cync_secret_key]
secrets:
  cync_api_token: {file: ./secrets/api_token}
  cync_secret_key: {file: ./secrets/secret_key}
```

The API listens on port 23780 (`CYNC_API_PORT`). The bridge restarts itself after an export, so give the
container a restart policy (`restart: unless-stopped`).

## Home Assistant side

1. Install the integration. On Home Assistant 2026.11 or newer, use the built-in Marketplace (HACS before 2026.11):
   **Settings → Marketplace → ⋮ → Custom repositories**, add `https://github.com/CodeNeedsCoffee/cync-lan` as type
   **Integration**, then install **Cync LAN** and restart Home Assistant. Updates then appear with your other updates.
   (Without the Marketplace: copy `custom_components/cync_lan` into `<config>/custom_components/` and restart.)
2. Go to **Settings → Devices & services → Add integration → Cync LAN**.
3. Enter the bridge host, the port and the API token.
4. If the bridge has no device list yet, the setup continues:
   - **Sign in to Cync:** your Cync app email and password.
   - **Enter the code:** Cync emails you a code.
   The bridge exports your devices and restarts, and the integration loads once it's back.
   The password goes to the Cync cloud once. It isn't stored by Home Assistant or the bridge; only an encrypted
   cloud token is kept on the bridge.

**Re-exporting** after you add or rename devices in the Cync app: open the integration, click **Configure**, and
choose **Export again with the saved login**. Choose **Sign in again** if the saved login has expired.
The bridge restarts, entities are briefly unavailable, and new devices appear.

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
