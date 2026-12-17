"""Local WebSocket API: lets a client (the Home Assistant integration) read and control devices without MQTT.

One endpoint, ``GET /api/ws``. The first message must be ``{"type": "auth", "token": ...}``. After that the client sends
requests carrying an ``id`` and gets one ``result`` per request; state changes arrive as ``event`` messages.
``GET /api/health`` answers without auth (for container health checks). The protocol is documented in docs/api.md.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
from functools import partial
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Set

from aiohttp import ClientError, WSMsgType, web

from cync_lan import state as st
from cync_lan.const import CYNC_LOG_NAME, CYNC_VERSION
from cync_lan.effects import effect_command, effect_names
from cync_lan.metadata.model_info import device_type_map, has_capability
from cync_lan.structs import FanSpeed, GlobalObject

if TYPE_CHECKING:
    from cync_lan.devices import CyncDevice
    from cync_lan.server import nCyncServer

logger = logging.getLogger(CYNC_LOG_NAME)
g = GlobalObject()

API_VERSION = 1
AUTH_TIMEOUT = 10.0
# delay between answering a successful export and restarting the bridge, so the reply reaches the client first
RESTART_DELAY = 1.0
# what talking to the Cync cloud / writing the export can raise (anything else is a bug: "internal")
_CLOUD_ERRORS = (RuntimeError, OSError, TimeoutError, ValueError, ClientError)
MAX_MESSAGE_BYTES = 64 * 1024


class ApiError(Exception):
    """A request failed in a way the client should see (code is machine-readable)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _fw_string(version) -> Optional[str]:
    text = str(version) if version is not None else ""
    if len(text) == 5 and text != "00000":
        return f"{text[0]}.{text[1]}.{text[2:]}"
    if len(text) == 2:
        return f"{text[0]}.{text[1]}"
    return None


def _int_in(value: Any, lo: int, hi: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ApiError("invalid", f"{name} must be an integer {lo}-{hi}")
    return value


class _Client:
    """One authenticated connection; sends are serialised so events and results never interleave mid-frame."""

    def __init__(self, ws: web.WebSocketResponse, peer: str):
        self.ws = ws
        self.peer = peer
        self.lock = asyncio.Lock()

    async def send(self, msg: Dict[str, Any]) -> bool:
        if self.ws.closed:
            return False
        try:
            async with self.lock:
                await self.ws.send_json(msg)
        except (ConnectionResetError, RuntimeError) as e:
            logger.debug(f"LocalApi: send to {self.peer} failed: {e!r}")
            return False
        return True


class LocalApi:
    """WebSocket API server and ``StateSink``."""

    lp = "LocalApi:"

    def __init__(
        self,
        server: Optional["nCyncServer"],
        token: str,
        host: str = "0.0.0.0",
        port: int = 23780,
        command_timeout: float = 5.0,
        cloud=None,
        on_new_config: Optional[Callable[[], Awaitable[None]]] = None,
    ):
        """``server`` is None until a device list exists; the API still runs so a client can do the first export.
        ``cloud`` (CyncCloudAPI) enables the export requests; ``on_new_config`` restarts the bridge after one."""
        if not token:
            raise ValueError("the local API needs a token")
        self.server = server
        self.cloud = cloud
        self.on_new_config = on_new_config
        self._restart_task: Optional[asyncio.Task] = None
        self._token = token.encode()
        self.host = host
        self.port = int(port)
        self.command_timeout = command_timeout
        self.clients: Set[_Client] = set()
        self.bridge: Dict[str, Any] = {"tcp_devices_connected": 0, "apps_connected": 0, "tcp_server_running": False}
        self._runner: Optional[web.AppRunner] = None
        self._request_tasks: Set[asyncio.Task] = set()
        self.start_task: Optional[asyncio.Task] = None

    # ---- lifecycle ----------------------------------------------------------------------------------------------
    def make_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/api/ws", self._ws_handler)
        app.router.add_get("/api/health", self._health)
        return app

    async def start(self) -> None:
        """Serve until cancelled."""
        lp = f"{self.lp}start:"
        self._runner = web.AppRunner(self.make_app(), access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        logger.info(f"{lp} local API listening on {self.host}:{self.port} (WebSocket /api/ws)")
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()

    async def aclose(self) -> None:
        """Stop serving: cancel the start task (its ``finally`` closes clients and the listener)."""
        task = self.start_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        else:
            await self.stop()

    async def stop(self) -> None:
        for task in list(self._request_tasks):
            task.cancel()
        for client in list(self.clients):
            await client.ws.close(code=1001, message=b"bridge shutting down")
        self.clients.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # ---- StateSink ----------------------------------------------------------------------------------------------
    async def entity_changed(self, node: "CyncDevice", sub_id: int, extra: Optional[Dict[str, Any]] = None) -> None:
        entity = node.entities.get(sub_id)
        if entity is None or not self.clients:
            return
        state = st.entity_snapshot(node, entity)
        if extra:
            state.update(extra)
        await self._broadcast(
            {"type": "event", "event": "state_changed", "device_id": node.id, "sub_id": sub_id, "state": state}
        )

    async def availability_changed(self, node: "CyncDevice", online: bool) -> None:
        await self._broadcast(
            {"type": "event", "event": "availability_changed", "device_id": node.id, "online": bool(online)}
        )

    async def bridge_status(self, key: str, value: Any) -> None:
        self.bridge[key] = value
        await self._broadcast({"type": "event", "event": "bridge_status", "key": key, "value": value})

    async def _broadcast(self, msg: Dict[str, Any]) -> None:
        for client in list(self.clients):
            if not await client.send(msg):
                self.clients.discard(client)

    # ---- HTTP / WebSocket ---------------------------------------------------------------------------------------
    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "version": CYNC_VERSION, "api": API_VERSION})

    def _token_ok(self, token: Any) -> bool:
        return isinstance(token, str) and hmac.compare_digest(token.encode(), self._token)

    async def _ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        peer = request.remote or "?"
        lp = f"{self.lp}{peer}:"
        ws = web.WebSocketResponse(heartbeat=30.0, max_msg_size=MAX_MESSAGE_BYTES)
        await ws.prepare(request)
        try:
            first = await asyncio.wait_for(ws.receive(), timeout=AUTH_TIMEOUT)
        except asyncio.TimeoutError:
            await ws.close(code=4001, message=b"auth timeout")
            return ws
        msg = self._decode(first)
        if not msg or msg.get("type") != "auth" or not self._token_ok(msg.get("token")):
            logger.warning(f"{lp} rejected a client with a missing or wrong token")
            await ws.send_json({"type": "auth_invalid"})
            await ws.close(code=4003, message=b"auth failed")
            return ws

        client = _Client(ws, peer)
        await client.send({"type": "auth_ok", "version": CYNC_VERSION, "api": API_VERSION})
        self.clients.add(client)
        logger.info(f"{lp} client connected ({len(self.clients)} total)")
        try:
            async for raw in ws:
                if raw.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
                req = self._decode(raw)
                if req is None:
                    await client.send({"type": "result", "id": None, "success": False,
                                       "error": {"code": "invalid", "message": "expected a JSON object"}})
                    continue
                # requests run concurrently: a command waiting for its device ACK must not hold up the others
                task = asyncio.create_task(self._handle_request(client, req), name=f"api-request-{peer}")
                self._request_tasks.add(task)
                task.add_done_callback(self._request_tasks.discard)
        finally:
            self.clients.discard(client)
            logger.info(f"{lp} client disconnected ({len(self.clients)} left)")
        return ws

    @staticmethod
    def _decode(raw) -> Optional[Dict[str, Any]]:
        if raw.type != WSMsgType.TEXT:
            return None
        try:
            data = json.loads(raw.data)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def _handle_request(self, client: _Client, req: Dict[str, Any]) -> None:
        req_id = req.get("id")
        try:
            result = await self._dispatch(req)
        except ApiError as e:
            await client.send({"type": "result", "id": req_id, "success": False,
                               "error": {"code": e.code, "message": e.message}})
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(f"{self.lp} request {req.get('type')!r} failed")
            await client.send({"type": "result", "id": req_id, "success": False,
                               "error": {"code": "internal", "message": "internal error, see the bridge log"}})
        else:
            await client.send({"type": "result", "id": req_id, "success": True, "result": result})

    async def _dispatch(self, req: Dict[str, Any]) -> Any:
        kind = req.get("type")
        if kind == "ping":
            return "pong"
        if kind == "get_snapshot":
            return self.snapshot()
        if kind == "command":
            return await self.command(req)
        if kind in ("export_status", "export_request_code", "export_login", "export_run"):
            return await self.export(kind, req)
        raise ApiError("unknown_type", f"unknown request type {kind!r}")

    # ---- export from the Cync cloud -----------------------------------------------------------------------------
    @staticmethod
    def _text(req: Dict[str, Any], key: str) -> str:
        value = req.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ApiError("invalid", f"{key} is required")
        return value.strip() if key != "password" else value

    async def export(self, kind: str, req: Dict[str, Any]) -> Dict[str, Any]:
        """Device export without the export web page. The password and the code are passed on, never logged."""
        if self.cloud is None:
            raise ApiError("not_supported", "export is off on this bridge (set CYNC_SECRET_KEY)")
        try:
            if kind == "export_status":
                return {"logged_in": bool(await self.cloud.check_token()), "has_config": self.server is not None}
            if kind == "export_request_code":
                if not await self.cloud.request_otp(email=self._text(req, "email")):
                    raise ApiError("cloud_error", "the Cync cloud did not send a code; check the email address")
                return {"code_sent": True}
            if kind == "export_login":
                email, password, code = self._text(req, "email"), self._text(req, "password"), self._text(req, "code")
                if not re.fullmatch(r"[0-9]{4,10}", code):
                    raise ApiError("invalid", "the code must be 4-10 digits")
                if not await self.cloud.send_otp(code, email=email, password=password):
                    raise ApiError("login_failed", "sign-in failed: check the email, password and code")
            elif not await self.cloud.check_token():  # export_run
                raise ApiError("login_required", "no saved Cync login, sign in first")
            if not await self.cloud.export_config_file():
                raise ApiError("export_failed", "the export failed, see the bridge log")
        except _CLOUD_ERRORS as e:
            logger.error(f"{self.lp} {kind} failed: {e!r}")
            raise ApiError("cloud_error", str(e) or type(e).__name__) from None
        restarting = self._schedule_restart()
        return {"exported": True, "restarting": restarting}

    def _schedule_restart(self) -> bool:
        """Restart the bridge so it loads the new device list (the container's restart policy brings it back)."""
        if self.on_new_config is None:
            return False
        if self._restart_task is None or self._restart_task.done():
            async def _later():
                await asyncio.sleep(RESTART_DELAY)
                logger.info(f"{self.lp} new device list exported, restarting the bridge to load it")
                await self.on_new_config()

            self._restart_task = asyncio.create_task(_later(), name="local_api_restart")
        return True

    # ---- snapshot -----------------------------------------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        return {
            "bridge": {
                "id": str(g.uuid) if g.uuid else None,
                "version": CYNC_VERSION,
                "api": API_VERSION,
                **self.bridge,
                "has_config": self.server is not None,
                "can_export": self.cloud is not None,
            },
            "devices": [self.describe(node) for node in self.server.node_devices.values()] if self.server else [],
        }

    @staticmethod
    def describe(node: "CyncDevice") -> Dict[str, Any]:
        kind = st.entity_kind(node)
        info = device_type_map.get(node.type)
        caps: Dict[str, Any] = {}
        if kind == "light":
            # dimmable defaults to True in model_info; a type it does not know yet is treated the same way
            dimmable = bool(getattr(getattr(node.metadata, "capabilities", None), "dimmable", True))
            caps["brightness"] = dimmable
            caps["color_temp"] = bool(node.supports_temperature)
            caps["rgb"] = bool(node.supports_rgb)
            if node.supports_temperature:
                caps["min_kelvin"], caps["max_kelvin"] = st.kelvin_range(node)
            if node.supports_rgb:
                caps["effects"] = effect_names(dynamic=has_capability(node, "dynamic"))
        elif kind == "fan":
            caps["presets"] = [s.value for s in FanSpeed]
        caps["motion"] = bool(has_capability(node, "motion"))
        return {
            "device_id": node.id,
            "home_id": node.home_id,
            "name": node.name,
            "type": node.type,
            "model": info.model_string if info is not None else None,
            "kind": kind,
            "mac": node.mac or None,
            "wifi_mac": None if getattr(node, "bt_only", False) else (node.wifi_mac or None),
            "firmware": _fw_string(node.version),
            "online": bool(node.online),
            "capabilities": caps,
            "entities": [
                {"sub_id": sub_id, "name": entity.name, "state": st.entity_snapshot(node, entity)}
                for sub_id, entity in sorted(node.entities.items())
            ],
        }

    # ---- commands -----------------------------------------------------------------------------------------------
    async def command(self, req: Dict[str, Any]) -> Dict[str, Any]:
        device_id = req.get("device_id")
        if self.server is None:
            raise ApiError("not_found", "the bridge has no device list yet; run an export first")
        node = self.server.node_devices.get(device_id) if isinstance(device_id, int) else None
        if node is None:
            raise ApiError("not_found", f"no device {device_id!r}")
        sub_id = req.get("sub_id", 0)
        if sub_id not in node.entities:
            raise ApiError("not_found", f"device {device_id} has no entity {sub_id!r}")
        action = req.get("action")
        kind = st.entity_kind(node)
        sinks = self.server.sinks
        sent: List[Optional[asyncio.Future]] = []

        if action == "turn_off":
            sent.append(await node.set_power(0, sub_id))
        elif action == "turn_on":
            sent.extend(await self._turn_on(node, sub_id, kind, req))
        elif action == "set_fan":
            if kind != "fan":
                raise ApiError("not_supported", f"device {device_id} is not a fan")
            if "preset" in req:
                try:
                    speed = FanSpeed(req["preset"])
                except ValueError:
                    raise ApiError("invalid", f"preset must be one of {[s.value for s in FanSpeed]}") from None
                perc = speed.to_perc()
                cb = partial(sinks.update_fan_speed, node, speed)
            else:
                perc = _int_in(req.get("percentage"), 0, 100, "percentage")
                cb = partial(sinks.update_fan_percent, node, perc)
            sent.append(await node.set_brightness(perc, callback=cb))
        else:
            raise ApiError("invalid", f"unknown action {action!r}")

        futures = [f for f in sent if f is not None]
        if not futures:
            raise ApiError("no_bridge", "no connected Cync device could relay the command")
        try:
            await asyncio.wait_for(asyncio.gather(*futures), timeout=self.command_timeout)
        except asyncio.TimeoutError:
            raise ApiError("timeout", f"no ACK from the mesh within {self.command_timeout:g}s") from None
        return {"acked": True}

    async def _turn_on(self, node: "CyncDevice", sub_id: int, kind: str, req: Dict[str, Any]) -> List[Optional[asyncio.Future]]:
        """Mirror the MQTT JSON command path: brightness + colour go in ONE packet (except Sol lamps).
        Everything is validated before the first packet goes out."""
        if kind != "light":
            if any(req.get(k) is not None for k in ("brightness", "kelvin", "rgb", "effect")):
                raise ApiError("not_supported", f"device {node.id} only switches on and off")
            return [await node.set_power(1, sub_id)]

        bri = _int_in(req["brightness"], 0, 100, "brightness") if req.get("brightness") is not None else None
        effect = req.get("effect")
        kelvin = rgb = None
        if effect is not None:
            if not node.supports_rgb or not isinstance(effect, str) or effect_command(effect, node.type) is None:
                raise ApiError("not_supported", f"device {node.id} has no effect {effect!r}")
            return [await node.set_lightshow(effect, sub_id)]
        if req.get("kelvin") is not None:
            if not node.supports_temperature:
                raise ApiError("not_supported", f"device {node.id} has no tunable white")
            kelvin = _int_in(req["kelvin"], 1000, 10000, "kelvin")
        elif req.get("rgb") is not None:
            if not node.supports_rgb:
                raise ApiError("not_supported", f"device {node.id} has no RGB")
            raw = req["rgb"]
            if not isinstance(raw, list) or len(raw) != 3:
                raise ApiError("invalid", "rgb must be [r, g, b]")
            rgb = tuple(_int_in(c, 0, 255, "rgb channel") for c in raw)

        sol = bool(getattr(node, "is_sol_lamp", False))
        combo = bri if bri is not None and not sol else None
        sent: List[Optional[asyncio.Future]] = []
        if bri is None:
            # like {"state": "ON", ...} over MQTT: switch on, then apply any colour
            sent.append(await node.set_power(1, sub_id))
        elif combo is None and (kelvin is not None or rgb is not None):
            sent.append(await node.set_brightness(bri, sub_id))  # Sol lamps: brightness in its own packet
        if kelvin is not None:
            sent.append(await node.set_temperature(st.kelvin2cync(kelvin, node), sub_id, bri=combo))
        elif rgb is not None:
            sent.append(await node.set_rgb(*rgb, sub_id, bri=combo))
        elif bri is not None:
            sent.append(await node.set_brightness(bri, sub_id))
        return sent
