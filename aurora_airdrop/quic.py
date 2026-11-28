# SPDX-License-Identifier: GPL-2.0-only
"""AirDrop over QUIC (HTTP/3, ALPN "h3"), the transport Apple receivers use between themselves.

What is known from macOS's own traces on this machine (2026-11-27, an iPhone sending to it):
- the receiver advertises "<UUID>._asquic._udp.local" (empty TXT) next to its _airdrop._tcp
  service, with the same SRV host and its own UDP port;
- the sender connects with QUIC, TLS 1.3, ALPN "h3", and talks HTTP/3 (one bidirectional stream
  per request, the usual control and QPACK streams);
- the receiver keeps a "legacy" server for the HTTP/1.1 /Discover, /Ask, /Upload protocol.

What the HTTP/3 requests carry is not known yet. The receiver here logs every request it gets
(method, path, headers, body) and keeps each one under --quic-log-dir, routes the legacy paths to
the same code as the HTTPS server, and answers anything else 404. The client sends the legacy
requests over HTTP/3 and logs what comes back. Both exist to find the protocol out.

Needs aioquic (optional; the kit puts a vendored copy on PYTHONPATH).
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
from pathlib import Path
import secrets
import threading
import time
from typing import Callable, Optional

LOG = logging.getLogger(__name__)

ASQUIC_SERVICE = "_asquic._udp.local."

try:  # optional dependency
    from aioquic.asyncio import connect as _quic_connect
    from aioquic.asyncio import serve as _quic_serve
    from aioquic.asyncio.protocol import QuicConnectionProtocol
    from aioquic.h3.connection import H3_ALPN, H3Connection
    from aioquic.h3.events import DataReceived, H3Event, HeadersReceived
    from aioquic.quic.configuration import QuicConfiguration
    from aioquic.quic.events import (
        ConnectionTerminated,
        HandshakeCompleted,
        ProtocolNegotiated,
        QuicEvent,
    )
    HAVE_AIOQUIC = True
except ImportError:  # pragma: no cover - depends on the system
    HAVE_AIOQUIC = False
    QuicConnectionProtocol = object  # type: ignore[assignment,misc]


def quic_available() -> bool:
    return HAVE_AIOQUIC


class _Headers(dict):
    """Case-insensitive get() over HTTP/3 headers, as airdrop_response expects."""

    def get(self, key, default=None):  # type: ignore[override]
        return super().get(key.lower(), default)


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name)[:60] or "root"


class _Request:
    def __init__(self) -> None:
        self.headers: list[tuple[bytes, bytes]] = []
        self.body = bytearray()
        self.started = time.monotonic()


class _AirDropH3Server(QuicConnectionProtocol):  # type: ignore[misc,valid-type]
    ctx = None  # set on a subclass: the receiver context (see airdrop_response)
    log_dir: Optional[Path] = None

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._http: Optional["H3Connection"] = None
        self._requests: dict[int, _Request] = {}
        self._peer = "?"

    def quic_event_received(self, event: "QuicEvent") -> None:
        if isinstance(event, ProtocolNegotiated):
            LOG.info("QUIC from %s: ALPN %r", self._peer_addr(), event.alpn_protocol)
            if event.alpn_protocol in H3_ALPN:
                self._http = H3Connection(self._quic)
        elif isinstance(event, HandshakeCompleted):
            LOG.info("QUIC from %s: handshake done (%s)", self._peer_addr(),
                     getattr(event, "alpn_protocol", None))
        elif isinstance(event, ConnectionTerminated):
            LOG.info("QUIC from %s: closed, error %s frame %s %r", self._peer_addr(), event.error_code,
                     event.frame_type, event.reason_phrase)
            self.keep_partial("the connection closed")
        if self._http is not None:
            for h3_event in self._http.handle_event(event):
                self._h3_event(h3_event)
        elif hasattr(event, "stream_id") and hasattr(event, "data"):
            LOG.info("QUIC from %s: raw stream %d, %d bytes: %s", self._peer_addr(),
                     event.stream_id, len(event.data), bytes(event.data[:64]).hex())

    def _peer_addr(self) -> str:
        # the server shares one UDP socket (no peername): the address is the connection's network path
        try:
            return str(self._quic._network_paths[0].addr[0])  # type: ignore[attr-defined]
        except Exception:
            return self._peer

    def _h3_event(self, event: "H3Event") -> None:
        if isinstance(event, HeadersReceived):
            req = self._requests.setdefault(event.stream_id, _Request())
            req.headers.extend(event.headers)
            if event.stream_ended:
                self._handle(event.stream_id)
        elif isinstance(event, DataReceived):
            req = self._requests.setdefault(event.stream_id, _Request())
            req.body += event.data
            if event.stream_ended:
                self._handle(event.stream_id)

    def keep_partial(self, why: str) -> None:
        """Requests whose stream never ended: kept too (a sender may hold back the end, as over TCP)."""
        for sid, req in list(self._requests.items()):
            hdrs = _Headers((k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in req.headers)
            LOG.info("HTTP/3 %s %s from %s: %d bytes, stream not ended when %s, after %.1f s",
                     hdrs.get(":method", "?"), hdrs.get(":path", "?"), self._peer_addr(), len(req.body),
                     why, time.monotonic() - req.started)
            self._keep(sid, hdrs, bytes(req.body), partial=True)
        self._requests.clear()

    def _handle(self, stream_id: int) -> None:
        req = self._requests.pop(stream_id)
        hdrs = _Headers((k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in req.headers)
        method, path = hdrs.get(":method", "?"), hdrs.get(":path", "?")
        LOG.info("HTTP/3 %s %s from %s: %d bytes, headers %s", method, path, self._peer_addr(),
                 len(req.body), {k: v for k, v in hdrs.items() if not k.startswith(":")})
        self._keep(stream_id, hdrs, bytes(req.body))
        status, payload = 404, None
        if method == "POST" and self.ctx is not None:
            from .http_proto import airdrop_response
            try:
                status, payload = airdrop_response(self.ctx, path, hdrs, bytes(req.body),
                                                   self._peer_addr(), how="h3",
                                                   took=time.monotonic() - req.started)
            except Exception as exc:
                LOG.warning("HTTP/3 %s failed: %s", path, exc)
                status = 500
        import plistlib
        body = plistlib.dumps(payload, fmt=plistlib.FMT_BINARY) if payload is not None else b""
        assert self._http is not None
        self._http.send_headers(stream_id, [
            (b":status", str(status).encode()),
            (b"content-type", b"application/octet-stream"),
            (b"content-length", str(len(body)).encode()),
        ])
        self._http.send_data(stream_id, body, end_stream=True)
        self.transmit()
        LOG.info("HTTP/3 %s: answered %d (%d bytes)", path, status, len(body))

    def _keep(self, stream_id: int, hdrs: dict, body: bytes, partial: bool = False) -> None:
        """Every request as it came (results only: it holds the sender's records and files)."""
        if self.log_dir is None:
            return
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            stem = self.log_dir / (f"h3-{time.strftime('%H%M%S')}-{secrets.token_hex(2)}-"
                                   f"s{stream_id}-{_safe(hdrs.get(':path', '?'))}")
            stem = stem.with_name(stem.name.replace(".", "_"))  # with_suffix must not eat a dot in the path
            stem.with_suffix(".json").write_text(json.dumps(
                {"peer": self._peer_addr(), "headers": dict(hdrs), "body_len": len(body),
                 "stream_ended": not partial}, indent=1))
            stem.with_suffix(".bin").write_bytes(body)
        except OSError as exc:
            LOG.debug("could not keep the HTTP/3 request: %s", exc)


class AirDropQuicServer:
    """HTTP/3 AirDrop receiver on its own thread and asyncio loop."""

    def __init__(self, bind_ipv6: str, ifname: str, port: int, cert_path: Path, key_path: Path,
                 ctx, log_dir: Optional[Path] = None) -> None:
        if not HAVE_AIOQUIC:
            raise RuntimeError("aioquic is not installed")
        self.bind = f"{bind_ipv6}%{ifname}" if bind_ipv6.startswith("fe80") else bind_ipv6
        self.port = port
        self.cert_path, self.key_path = cert_path, key_path
        self.ctx, self.log_dir = ctx, log_dir
        self.actual_port = port
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._server = None
        self._error: Optional[BaseException] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="airdrop-h3", daemon=True)
        self._thread.start()
        self._ready.wait(10)
        if self._error is not None:
            raise RuntimeError(f"HTTP/3 server did not start: {self._error}")

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        proto = type("_Bound", (_AirDropH3Server,), {"ctx": self.ctx, "log_dir": self.log_dir})
        try:
            config = QuicConfiguration(is_client=False, alpn_protocols=H3_ALPN,
                                       max_datagram_frame_size=65536)
            config.load_cert_chain(str(self.cert_path), str(self.key_path))
            if self.log_dir is not None:  # frames per connection (no payloads): close reasons, stream ends
                from aioquic.quic.logger import QuicFileLogger
                qlog = self.log_dir / "qlog"
                qlog.mkdir(parents=True, exist_ok=True)
                config.quic_logger = QuicFileLogger(str(qlog))
            deadline = time.monotonic() + 5.0
            while True:  # a link-local address is not bindable until duplicate address detection ends
                try:
                    self._server = loop.run_until_complete(
                        _quic_serve(self.bind, self.port, configuration=config, create_protocol=proto))
                    break
                except OSError as exc:
                    if exc.errno != errno.EADDRNOTAVAIL or time.monotonic() > deadline:
                        raise
                    LOG.info("HTTP/3: [%s] not usable yet (tentative?), again in 0.5 s", self.bind)
                    time.sleep(0.5)
            sock = self._server._transport.get_extra_info("socket")  # type: ignore[attr-defined]
            self.actual_port = sock.getsockname()[1]
        except BaseException as exc:  # noqa: BLE001 - reported to start()
            LOG.warning("HTTP/3 server on [%s]:%d did not start: %r", self.bind, self.port, exc)
            self._error = exc
            self._ready.set()
            return
        LOG.info("HTTP/3 listening on [%s]:%d (UDP)", self.bind, self.actual_port)
        self._ready.set()
        loop.run_forever()
        for proto_obj in list(getattr(self._server, "_protocols", {}).values()):
            if hasattr(proto_obj, "keep_partial"):
                proto_obj.keep_partial("the receiver stopped")
        self._server.close()
        loop.run_until_complete(asyncio.sleep(0.05))  # let the transport close
        loop.close()

    def stop(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=3.0)


class _H3Client(QuicConnectionProtocol):  # type: ignore[misc,valid-type]
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._http = H3Connection(self._quic)
        self._waiters: dict[int, asyncio.Future] = {}
        self._resp: dict[int, tuple[list, bytearray]] = {}

    def quic_event_received(self, event: "QuicEvent") -> None:
        if isinstance(event, ProtocolNegotiated):
            LOG.info("HTTP/3 client: ALPN %r", event.alpn_protocol)
        elif isinstance(event, HandshakeCompleted):
            LOG.info("HTTP/3 client: handshake done (ALPN %r, resumed %s)", event.alpn_protocol,
                     event.session_resumed)
        if isinstance(event, ConnectionTerminated):
            LOG.info("QUIC closed by the peer: error %s frame %s %r", event.error_code,
                     event.frame_type, event.reason_phrase)
            for fut in self._waiters.values():
                if not fut.done():
                    fut.set_exception(ConnectionError(f"QUIC closed: {event.reason_phrase!r}"))
        for h3_event in self._http.handle_event(event):
            sid = getattr(h3_event, "stream_id", None)
            if sid not in self._waiters:
                continue
            hdrs, body = self._resp.setdefault(sid, ([], bytearray()))
            if isinstance(h3_event, HeadersReceived):
                hdrs.extend(h3_event.headers)
            elif isinstance(h3_event, DataReceived):
                body += h3_event.data
            if getattr(h3_event, "stream_ended", False) and not self._waiters[sid].done():
                self._waiters[sid].set_result(self._resp.pop(sid))

    async def request(self, path: str, body: bytes, headers: dict, authority: str) -> tuple[int, dict, bytes]:
        sid = self._quic.get_next_available_stream_id()
        fut = asyncio.get_running_loop().create_future()
        self._waiters[sid] = fut
        hdrs = [(b":method", b"POST"), (b":scheme", b"https"), (b":authority", authority.encode()),
                (b":path", path.encode())]
        hdrs += [(k.lower().encode(), str(v).encode()) for k, v in headers.items()]
        self._http.send_headers(sid, hdrs)
        self._http.send_data(sid, body, end_stream=True)
        self.transmit()
        raw_hdrs, data = await fut
        d = {k.decode("latin-1"): v.decode("latin-1") for k, v in raw_hdrs}
        return int(d.get(":status", "0")), d, bytes(data)


def quic_post_sync(ipv6: str, ifname: str, port: int, requests: list[tuple[str, bytes, dict]],
                   timeout: float = 30.0,
                   on_response: Optional[Callable[[str, int, dict, bytes], bool]] = None) -> list:
    """Send POSTs over one HTTP/3 connection; on_response returning False stops the sequence."""
    if not HAVE_AIOQUIC:
        raise RuntimeError("aioquic is not installed")
    host = f"{ipv6}%{ifname}" if ipv6.startswith("fe80") else ipv6

    async def run() -> list:
        config = QuicConfiguration(is_client=True, alpn_protocols=H3_ALPN, verify_mode=0)
        config.server_name = "aurora"
        out = []
        async with _quic_connect(host, port, configuration=config, create_protocol=_H3Client,
                                 wait_connected=True) as client:
            for path, body, headers in requests:
                status, hdrs, data = await asyncio.wait_for(
                    client.request(path, body, headers, authority=f"[{ipv6}]:{port}"), timeout)
                LOG.info("HTTP/3 %s: %d, %d bytes, headers %s", path, status, len(data),
                         {k: v for k, v in hdrs.items() if not k.startswith(":")})
                out.append((path, status, hdrs, data))
                if on_response is not None and not on_response(path, status, hdrs, data):
                    break
        return out

    return asyncio.run(run())


class H3Session:
    """One HTTP/3 connection kept open on its own loop thread, usable from synchronous code."""

    def __init__(self, ipv6: str, ifname: str, port: int, connect_timeout: float = 15.0) -> None:
        if not HAVE_AIOQUIC:
            raise RuntimeError("aioquic is not installed")
        self.ipv6, self.port = ipv6, port
        self.host = f"{ipv6}%{ifname}" if ipv6.startswith("fe80") else ipv6
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="airdrop-h3-client",
                                        daemon=True)
        self._thread.start()
        self._client: Optional[_H3Client] = None
        self._cm = None
        self._call(self._open(), connect_timeout)

    def _call(self, coro, timeout: float):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    async def _open(self) -> None:
        config = QuicConfiguration(is_client=True, alpn_protocols=H3_ALPN, verify_mode=0)
        config.server_name = "aurora"
        self._cm = _quic_connect(self.host, self.port, configuration=config,
                                 create_protocol=_H3Client, wait_connected=True)
        LOG.info("HTTP/3 connecting to [%s]:%d", self.ipv6, self.port)
        try:
            self._client = await self._cm.__aenter__()
        except BaseException as exc:
            LOG.warning("HTTP/3 connect to [%s]:%d failed: %r", self.ipv6, self.port, exc)
            raise
        LOG.info("HTTP/3 connected to [%s]:%d", self.ipv6, self.port)

    def post(self, path: str, body: bytes, headers: dict, timeout: float) -> tuple[int, dict, bytes]:
        assert self._client is not None
        status, hdrs, data = self._call(
            self._client.request(path, body, headers, authority=f"[{self.ipv6}]:{self.port}"), timeout)
        LOG.info("HTTP/3 %s: %d, %d bytes, headers %s, first bytes %s", path, status, len(data),
                 {k: v for k, v in hdrs.items() if not k.startswith(":")}, data[:48].hex())
        return status, hdrs, data

    def close(self) -> None:
        if self._cm is not None:
            try:
                self._call(self._cm.__aexit__(None, None, None), 5.0)
            except Exception as exc:
                LOG.debug("HTTP/3 close: %s", exc)
            self._cm = None
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=3.0)
        if not self._thread.is_alive():
            self._loop.close()


def make_quic_client(base_cls, ifname: str):
    """An AirDropClient subclass whose requests go over HTTP/3 instead of HTTPS."""

    class QuicAirDropClient(base_cls):
        def _session(self) -> H3Session:
            sess = getattr(self, "_h3", None)
            if sess is None:
                sess = H3Session(self.ipv6, ifname, self.port)
                self._h3 = sess
            return sess

        def close(self) -> None:
            sess = getattr(self, "_h3", None)
            if sess is not None:
                sess.close()
                self._h3 = None

        def _post(self, path: str, body: bytes, content_type: str,
                  timeout: Optional[float] = None) -> tuple[int, bytes]:
            status, _h, data = self._session().post(path, body, {
                "content-type": content_type, "user-agent": "AirDrop/1.0"}, timeout or self.timeout)
            return status, data

        def _post_chunked(self, path: str, body: bytes, headers: dict, timeout: float) -> int:
            hdrs = {k: v for k, v in headers.items() if k.lower() != "connection"}
            status, _h, _d = self._session().post(path, body, hdrs, timeout)
            return status

    return QuicAirDropClient
