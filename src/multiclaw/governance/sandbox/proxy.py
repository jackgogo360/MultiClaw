"""Loopback HTTP/CONNECT egress proxy enforcing domain allowlists and anti-SSRF DNS checks."""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


def _match_domain(hostname: str, pattern: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    pat = pattern.strip().lower().rstrip(".")
    if not host or not pat:
        return False
    if pat.startswith("*."):
        suffix = pat[2:]
        return host == suffix or host.endswith(f".{suffix}")
    return host == pat


class AllowlistEgressProxy:
    """Async forward HTTP / CONNECT proxy enforcing domain allowlist and public-IP anti-SSRF checks."""

    def __init__(
        self,
        allowed_domains: Sequence[str] = (),
        *,
        bind_host: str = "127.0.0.1",
        bind_port: int = 0,
        audit_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        from multiclaw.tools.network_policy import NetworkPolicy, NetworkPolicyError

        self.allowed_domains = tuple(d.strip().lower().rstrip(".") for d in allowed_domains if d.strip())
        self.bind_host = bind_host
        self.bind_port = bind_port
        self._audit_callback = audit_callback
        self._network_policy = NetworkPolicy(allow_private_networks=False)
        self._policy_error_cls = NetworkPolicyError
        self._server: asyncio.AbstractServer | None = None
        self._port: int | None = None
        self._thread: threading.Thread | None = None
        self._bg_loop: asyncio.AbstractEventLoop | None = None

    @property
    def proxy_url(self) -> str | None:
        if self._port is None:
            return None
        return f"http://{self.bind_host}:{self._port}"

    def is_domain_allowed(self, hostname: str) -> bool:
        if not self.allowed_domains:
            return False
        return any(_match_domain(hostname, pattern) for pattern in self.allowed_domains)

    async def validate_target(self, hostname: str, port: int) -> tuple[bool, str | None, str]:
        if not (1 <= port <= 65535):
            return False, None, "invalid target port"
        if not self.is_domain_allowed(hostname):
            return False, None, f"egress domain {hostname!r} is not in allowed_egress_domains"
        scheme = "https" if port == 443 else "http"
        try:
            await self._network_policy.validate_url(f"{scheme}://{hostname}:{port}/")
            infos = await asyncio.to_thread(
                socket.getaddrinfo,
                hostname,
                port,
                type=socket.SOCK_STREAM,
                proto=socket.IPPROTO_TCP,
            )
            self._network_policy._validate_resolved_addresses(hostname, port)
        except self._policy_error_cls as exc:
            return False, None, str(exc)
        except (OSError, socket.gaierror) as exc:
            return False, None, f"DNS resolution failed for {hostname!r}: {exc}"
        if not infos:
            return False, None, f"DNS resolution returned no addresses for {hostname!r}"
        return True, str(infos[0][4][0]), "allowed"

    async def start(self) -> str:
        if self._server is not None and self.proxy_url is not None:
            return self.proxy_url
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.bind_host,
            port=self.bind_port,
        )
        sockets = self._server.sockets
        if not sockets:
            raise RuntimeError("AllowlistEgressProxy failed to bind listening socket")
        self._port = int(sockets[0].getsockname()[1])
        return f"http://{self.bind_host}:{self._port}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        self._port = None

    def start_in_background(self, *, timeout: float = 5.0) -> str:
        if self.proxy_url is not None:
            return self.proxy_url
        ready = threading.Event()
        errors: list[BaseException] = []

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._bg_loop = loop
            try:
                loop.run_until_complete(self.start())
            except BaseException as exc:
                errors.append(exc)
                ready.set()
                loop.close()
                return
            ready.set()
            try:
                loop.run_forever()
            finally:
                loop.run_until_complete(self.stop())
                loop.close()

        self._thread = threading.Thread(target=_runner, name="multiclaw-egress-proxy", daemon=True)
        self._thread.start()
        if not ready.wait(timeout=timeout):
            raise TimeoutError("Timed out waiting for AllowlistEgressProxy startup")
        if errors:
            raise errors[0]
        assert self.proxy_url is not None
        return self.proxy_url

    def stop_sync(self, *, timeout: float = 5.0) -> None:
        if self._bg_loop is not None and self._bg_loop.is_running():
            self._bg_loop.call_soon_threadsafe(self._bg_loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
        self._bg_loop = None
        self._port = None

    def _emit_audit(self, *, method: str, target: str, decision: str, reason: str) -> None:
        if self._audit_callback is None:
            return
        try:
            self._audit_callback(
                {
                    "method": method,
                    "target": target,
                    "decision": decision,
                    "reason": reason,
                }
            )
        except Exception:
            logger.debug("Egress audit callback failed", exc_info=True)

    async def _send_error(self, writer: asyncio.StreamWriter, status: int, message: str) -> None:
        payload = (
            f"HTTP/1.1 {status} {message}\r\n"
            "Content-Type: text/plain\r\n"
            f"Content-Length: {len(message)}\r\n"
            "Connection: close\r\n\r\n"
            f"{message}"
        ).encode("utf-8")
        writer.write(payload)
        await writer.drain()
        writer.close()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            request_line_bytes = await asyncio.wait_for(reader.readline(), timeout=15.0)
            if not request_line_bytes:
                writer.close()
                return
            request_line = request_line_bytes.decode("latin-1").strip()
            parts = request_line.split(" ", 2)
            if len(parts) < 3:
                await self._send_error(writer, 400, "Bad Request")
                return
            method, target, version = parts

            headers: list[bytes] = []
            content_length = 0
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=15.0)
                if not line or line in (b"\r\n", b"\n"):
                    break
                decoded = line.decode("latin-1")
                if ":" in decoded:
                    name, val = decoded.split(":", 1)
                    lower_name = name.strip().lower()
                    if lower_name == "content-length":
                        try:
                            content_length = max(0, int(val.strip()))
                        except ValueError:
                            content_length = 0
                    if lower_name != "proxy-connection":
                        headers.append(line)

            if method.upper() == "CONNECT":
                host_port = target.strip()
                if ":" in host_port:
                    host, raw_port = host_port.rsplit(":", 1)
                    port = int(raw_port)
                else:
                    host, port = host_port, 443
                allowed, resolved_ip, reason = await self.validate_target(host, port)
                if not allowed or resolved_ip is None:
                    self._emit_audit(method="CONNECT", target=host_port, decision="deny", reason=reason)
                    await self._send_error(writer, 403, f"Forbidden: {reason}")
                    return
                self._emit_audit(method="CONNECT", target=host_port, decision="allow", reason="allowed")
                upstream_reader, upstream_writer = await asyncio.open_connection(resolved_ip, port)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await asyncio.gather(
                    self._pipe(reader, upstream_writer),
                    self._pipe(upstream_reader, writer),
                    return_exceptions=True,
                )
                return

            parsed = urlsplit(target)
            if not parsed.hostname:
                await self._send_error(writer, 400, "Bad Request")
                return
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            allowed, resolved_ip, reason = await self.validate_target(parsed.hostname, port)
            if not allowed or resolved_ip is None:
                self._emit_audit(method=method.upper(), target=parsed.hostname, decision="deny", reason=reason)
                await self._send_error(writer, 403, f"Forbidden: {reason}")
                return
            self._emit_audit(method=method.upper(), target=parsed.hostname, decision="allow", reason="allowed")

            rel_path = parsed.path or "/"
            if parsed.query:
                rel_path = f"{rel_path}?{parsed.query}"
            body = await reader.readexactly(content_length) if content_length > 0 else b""
            upstream_reader, upstream_writer = await asyncio.open_connection(resolved_ip, port)
            upstream_writer.write(f"{method} {rel_path} {version}\r\n".encode("latin-1"))
            for header_line in headers:
                upstream_writer.write(header_line)
            upstream_writer.write(b"Connection: close\r\n\r\n")
            if body:
                upstream_writer.write(body)
            await upstream_writer.drain()
            await self._pipe(upstream_reader, writer)
        except Exception:
            try:
                writer.close()
            except Exception:
                pass

    @staticmethod
    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await reader.read(16384)
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        finally:
            try:
                writer.close()
            except Exception:
                pass
