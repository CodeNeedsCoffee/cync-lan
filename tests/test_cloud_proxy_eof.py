"""When the Cync cloud closes the proxied connection, the cloud->device proxy task ends instead of spinning.

_cloud_proxy_task looped on `if not data: pass`: after EOF every read() returns b"" at once, so the task spun at 100% CPU
for as long as the session lived.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from cync_lan.devices.proxy import ProxyMixin


class EofReader:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.reads = 0

    async def read(self, n):
        self.reads += 1
        await asyncio.sleep(0)  # yield like a real stream, so a spinning loop can be timed out instead of hanging
        if self.reads > 1000:
            raise AssertionError("still reading after EOF")
        return self.chunks.pop(0) if self.chunks else b""


def session(reader):
    return SimpleNamespace(
        lp="t:", ip_address="10.0.0.5", cloud_reader=reader, writer=SimpleNamespace(write=MagicMock(), drain=AsyncMock()),
        mitm_logger=MagicMock(), mitm_bytes_from_cloud=0, proxy_last_packet_ts=0.0,
    )


async def test_task_finishes_on_cloud_eof():
    reader = EofReader([b"\x01\x02"])
    s = session(reader)
    await asyncio.wait_for(ProxyMixin._cloud_proxy_task(s), timeout=1.0)
    assert reader.reads == 2  # one chunk, then the EOF read that ends it
    s.writer.write.assert_called_once_with(b"\x01\x02")
