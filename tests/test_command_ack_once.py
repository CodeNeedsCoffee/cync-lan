"""A command broadcast through several bridges runs its state callback once, on the first ACK.

send_command() stored the SAME ControlMessageCallback in every bridge's control dict and overwrote its id/message on each
loop pass. Each bridge ACKs, so the callback (the state publish) ran once per bridge, and every entry carried the last
bridge's message id. The local API also needs to know when a command was ACKed: send_command returns a future for that.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cync_lan.devices import device as device_mod
from cync_lan.structs import ControlMessageCallback


def bridge(name, msg_id):
    return SimpleNamespace(
        name=name, ready_to_control=True, mitm_mode=False, queue_id=b"\x00\x00\x00\x01", ip_address=name,
        node=SimpleNamespace(id=0), messages=SimpleNamespace(control={}), write=AsyncMock(),
        get_ctrl_msg_id_bytes=lambda: [msg_id],
    )


async def _ack(b):
    """What the 0x73 ACK handler does for a successful control reply."""
    for msg_id in list(b.messages.control):
        msg = b.messages.control.pop(msg_id)
        if callable(msg.callback):
            await msg.callback()


async def _send(monkeypatch, pool, calls):
    monkeypatch.setattr(device_mod, "CYNC_CMD_BROADCASTS", len(pool))
    monkeypatch.setattr(device_mod.g, "ncync_server", SimpleNamespace(get_dev_tcp_pool=AsyncMock(return_value=pool)))

    async def cb():
        calls.append(1)

    m_cb = ControlMessageCallback(msg_id=0, message=None, sent_at=0.0, callback=cb)
    target = SimpleNamespace(id=4, tcp_session=None)
    return await device_mod.CyncDevice.send_command(target, 0xD0, 0x0D, 0, bytes([0x11, 0x02, 1, 0, 0]), m_cb, "t:")


async def test_callback_runs_once_when_every_bridge_acks(monkeypatch):
    pool = [bridge("a", 0x11), bridge("b", 0x22)]
    calls = []
    await _send(monkeypatch, pool, calls)
    for b in pool:
        await _ack(b)
    assert calls == [1]


async def test_each_bridge_keeps_its_own_message_id(monkeypatch):
    pool = [bridge("a", 0x11), bridge("b", 0x22)]
    await _send(monkeypatch, pool, [])
    assert [(k, v.id) for b in pool for k, v in b.messages.control.items()] == [(0x11, 0x11), (0x22, 0x22)]


async def test_send_returns_a_future_resolved_by_the_first_ack(monkeypatch):
    pool = [bridge("a", 0x11), bridge("b", 0x22)]
    acked = await _send(monkeypatch, pool, [])
    assert isinstance(acked, asyncio.Future) and not acked.done()
    await _ack(pool[1])
    assert acked.done() and acked.result() is True
    await _ack(pool[0])  # a late second ACK must not raise InvalidStateError


async def test_nothing_sent_returns_none(monkeypatch):
    monkeypatch.setattr(device_mod.g, "ncync_server", SimpleNamespace(get_dev_tcp_pool=AsyncMock(return_value=[])))
    m_cb = ControlMessageCallback(msg_id=0, message=None, sent_at=0.0, callback=None)
    target = SimpleNamespace(id=4, tcp_session=None)
    assert await device_mod.CyncDevice.send_command(target, 0xD0, 0x0D, 0, b"\x11\x02\x01\x00\x00", m_cb, "t:") is None
