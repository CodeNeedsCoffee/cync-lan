"""Client for the cync-lan local WebSocket API (docs/api.md). No Home Assistant imports, so it can be tested alone."""
from __future__ import annotations

import asyncio
import itertools
import logging
from typing import Any, Callable, Dict, Optional

import aiohttp

_LOGGER = logging.getLogger(__name__)

API_VERSION = 1
REQUEST_TIMEOUT = 15.0
RECONNECT_DELAYS = (1, 2, 5, 10, 30, 60)


class CyncLanError(Exception):
    """Could not talk to the bridge."""


class CyncLanAuthError(CyncLanError):
    """The bridge rejected the token."""


class CyncLanCommandError(CyncLanError):
    """The bridge answered a request with an error."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class CyncLanClient:
    """One WebSocket connection to the bridge, with automatic reconnect.

    ``on_snapshot(snapshot)`` runs after every (re)connect with the full device list;
    ``on_event(event)`` for each pushed event; ``on_connection(connected)`` when the link goes up or down.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        token: str,
        on_snapshot: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_connection: Optional[Callable[[bool], None]] = None,
    ):
        self._session = session
        self.url = f"http://{host}:{port}/api/ws"
        self._token = token
        self.on_snapshot = on_snapshot
        self.on_event = on_event
        self.on_connection = on_connection
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._ids = itertools.count(1)
        self._pending: Dict[int, asyncio.Future] = {}
        self._reader: Optional[asyncio.Task] = None
        self._runner: Optional[asyncio.Task] = None
        self._closing = False
        self.bridge_version: Optional[str] = None

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed

    # ---- connection ---------------------------------------------------------------------------------------------
    async def connect(self) -> Dict[str, Any]:
        """Open the socket, authenticate and return the snapshot. Raises CyncLanAuthError / CyncLanError."""
        try:
            ws = await self._session.ws_connect(self.url, heartbeat=30, timeout=aiohttp.ClientWSTimeout(ws_close=10))
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as err:
            raise CyncLanError(f"cannot reach {self.url}: {err}") from err
        try:
            await ws.send_json({"type": "auth", "token": self._token})
            reply = await asyncio.wait_for(ws.receive_json(), timeout=REQUEST_TIMEOUT)
        except (aiohttp.ClientError, asyncio.TimeoutError, TypeError, ValueError) as err:
            await ws.close()
            raise CyncLanError(f"no auth reply from the bridge: {err!r}") from err
        if reply.get("type") == "auth_invalid":
            await ws.close()
            raise CyncLanAuthError("the bridge rejected the API token")
        if reply.get("type") != "auth_ok":
            await ws.close()
            raise CyncLanError(f"unexpected auth reply {reply!r}")
        if reply.get("api") != API_VERSION:
            _LOGGER.warning("cync-lan bridge speaks API %s, this integration expects %s", reply.get("api"), API_VERSION)
        self.bridge_version = reply.get("version")
        self._ws = ws
        self._reader = asyncio.create_task(self._read_loop(ws), name="cync_lan-reader")
        try:
            snapshot = await self.request({"type": "get_snapshot"})
        except CyncLanError:
            await ws.close()
            await asyncio.gather(self._reader, return_exceptions=True)
            raise
        if self.on_connection:
            self.on_connection(True)
        if self.on_snapshot:
            self.on_snapshot(snapshot)
        return snapshot

    def start(self) -> None:
        """Keep the connection up in the background (call after a successful connect())."""
        if self._runner is None or self._runner.done():
            self._runner = asyncio.create_task(self._keep_connected(), name="cync_lan-keepalive")

    async def _keep_connected(self) -> None:
        attempt = 0
        while not self._closing:
            if self._reader is not None:
                await asyncio.gather(self._reader, return_exceptions=True)
            if self._closing:
                return
            delay = RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS) - 1)]
            await asyncio.sleep(delay)
            try:
                await self.connect()
            except CyncLanAuthError:
                _LOGGER.error("cync-lan bridge rejected the token; reconfigure the integration")
                return
            except CyncLanError as err:
                attempt += 1
                _LOGGER.debug("reconnect to cync-lan failed (%s), retrying", err)
                self._reader = None
            else:
                if attempt:
                    _LOGGER.info("reconnected to the cync-lan bridge")
                attempt = 0

    async def close(self) -> None:
        self._closing = True
        for task in (self._runner, self._reader):
            if task is not None and not task.done():
                task.cancel()
        if self._ws is not None:
            await self._ws.close()
        tasks = [t for t in (self._runner, self._reader) if t is not None]
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _read_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        try:
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                        break
                    continue
                try:
                    data = msg.json()
                except ValueError:
                    _LOGGER.debug("ignoring non-JSON frame from cync-lan")
                    continue
                if data.get("type") == "result":
                    fut = self._pending.pop(data.get("id"), None)
                    if fut is not None and not fut.done():
                        fut.set_result(data)
                elif data.get("type") == "event" and self.on_event:
                    try:
                        self.on_event(data)
                    except Exception:  # an entity bug must not kill the connection
                        _LOGGER.exception("error handling cync-lan event %s", data.get("event"))
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(CyncLanError("connection to the bridge was lost"))
            self._pending.clear()
            if self._ws is ws:
                self._ws = None
            if not self._closing and self.on_connection:
                self.on_connection(False)

    # ---- requests -----------------------------------------------------------------------------------------------
    async def request(self, msg: Dict[str, Any], timeout: float = REQUEST_TIMEOUT) -> Any:
        ws = self._ws
        if ws is None or ws.closed:
            raise CyncLanError("not connected to the cync-lan bridge")
        req_id = next(self._ids)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await ws.send_json({**msg, "id": req_id})
            reply = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as err:
            raise CyncLanError(f"the bridge did not answer {msg.get('type')!r}") from err
        except (aiohttp.ClientError, ConnectionResetError) as err:
            raise CyncLanError(f"sending to the bridge failed: {err}") from err
        finally:
            self._pending.pop(req_id, None)
        if not reply.get("success"):
            error = reply.get("error") or {}
            raise CyncLanCommandError(error.get("code", "unknown"), error.get("message", ""))
        return reply.get("result")

    async def command(self, device_id: int, sub_id: int, action: str, **fields: Any) -> None:
        payload = {k: v for k, v in fields.items() if v is not None}
        await self.request({"type": "command", "device_id": device_id, "sub_id": sub_id, "action": action, **payload})
