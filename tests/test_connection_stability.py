"""Connection stability: timeouts, busy Maya, and competing server versions."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from maya_mcp_server.bootstrap import get_helper_module_code
from maya_mcp_server.client import (
    HELPER_REVISION,
    MayaClient,
    MayaQtClient,
    MayaTimeoutError,
)
from maya_mcp_server.session_manager import _BUSY_PRUNE_LIMIT, SessionManager
from maya_mcp_server.types import CommandResponse, PortType


async def _qt_server(reader, writer):
    while True:
        try:
            size = int.from_bytes(await reader.readexactly(4), "big")
            request = json.loads(await reader.readexactly(size))
        except (asyncio.IncompleteReadError, ConnectionError):
            break
        code = request["params"]["code"]
        if code == "slow":
            await asyncio.sleep(0.5)
        body = json.dumps({"id": request["id"], "result": code, "error": None}).encode()
        writer.write(len(body).to_bytes(4, "big") + body)
    writer.close()


async def _native_server(reader, writer):
    while line := await reader.readline():
        code = line.decode().strip()
        if code == "slow":
            await asyncio.sleep(0.5)
        writer.write(json.dumps({"result": code, "error": None}).encode() + b"\n\x00")
    writer.close()


@pytest.mark.parametrize(
    ("handler", "cls"), [(_qt_server, MayaQtClient), (_native_server, MayaClient)]
)
@pytest.mark.parametrize("cancel", [False, True])
async def test_next_request_after_an_abandoned_one_gets_its_own_reply(handler, cls, cancel):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    client = cls("127.0.0.1", server.sockets[0].getsockname()[1], timeout=0.2)
    await client.connect()

    def send(code):
        if cls is MayaQtClient:
            return client._send_receive("execute", {"code": code})
        return client._send_receive(code)

    try:
        if cancel:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(send("slow"), timeout=0.05)
        else:
            with pytest.raises(MayaTimeoutError):
                await send("slow")
        assert (await send("next")).result == "next"
    finally:
        await client.disconnect()
        server.close()


async def test_busy_session_survives_until_the_limit():
    manager = SessionManager()
    client = AsyncMock()
    client.ping.return_value = False
    client.timed_out = True
    manager._sessions["127.0.0.1:50000"] = client
    for _ in range(_BUSY_PRUNE_LIMIT - 1):
        await manager._prune_dead_sessions()
    assert manager.session_count == 1
    await manager._prune_dead_sessions()
    assert manager.session_count == 0


@pytest.mark.parametrize(("installed", "overwrites"), [("newer", False), ("older-sha", True)])
async def test_older_server_keeps_a_newer_helper(installed, overwrites):
    client = MayaClient()
    client._port_type = PortType.PYTHON
    replies = {client.CHECK_BOOTSTRAP: "True", client.CHECK_MODULE_SHA: installed}
    sent = []

    async def fake(method, params=None, raise_on_error=True):
        sent.append(method)
        return CommandResponse(result=replies.get(method, {}), error=None)

    client._send_receive = fake
    await client._bootstrap()
    assert any(m.startswith("create_module(") for m in sent) is overwrites


@pytest.mark.parametrize(("revision", "expected"), [(HELPER_REVISION + 1, "newer"), (0, "abc")])
def test_revision_query_as_maya_evaluates_it(monkeypatch, revision, expected):
    helper = SimpleNamespace(_mcp_revision=revision, _mcp_source_sha="abc")
    monkeypatch.setitem(sys.modules, "maya_mcp", helper)
    assert eval(MayaClient.CHECK_MODULE_SHA) == expected


def test_helper_change_requires_a_revision_bump():
    """Failing here: bump client.HELPER_REVISION, then update both values."""
    digest = hashlib.sha256(get_helper_module_code().encode()).hexdigest()[:16]
    assert (HELPER_REVISION, digest) == (1, "f2d42bf769187c97")
