"""Minimal loopback HTTP/1.1 server for fetcher tests.

Serves canned responses and records every request. Route values may be a
single Route or a list consumed one per request (for a response that fails
before it succeeds). A Route may set chunk_delay to dribble its body one
chunk at a time, which lets a test prove the crawl deadline bounds a
trickling response.
"""
import asyncio
import ssl
import time
from dataclasses import dataclass, field

DEFAULT_BODY = b"<html><head><title>T</title></head><body><p>hello world content</p></body></html>"


@dataclass
class Exchange:
    target: str
    headers: dict[str, str]
    at: float


@dataclass
class Route:
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = DEFAULT_BODY
    chunk_delay: float = 0.0
    # Close the connection right after reading the request, before any response
    # headers, so the client sees a server disconnect mid-exchange.
    drop: bool = False


class LoopbackServer:
    def __init__(
        self,
        routes: dict[str, Route | list[Route]] | None = None,
        ssl_context: ssl.SSLContext | None = None,
        bind_host: str = "127.0.0.1",
    ) -> None:
        self.routes = routes if routes is not None else {"/": Route()}
        self.exchanges: list[Exchange] = []
        self.bytes_sent = 0
        self._ssl = ssl_context
        self._bind_host = bind_host
        self._server: asyncio.Server | None = None
        self.port = 0

    async def __aenter__(self) -> "LoopbackServer":
        self._server = await asyncio.start_server(self._handle, self._bind_host, 0, ssl=self._ssl)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = (await reader.readline()).decode()
            parts = request_line.split(" ")
            if len(parts) < 2:
                # A bare or truncated request line (an early connection close,
                # a stray probe) carries no target, so close quietly.
                return
            headers: dict[str, str] = {}
            while True:
                line = (await reader.readline()).decode()
                if line in ("\r\n", "\n", ""):
                    break
                name, _, value = line.partition(":")
                headers[name.strip().lower()] = value.strip()
            target = parts[1]
            self.exchanges.append(Exchange(target=target, headers=headers, at=time.monotonic()))
            entry = self.routes.get(target, Route(status=404, body=b"missing"))
            if isinstance(entry, list):
                # Consume one route per request, but hold on the last so a
                # short list keeps answering after it runs down.
                route = entry.pop(0) if len(entry) > 1 else entry[0]
            else:
                route = entry
            if route.drop:
                # The exchange is already recorded above, so a test can still
                # confirm the request arrived even with nothing sent back.
                return
            head = f"HTTP/1.1 {route.status} X\r\ncontent-length: {len(route.body)}\r\nconnection: close\r\n"
            if not any(k.lower() == "content-type" for k in route.headers):
                head += "content-type: text/html; charset=utf-8\r\n"
            for name, value in route.headers.items():
                head += f"{name}: {value}\r\n"
            writer.write(head.encode() + b"\r\n")
            await writer.drain()
            for start in range(0, len(route.body), 1024):
                chunk = route.body[start : start + 1024]
                writer.write(chunk)
                await writer.drain()
                self.bytes_sent += len(chunk)
                if route.chunk_delay:
                    await asyncio.sleep(route.chunk_delay)
        except (ConnectionResetError, BrokenPipeError, ssl.SSLError):
            pass
        finally:
            writer.close()
