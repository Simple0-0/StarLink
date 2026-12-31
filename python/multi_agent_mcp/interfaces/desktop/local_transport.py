"""Authenticate the local child on the exact TCP connection used by HTTPX.

A proof for a separate connection would allow a port replacement between
the health request and the first authorized request. The transport holds
no token, only a reference to the revocable process-bound authority.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import threading
from collections.abc import Callable, Iterator

import httpcore
import httpx


class ConsoleAuthority:
    def __init__(
        self, host: str, port: int, key: str, alive: Callable[[], bool]
    ) -> None:
        self.host = host
        self.port = port
        self._key = key
        self._alive = alive
        self._revoked = threading.Event()

    def revoke(self) -> None:
        self._revoked.set()
        self._key = ""

    def check(self) -> None:
        if self._revoked.is_set() or not self._alive():
            self.revoke()
            raise httpx.ConnectError("本机服务已退出，连接已失效。")

    def verify(self, stream: httpcore.NetworkStream) -> None:
        self.check()
        nonce = secrets.token_hex(32).encode("ascii")
        header = (
            b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\nX-StarLink-Parent-Challenge: "
            + nonce
            + b"\r\n\r\n"
        )
        stream.write(header, timeout=3)
        response = bytearray()

        def more():
            chunk = stream.read(8192, timeout=3)
            if not chunk or len(response) + len(chunk) > 16384:
                raise httpx.ConnectError("本机服务未提供有效的进程证明。")
            response.extend(chunk)

        while b"\r\n\r\n" not in response:
            more()
        head, _, body = bytes(response).partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        if not lines[0].startswith(b"HTTP/1.1 200 "):
            raise httpx.ConnectError("本机服务身份校验失败。")
        headers = {}
        for line in lines[1:]:
            k, sep, v = line.partition(b":")
            if not sep or k.lower() in headers:
                raise httpx.ConnectError("本机服务校验响应无效。")
            headers[k.lower()] = v.strip()
        self.check()
        expected = (
            hmac.new(
                self._key.encode("utf8"),
                b"starlink-parent-v1\0" + nonce,
                hashlib.sha256,
            )
            .hexdigest()
            .encode("ascii")
        )
        if not hmac.compare_digest(
            headers.get(b"x-starlink-parent-proof", b""), expected
        ):
            raise httpx.ConnectError("监听进程与本机启动的服务不符。")
        size = headers.get(b"content-length", b"")
        if (
            not size.isdigit()
            or len(size) > 4
            or b"transfer-encoding" in headers
            or headers.get(b"connection", b"").lower() == b"close"
        ):
            raise httpx.ConnectError("本机服务校验无法沿用当前连接。")
        response[:] = body
        while len(response) < int(size):
            more()
        if len(response) != int(size):
            raise httpx.ConnectError("本机服务校验响应边界无效。")
        self.check()


class _AuthenticatedSockets(httpcore.SyncBackend):
    def __init__(self, authority: ConsoleAuthority):
        self.authority = authority

    def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        self.authority.check()
        if (
            host != self.authority.host
            or port != self.authority.port
            or not ipaddress.ip_address(host).is_loopback
        ):
            raise httpx.ConnectError("本机控制连接拒绝非本实例地址。")
        stream = super().connect_tcp(host, port, timeout, local_address, socket_options)
        try:
            self.authority.verify(stream)
            return stream
        except BaseException:
            stream.close()
            raise


class _Stream(httpx.SyncByteStream):
    def __init__(self, response: httpcore.Response):
        self.response = response

    def __iter__(self) -> Iterator[bytes]:
        try:
            yield from self.response.iter_stream()
        except (
            httpcore.NetworkError,
            httpcore.ProtocolError,
            httpcore.TimeoutException,
        ) as exc:
            raise httpx.ReadError("本机服务流已断开。") from exc

    def close(self) -> None:
        self.response.close()


class LocalTransport(httpx.BaseTransport):
    def __init__(self, authority: ConsoleAuthority):
        self.authority = authority
        self.pool = httpcore.ConnectionPool(
            network_backend=_AuthenticatedSockets(authority), retries=0
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.authority.check()
        if request.url.scheme != "http":
            raise httpx.ConnectError("本机控制通道只使用已核验的回环连接。")
        message = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        try:
            result = self.pool.handle_request(message)
        except (
            httpcore.NetworkError,
            httpcore.ProtocolError,
            httpcore.TimeoutException,
        ) as exc:
            raise httpx.ConnectError("无法访问本次启动的本机服务。") from exc
        return httpx.Response(
            status_code=result.status,
            headers=result.headers,
            stream=_Stream(result),
            extensions=result.extensions,
        )

    def close(self) -> None:
        self.pool.close()
