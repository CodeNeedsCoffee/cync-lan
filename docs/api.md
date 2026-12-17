# Local API (WebSocket)

A local API for clients that don't use MQTT, mainly the Home Assistant integration in `custom_components/cync_lan`.
It's on only when `CYNC_API_TOKEN` is set. It listens on `CYNC_API_HOST:CYNC_API_PORT` (default `0.0.0.0:23780`).
MQTT can run at the same time or be off (`CYNC_MQTT_ENABLED=no`).

Keep it on your LAN. The token is the only protection, and the connection is plain `ws://`.

## Endpoints

| | |
|---|---|
| `GET /api/health` | No auth. `{"status": "ok", "version": "0.0.8b5", "api": 1}`. Use it for container health checks. |
| `GET /api/ws` | WebSocket. JSON text frames in both directions. |

## Session

1. Within 10 s, the client sends `{"type": "auth", "token": "<CYNC_API_TOKEN>"}`.
2. The server answers `{"type": "auth_ok", "version": "0.0.8b5", "api": 1}`. On a wrong or missing token it answers
   `{"type": "auth_invalid"}` and closes with code 4003; on a timeout it closes with 4001.
3. Each request carries an `id`, any JSON value the client chooses. Every request gets exactly one reply:
   - `{"type": "result", "id": <id>, "success": true, "result": ...}`, or
   - `{"type": "result", "id": <id>, "success": false, "error": {"code": "...", "message": "..."}}`.
   Requests run concurrently, so replies can arrive out of order. A command waiting for its ACK doesn't delay a `ping`.
4. Events can arrive at any time after `auth_ok`.

`api` is the protocol version. A breaking change bumps it.

## Requests

### `ping`
The result is `"pong"`.

### `get_snapshot`
The result:
```json
{
  "bridge": {"id": "<uuid>", "version": "0.0.8b5", "api": 1,
             "tcp_devices_connected": 3, "apps_connected": 0, "tcp_server_running": true},
  "devices": [
    {
      "device_id": 12, "home_id": 123456, "name": "Desk Light", "type": 137, "model": "...",
      "kind": "light",
      "mac": "...", "wifi_mac": "...", "firmware": "1.0.123", "online": true,
      "capabilities": {"brightness": true, "color_temp": true, "rgb": true,
                       "min_kelvin": 2000, "max_kelvin": 7000, "effects": ["candle", "...", "stop"], "motion": false},
      "entities": [{"sub_id": 0, "name": "Desk Light", "state": {"on": true, "brightness": 80, "color_mode": "color_temp", "kelvin": 2700}}]
    }
  ]
}
```
- `kind` is one of:
  - `light`;
  - `switch` (plugs and switches; on/off only);
  - `fan` (its capabilities include `presets`).
- `device_id` is unique on the bridge. Use `home_id` + `device_id` (+ `sub_id`) as the stable key.
- Devices with several outlets have one entity per `sub_id`. Most devices have only `sub_id` 0.

### Entity `state`

| key | present for | meaning |
|---|---|---|
| `on` | all | power |
| `brightness` | light | 0-100 (Cync scale) |
| `color_mode` | light | `color_temp` or `rgb`, once known |
| `kelvin` | light, `color_temp` | white temperature |
| `rgb` | light, `rgb` | `[r, g, b]`, each 0-255 |
| `effect` | RGB light | running show name, or `null` |
| `percentage`, `preset` | fan | 0-100 and `off`/`low`/`medium`/`high`/`max` |
| `motion` | devices with a motion sensor | boolean |

### `command`
```json
{"id": 7, "type": "command", "device_id": 12, "sub_id": 0, "action": "turn_on", "brightness": 60, "kelvin": 3000}
```

| action | fields | |
|---|---|---|
| `turn_off` | | |
| `turn_on` | optional `brightness` (0-100), one of `kelvin`, `rgb` [r,g,b] or `effect` | Brightness with a colour goes out as ONE packet (Sol lamps: two). With no `brightness`, the light is switched on first. Switches and fans take no fields. |
| `set_fan` | `percentage` (0-100) or `preset` | Fans only. |

`sub_id` defaults to 0. Everything is validated before any packet goes out.
The result is `{"acked": true}` once the first bridge ACKs the command. The new state also arrives as a `state_changed` event.

| error code | meaning |
|---|---|
| `invalid` | Bad field, value or action. |
| `not_found` | Unknown `device_id` / `sub_id`. |
| `not_supported` | The device can't do that (RGB on a white bulb, brightness on a plug, ...). |
| `no_bridge` | No connected Cync device can relay the command. |
| `timeout` | No ACK within `CYNC_API_CMD_TIMEOUT` seconds (default 5). The command may still have run. |
| `unknown_type` | Unknown request `type`. |
| `internal` | Bug. The bridge log has the traceback. |

### Device export (instead of the export web page)

Needs `CYNC_SECRET_KEY` on the bridge; without it these requests answer `not_supported`. The API also runs before
the first export (`bridge.has_config` is `false` in the snapshot and the device list is empty), so a client can
run the first export too. `bridge.can_export` says whether these requests work.

| request | fields | result |
|---|---|---|
| `export_status` | | `{"logged_in": bool, "has_config": bool}`: is a Cync cloud login saved? |
| `export_request_code` | `email` | `{"code_sent": true}`: Cync emails a code |
| `export_login` | `email`, `password`, `code` | signs in, exports, then `{"exported": true, "restarting": true}` |
| `export_run` | | exports with the saved login; `login_required` when there is none |

- The password and the code are passed to the Cync cloud once and never logged or stored. Only the resulting cloud
  token is kept, encrypted with `CYNC_SECRET_KEY`.
- After a successful export, the bridge restarts about a second later to load the new device list. The container's
  restart policy brings it back, and clients reconnect.

| extra error code | meaning |
|---|---|
| `login_required` | No saved login: use `export_request_code` + `export_login`. |
| `login_failed` | Wrong email, password or code. |
| `cloud_error` | The Cync cloud or the file write failed (message has the cause). |
| `export_failed` | The export ran but produced nothing; see the bridge log. |

## Events

```json
{"type": "event", "event": "state_changed", "device_id": 12, "sub_id": 0, "state": {"on": true, "brightness": 60}}
{"type": "event", "event": "availability_changed", "device_id": 12, "online": false}
{"type": "event", "event": "bridge_status", "key": "tcp_devices_connected", "value": 2}
```

`state_changed` carries the entity's full state (the same shape as in the snapshot), not a diff.
`bridge_status` keys are `tcp_devices_connected`, `apps_connected` and `tcp_server_running`.
After a reconnect, a client should call `get_snapshot` again. Events missed while disconnected are not replayed.
