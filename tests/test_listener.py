import asyncio

import pytest

from ssh_open import listener as listener_module
from ssh_open.listener import Listener, extract_localhost_ports
from ssh_open.protocol import OpenRequest, OpenResponse, PingRequest


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:8080/", [8080]),
        ("http://127.0.0.1:3000/cb", [3000]),
        ("https://auth.example.com/?redirect_uri=http://localhost:8123/cb", [8123]),
        ("http://localhost/", []),
        ("https://example.com:8443/", []),
        ("http://localhost:99999/", []),  # invalid port must not raise
    ],
)
def test_extract_localhost_ports(url, expected):
    assert extract_localhost_ports(url) == expected


async def _send(port: int, data: bytes) -> OpenResponse:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(data)
    await writer.drain()
    raw = await reader.readline()
    writer.close()
    await writer.wait_closed()
    return OpenResponse.deserialize(raw)


async def _roundtrip(data: bytes) -> tuple[Listener, OpenResponse]:
    listener = Listener(host="example-host", port=0)
    await listener.start()
    task = asyncio.create_task(listener.serve())
    try:
        return listener, await _send(listener.port, data)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.fixture
def opened(monkeypatch):
    urls: list[str] = []
    monkeypatch.setattr(listener_module, "open_url_on_host", urls.append)
    return urls


def test_listener_opens_url(opened):
    url = "https://example.com/"
    listener, response = asyncio.run(_roundtrip(OpenRequest(url=url).serialize()))

    assert listener.port != 0
    assert response.success is True
    assert response.forwarded_ports == []
    assert opened == [url]


def test_listener_rejects_garbage(opened):
    _, response = asyncio.run(_roundtrip(b"not json\n"))

    assert response.success is False
    assert response.error
    assert opened == []


def test_listener_answers_ping(opened):
    _, response = asyncio.run(_roundtrip(PingRequest().serialize()))

    # find-sock greps for this exact substring.
    assert b'"success": true' in response.serialize()
    assert response.success is True
    assert opened == []


class _FakeProc:
    def __init__(self, returncode=None, stderr=b""):
        self.returncode = returncode
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_data(stderr)
        self.stderr.feed_eof()
        self._done = asyncio.Event()
        if returncode is not None:
            self._done.set()

    async def wait(self):
        await self._done.wait()
        return self.returncode

    def terminate(self):
        self.returncode = -15
        self._done.set()


def _run_tunnel(monkeypatch, returncode=None, stderr=b"", timeout: float = 0.05):
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        return _FakeProc(returncode, stderr)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    async def main():
        manager = listener_module.TunnelManager(timeout, "example-host")
        await manager.forward_port(8080)
        await manager._tunnels[8080]
        return manager

    return asyncio.run(main()), calls


def test_tunnel_does_not_touch_the_terminal(monkeypatch):
    manager, calls = _run_tunnel(monkeypatch)

    [(args, kwargs)] = calls
    assert "-n" in args
    assert args[args.index("-L") + 1] == "8080:localhost:8080"
    assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
    assert kwargs["stdout"] == asyncio.subprocess.DEVNULL
    assert kwargs["stderr"] == asyncio.subprocess.PIPE
    assert manager._tunnels == {}


def test_tunnel_timeout_is_not_a_warning(monkeypatch, caplog):
    caplog.set_level("DEBUG")
    _run_tunnel(monkeypatch, stderr=b"Killed by signal 15.")

    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    assert "Tunnel for port 8080 closed." in caplog.text


def test_tunnel_failure_is_a_warning(monkeypatch, caplog):
    _run_tunnel(
        monkeypatch, returncode=255, stderr=b"bind [127.0.0.1]:8080: Address in use"
    )

    [warning] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "Address in use" in warning.getMessage()
