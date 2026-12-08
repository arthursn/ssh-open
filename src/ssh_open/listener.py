import asyncio
import contextlib
import logging
import subprocess
import sys
from urllib.parse import parse_qs, urlparse

from .protocol import OpenResponse, PingRequest, deserialize_request

log = logging.getLogger(__name__)


def extract_localhost_ports(url: str) -> list[int]:
    """Parse a URL and find any localhost ports referenced in it."""
    ports = set()

    def check_url(u: str):
        try:
            parsed = urlparse(u)
            # Direct localhost URL
            if parsed.hostname in ("localhost", "127.0.0.1") and parsed.port:
                ports.add(parsed.port)
            # Scan query parameters for nested localhost URLs
            for values in parse_qs(parsed.query).values():
                for value in values:
                    check_url(value)
        except ValueError:
            # Malformed URL (e.g. invalid port); nothing to extract from it.
            return

    check_url(url)
    return list(ports)


def open_url_on_host(url: str) -> None:
    """Open a URL using the host OS default browser."""
    if sys.platform == "win32":
        import os

        os.startfile(url)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", url])
    else:
        subprocess.Popen(["xdg-open", url])


class TunnelManager:
    def __init__(self, timeout: float, ssh_host: str):
        self.timeout = timeout
        self.ssh_host = ssh_host
        # port -> asyncio.Task
        self._tunnels: dict[int, asyncio.Task] = {}

    async def forward_port(self, port: int) -> None:
        if port in self._tunnels and not self._tunnels[port].done():
            log.info(f"Port {port} already forwarded, resetting timer.")
            old = self._tunnels[port]
            old.cancel()
            # Wait for the old tunnel to release the port before rebinding it.
            with contextlib.suppress(asyncio.CancelledError):
                await old

        self._tunnels[port] = asyncio.create_task(self._tunnel_with_timeout(port))

    async def _tunnel_with_timeout(self, port: int) -> None:
        log.info(f"Opening forward tunnel for port {port} (timeout: {self.timeout}s)")
        # The tunnel shares the user's terminal with the interactive session:
        # keep it off stdin/stdout and capture stderr so it can't print over it.
        proc = await asyncio.create_subprocess_exec(
            "ssh",
            "-n",  # stdin from /dev/null
            "-N",  # no remote command
            "-o",
            "LogLevel=ERROR",
            "-o",
            "ExitOnForwardFailure=yes",
            "-L",
            f"{port}:localhost:{port}",
            self.ssh_host,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        terminated = False
        try:
            await asyncio.wait_for(proc.wait(), timeout=self.timeout)
        except TimeoutError:
            log.info(f"Tunnel timeout reached for port {port}, closing.")
        finally:
            # Process may have already exited.
            if proc.returncode is None:
                terminated = True
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
            if self._tunnels.get(port) is asyncio.current_task():
                self._tunnels.pop(port)
            await self._log_tunnel_exit(port, proc, terminated)

    @staticmethod
    async def _log_tunnel_exit(
        port: int, proc: asyncio.subprocess.Process, terminated: bool
    ) -> None:
        stderr = b""
        with contextlib.suppress(Exception):
            if proc.stderr is not None:
                stderr = await asyncio.wait_for(proc.stderr.read(), timeout=5)
            await asyncio.wait_for(proc.wait(), timeout=5)
        message = stderr.decode(errors="replace").strip()
        if not terminated and proc.returncode:
            # The tunnel died on its own (e.g. port already in use): surface it.
            detail = f": {message}" if message else ""
            log.warning(
                f"Tunnel for port {port} exited with code {proc.returncode}{detail}"
            )
        else:
            if message:
                log.debug(f"Tunnel for port {port} stderr: {message}")
            log.info(f"Tunnel for port {port} closed.")


class Listener:
    def __init__(
        self,
        host: str,
        port: int = 0,  # 0 = let the OS pick a free port
        timeout: int = 30,
    ):
        self.host: str = host
        self.port: int = port
        self.timeout: int = timeout
        self.tunnel_manager = TunnelManager(self.timeout, self.host)

    async def handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        addr = writer.get_extra_info("peername")
        log.debug(f"Connection from {addr}")
        try:
            raw = await reader.readline()
            if not raw:
                return

            request = deserialize_request(raw)
            if isinstance(request, PingRequest):
                log.debug("Received ping")
                writer.write(OpenResponse(success=True, forwarded_ports=[]).serialize())
                await writer.drain()
                return

            log.info(f"Received URL: {request.url}")

            ports = extract_localhost_ports(request.url)
            log.info(f"Detected localhost ports: {ports}")

            for port in ports:
                await self.tunnel_manager.forward_port(port)

            open_url_on_host(request.url)

            response = OpenResponse(success=True, forwarded_ports=ports)
            writer.write(response.serialize())
            await writer.drain()

        except Exception as e:
            log.exception("Error handling request")
            response = OpenResponse(success=False, forwarded_ports=[], error=str(e))
            writer.write(response.serialize())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def start(self) -> None:
        """Bind the server socket. If port is 0, the OS picks a free port."""
        self._server = await asyncio.start_server(
            self.handle_client,
            host="127.0.0.1",
            port=self.port,
        )
        self.port = self._server.sockets[0].getsockname()[1]
        addrs = ", ".join(str(s.getsockname()) for s in self._server.sockets)
        log.info(f"Listening on {addrs}")

    async def serve(self) -> None:
        async with self._server:
            await self._server.serve_forever()

    async def run(self) -> None:
        await self.start()
        await self.serve()
