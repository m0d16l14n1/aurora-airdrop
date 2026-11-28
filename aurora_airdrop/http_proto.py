# SPDX-License-Identifier: GPL-2.0-only
"""AirDrop HTTPS server and client over IPv6 link-local with binary plist payloads.

Implements the three HTTP POST endpoints:
  - POST /Discover : capability exchange
  - POST /Ask      : transfer offer & user approval
  - POST /Upload   : gzip-compressed POSIX odc CPIO stream upload
"""

from __future__ import annotations

from dataclasses import dataclass, field
import gzip
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
from pathlib import Path
import plistlib
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from typing import Callable, Optional, Sequence

from .archive import (
    decode_upload_body,
    extract_airdrop_archive,
    frame_zlib,
    pack_airdrop_archive,
    uti_for_path,
)

LOG = logging.getLogger(__name__)

MEDIA_CAPABILITIES_JSON = (
    b'{"Version":1,"Codecs":{"hvc1":{"Profiles":{"Main":{"MaxLevel":153}}}},'
    b'"ContainerFormats":{"public.heic":{},"public.jpeg":{},"public.png":{}}}'
)


@dataclass(frozen=True)
class IncomingOffer:
    """Metadata presented by a remote sender during POST /Ask."""

    sender_name: str
    sender_model: str
    files: list[dict]
    remote_addr: str
    items: list[dict] = field(default_factory=list)


def generate_self_signed_cert(cert_dir: Path, common_name: str = "aurora-airdrop") -> tuple[Path, Path]:
    """Generate a local self-signed ECDSA TLS certificate using openssl(1)."""
    cert_dir.mkdir(parents=True, exist_ok=True)
    cert_path = cert_dir / "cert.pem"
    key_path = cert_dir / "key.pem"
    if cert_path.exists() and key_path.exists():
        return cert_path, key_path
    san_label = "".join(c if c.isalnum() or c == "-" else "-" for c in common_name).strip("-") or "aurora"
    base_cmd = [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-keyout",
        str(key_path),
        "-out",
        str(cert_path),
        "-days",
        "365",
        "-nodes",
        "-subj",
        f"/CN={common_name}",
    ]
    ext_args = [
        "-addext",
        f"subjectAltName=DNS:{san_label}.local",
        "-addext",
        "basicConstraints=CA:FALSE",
        "-addext",
        "keyUsage=digitalSignature,keyEncipherment",
        "-addext",
        "extendedKeyUsage=serverAuth,clientAuth",
    ]
    proc = subprocess.run(
        base_cmd + ext_args,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        subprocess.run(
            base_cmd,
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
    key_path.chmod(0o600)
    return cert_path, key_path


class _IPv6ThreadingHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    allow_reuse_address = True

    def handle_error(self, request, client_address) -> None:
        """A sender that drops its connection (it does after a failed upload) is not a server error."""
        import sys

        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, ssl.SSLError, TimeoutError)):
            LOG.debug("connection from %s ended: %s", client_address[0], exc)
            return
        super().handle_error(request, client_address)

    def __init__(
        self,
        server_address: tuple,
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        computer_name: str,
        model_name: str,
        receive_dir: Path,
        ask_callback: Callable[[IncomingOffer], bool],
        on_received: Optional[Callable[[list[Path]], None]] = None,
        on_peer_addr: Optional[Callable[[str], None]] = None,
        ssl_context: Optional[ssl.SSLContext] = None,
        keep_failed_dir: Optional[Path] = None,
    ) -> None:
        self.keep_failed_dir = keep_failed_dir
        self.computer_name = computer_name
        self.model_name = model_name
        self.receive_dir = receive_dir
        self.ask_callback = ask_callback
        self.on_received = on_received
        self.on_peer_addr = on_peer_addr
        super().__init__(server_address, handler_cls, bind_and_activate=False)
        if hasattr(socket, "IPV6_FREEBIND"):
            try:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_FREEBIND, 1)
            except OSError:
                pass
        elif hasattr(socket, "IP_FREEBIND"):
            try:
                self.socket.setsockopt(socket.SOL_IP, socket.IP_FREEBIND, 1)
            except OSError:
                pass
        try:
            self.server_bind()
            self.server_activate()
        except BaseException:
            self.server_close()
            raise
        if ssl_context is not None:
            self.socket = ssl_context.wrap_socket(self.socket, server_side=True)


class _AirDropRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        LOG.debug("HTTPS %s: " + fmt, self.address_string(), *args)

    def _read_body(self) -> bytes:
        cl = self.headers.get("Content-Length")
        if cl is not None:
            length = int(cl)
            if length < 0 or length > 2 * 1024 * 1024 * 1024:
                raise ValueError("invalid Content-Length")
            return self.rfile.read(length)
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            chunks: list[bytes] = []
            while True:
                line = self.rfile.readline()
                if not line:
                    break
                size_str = line.split(b";", 1)[0].strip()
                if not size_str:
                    continue
                size = int(size_str, 16)
                if size == 0:
                    # Drain all optional trailer headers until the terminating empty line.
                    while True:
                        trailer = self.rfile.readline()
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)
        return b""

    def _send_plist(self, status: int, payload: dict) -> None:
        body = plistlib.dumps(payload, fmt=plistlib.FMT_BINARY)
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        server: _IPv6ThreadingHTTPServer = self.server  # type: ignore[assignment]
        if server.on_peer_addr:
            try:
                server.on_peer_addr(self.client_address[0])
            except Exception as exc:
                LOG.debug("on_peer_addr hook error: %s", exc)
        try:
            body = self._read_body()
        except Exception as exc:
            LOG.warning("Failed to read request body for %s: %s", self.path, exc)
            self._send_empty(400)
            return

        if self.path == "/Discover":
            response = {
                "ReceiverMediaCapabilities": MEDIA_CAPABILITIES_JSON,
                "ReceiverComputerName": server.computer_name,
                "ReceiverModelName": server.model_name,
            }
            self._send_plist(200, response)
            return

        if self.path == "/Ask":
            try:
                req = plistlib.loads(body) if body else {}
            except Exception:
                self._send_empty(400)
                return
            _log_ask(req)
            offer = IncomingOffer(
                sender_name=str(req.get("SenderComputerName", "Unknown")),
                sender_model=str(req.get("SenderModelName", "Unknown")),
                files=list(req.get("Files", [])),
                remote_addr=self.client_address[0],
                items=list(req.get("Items", [])),
            )
            accepted = False
            try:
                accepted = bool(server.ask_callback(offer))
            except Exception as exc:
                LOG.warning("Ask callback raised error: %s", exc)
            if not accepted:
                self._send_empty(401)
                return
            self._send_plist(
                200,
                {
                    "ReceiverModelName": server.model_name,
                    "ReceiverComputerName": server.computer_name,
                },
            )
            return

        if self.path == "/Upload":
            enc = self.headers.get("Content-Encoding", "")
            LOG.info(
                "Upload: %d bytes, Content-Type %r, Content-Encoding %r, Transfer-Encoding %r, first bytes %s",
                len(body), self.headers.get("Content-Type", ""), enc,
                self.headers.get("Transfer-Encoding", ""), body[:16].hex(),
            )
            if not body:
                self._send_empty(200)
                return
            try:
                extracted = extract_airdrop_archive(decode_upload_body(body, enc), server.receive_dir)
            except Exception as exc:
                LOG.warning("Upload extraction rejected: %s", exc)
                if server.keep_failed_dir is not None:
                    _keep_failed_upload(server.keep_failed_dir, self.headers, body)
                self._send_empty(400)
                return
            LOG.info("Received %d file(s) into %s", len(extracted), server.receive_dir)
            if server.on_received:
                server.on_received(extracted)
            self._send_empty(200)
            return

        self._send_empty(404)


def _log_ask(req: dict) -> None:
    """The /Ask fields that shape the upload (no icon, no signed record data)."""
    try:
        keys = sorted(str(k) for k in req)
        files = [
            {k: v for k, v in f.items() if k != "FileIcon" and not isinstance(v, (bytes, bytearray))}
            for f in req.get("Files", []) if isinstance(f, dict)
        ]
        LOG.info("Ask keys %s; files %s; ConvertMediaFormats %r", keys, files, req.get("ConvertMediaFormats"))
    except Exception as exc:  # logging only
        LOG.debug("Ask logging failed: %s", exc)


_KEEP_MAX = 8  # uploads kept per directory; a refusing phone retries several times a minute


def _keep_failed_upload(keep: Path, headers, body: bytes) -> None:
    """Keep an upload we could not unpack (it is the sender's file: results only)."""
    try:
        keep.mkdir(parents=True, exist_ok=True)
        if len(list(keep.glob("upload-*.bin"))) >= _KEEP_MAX:
            LOG.info("Not keeping another upload: %d already in %s", _KEEP_MAX, keep)
            return
        stem = keep / f"upload-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
        stem.with_suffix(".bin").write_bytes(body)
        stem.with_suffix(".headers.txt").write_text(str(headers))
        LOG.warning("Kept the upload for analysis: %s.bin", stem)
    except Exception as exc:
        LOG.debug("could not keep the upload: %s", exc)


class AirDropServer:
    """HTTPS server accepting incoming AirDrop transfers over IPv6."""

    def __init__(
        self,
        bind_ipv6: str,
        port: int,
        ifindex: int,
        receive_dir: Path,
        computer_name: str,
        model_name: str = "MacBookAir",
        ask_callback: Optional[Callable[[IncomingOffer], bool]] = None,
        on_received: Optional[Callable[[list[Path]], None]] = None,
        on_peer_addr: Optional[Callable[[str], None]] = None,
        cert_dir: Optional[Path] = None,
        keep_failed_dir: Optional[Path] = None,
    ) -> None:
        self.keep_failed_dir = keep_failed_dir
        self.bind_ipv6 = bind_ipv6
        self.port = port
        self.ifindex = ifindex
        self.receive_dir = receive_dir
        self.computer_name = computer_name
        self.model_name = model_name
        self.ask_callback = ask_callback or (lambda _offer: True)
        self.on_received = on_received
        self.on_peer_addr = on_peer_addr
        self._tmp_cert_dir: Optional[tempfile.TemporaryDirectory] = None
        if cert_dir is None:
            self._tmp_cert_dir = tempfile.TemporaryDirectory(prefix="aurora-airdrop-tls-")
            cert_dir = Path(self._tmp_cert_dir.name)
        self.cert_path, self.key_path = generate_self_signed_cert(cert_dir, computer_name)
        self._httpd: Optional[_IPv6ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def actual_port(self) -> int:
        if not self._httpd:
            return self.port
        return int(self._httpd.server_address[1])

    def start(self) -> None:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=str(self.cert_path), keyfile=str(self.key_path))
        addr = (self.bind_ipv6, self.port, 0, self.ifindex)
        self._httpd = _IPv6ThreadingHTTPServer(
            addr,
            _AirDropRequestHandler,
            computer_name=self.computer_name,
            model_name=self.model_name,
            receive_dir=self.receive_dir,
            ask_callback=self.ask_callback,
            on_received=self.on_received,
            on_peer_addr=self.on_peer_addr,
            ssl_context=ctx,
            keep_failed_dir=self.keep_failed_dir,
        )
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="airdrop-https",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._tmp_cert_dir:
            self._tmp_cert_dir.cleanup()
            self._tmp_cert_dir = None


class _ScopedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection supporting IPv6 link-local scope IDs."""

    def __init__(
        self,
        ipv6: str,
        port: int,
        ifindex: int = 0,
        timeout: float = 30.0,
        context: Optional[ssl.SSLContext] = None,
    ) -> None:
        super().__init__(host=f"[{ipv6}]", port=port, timeout=timeout, context=context)
        self._raw_ipv6 = ipv6
        self._ifindex = ifindex

    def connect(self) -> None:
        # Name the stage that failed: a TCP connect that times out is the link (AWDL), a TLS
        # handshake that does is the peer refusing us.
        t0 = time.monotonic()
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect((self._raw_ipv6, self.port, 0, self._ifindex))
        except OSError as exc:
            sock.close()
            raise OSError(f"TCP connect to port {self.port} failed after "
                          f"{time.monotonic() - t0:.1f} s: {exc}") from exc
        t1 = time.monotonic()
        LOG.debug("TCP connected to port %d in %.2f s", self.port, t1 - t0)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self._raw_ipv6)
        except OSError as exc:
            sock.close()
            raise OSError(f"TLS handshake failed after {time.monotonic() - t1:.1f} s "
                          f"(TCP was up): {exc}") from exc
        LOG.debug("TLS up in %.2f s (%s)", time.monotonic() - t1, self.sock.version())


class AirDropClient:
    """Client for /Discover, /Ask, and /Upload against an AirDrop receiver."""

    def __init__(
        self,
        ipv6: str,
        port: int,
        ifindex: int = 0,
        sender_name: Optional[str] = None,
        sender_model: str = "MacBookAir",
        sender_id: Optional[str] = None,
        timeout: float = 30.0,
    ) -> None:
        self.ipv6 = ipv6
        self.port = port
        self.ifindex = ifindex
        self.sender_name = sender_name or socket.gethostname()
        self.sender_model = sender_model
        self.sender_id = sender_id or secrets.token_hex(6)
        self.timeout = timeout
        self._conn: Optional[_ScopedHTTPSConnection] = None
        # AirDrop peers use ephemeral self-signed certs over link-local AWDL.
        self._ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self._ssl_ctx.check_hostname = False
        self._ssl_ctx.verify_mode = ssl.CERT_NONE

    def close(self) -> None:
        """Close any cached persistent TLS connection."""
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def _get_conn(self) -> _ScopedHTTPSConnection:
        if self._conn is None:
            self._conn = _ScopedHTTPSConnection(
                self.ipv6,
                self.port,
                ifindex=self.ifindex,
                timeout=self.timeout,
                context=self._ssl_ctx,
            )
        return self._conn

    def _post(self, path: str, body: bytes, content_type: str,
              timeout: Optional[float] = None) -> tuple[int, bytes]:
        """POST on the persistent connection. Sent again only when a reused keep-alive connection
        turned out to be closed by the peer; never after a timeout (a second /Ask is a second
        prompt on the phone, and the phone holds /Ask open until the user answers)."""
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
            "User-Agent": "AirDrop/1.0",
            "Connection": "keep-alive",
        }
        for attempt in range(2):
            reused = self._conn is not None and self._conn.sock is not None
            conn = self._get_conn()
            if conn.sock is not None:
                conn.sock.settimeout(timeout or self.timeout)
            conn.timeout = timeout or self.timeout
            try:
                conn.request("POST", path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                LOG.debug("%s: HTTP %d, %d bytes, headers %s", path, resp.status, len(data),
                          dict(resp.getheaders()))
                if resp.will_close:
                    self.close()
                return resp.status, data
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError):
                self.close()
                if attempt == 1 or not reused:
                    raise
                LOG.debug("%s: the kept-alive connection was closed by the peer; new connection", path)
            except (http.client.HTTPException, OSError):
                self.close()
                raise
        raise RuntimeError("unreachable")

    def discover(self) -> dict:
        """Send POST /Discover and return decoded receiver plist."""
        payload = plistlib.dumps({}, fmt=plistlib.FMT_BINARY)
        status, data = self._post("/Discover", payload, "application/octet-stream")
        # An iPhone (2026-11-27) shows no prompt for an /Ask sent on the /Discover connection; on a
        # new connection it does. Close it here.
        self.close()
        if status != 200:
            raise RuntimeError(f"/Discover failed with HTTP {status}")
        return plistlib.loads(data) if data else {}

    def ask(self, paths: Sequence[Path]) -> bool:
        """Send POST /Ask with file metadata; return True if receiver accepts."""
        file_entries: list[dict] = []
        for raw in paths:
            p = Path(raw)
            file_entries.append(
                {
                    "FileName": p.name,
                    "FileType": uti_for_path(p),
                    "FileBomPath": f"./{p.name}",
                    "FileIsDirectory": p.is_dir(),
                    "ConvertMediaFormats": False,
                }
            )
        req = {
            "SenderID": self.sender_id,
            "SenderComputerName": self.sender_name,
            "SenderModelName": self.sender_model,
            "BundleID": "com.apple.finder",
            "Files": file_entries,
            "Items": [],
        }
        body = plistlib.dumps(req, fmt=plistlib.FMT_BINARY)
        # the phone answers /Ask only once the user taps Accept or Decline
        status, _data = self._post("/Ask", body, "application/octet-stream", timeout=max(self.timeout, 180.0))
        LOG.info("/Ask: HTTP %d", status)
        return status == 200

    def upload(self, paths: Sequence[Path], fmt: str = "framed") -> None:
        """Pack files as odc CPIO and send via POST /Upload.

        fmt "framed": the iPhone's own upload (2026-11-27): length-prefixed zlib or stored frames,
        application/x-dvzip, chunked, with TotalBytes; an iPhone took this one and closed the
        connection on the gzip upload. "gzip": one gzip stream (older senders' format).
        """
        archive = pack_airdrop_archive(paths)
        if fmt == "gzip":
            status, _data = self._post("/Upload", archive, "application/x-cpio",
                                       timeout=max(self.timeout, 120.0))
        elif fmt == "framed":
            body = frame_zlib(gzip.decompress(archive))
            total = sum(Path(p).stat().st_size for p in paths if Path(p).is_file())
            status = self._post_chunked("/Upload", body, {
                "User-Agent": "AirDrop/1.0",
                "TotalBytes": str(total),
                "Content-Type": "application/x-dvzip",
                "Connection": "keep-alive",
            }, timeout=max(self.timeout, 120.0))
            archive = body
        else:
            raise ValueError(f"unknown upload format {fmt!r}")
        LOG.info("/Upload (%s, %d bytes): HTTP %d", fmt, len(archive), status)
        if status != 200:
            raise RuntimeError(f"/Upload failed with HTTP {status}")

    def _post_chunked(self, path: str, body: bytes, headers: dict, timeout: float) -> int:
        """POST `body` with Transfer-Encoding: chunked (64 KiB chunks), as the iPhone does."""
        conn = self._get_conn()
        conn.timeout = timeout
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
        try:
            chunks = (body[i:i + 0x10000] for i in range(0, len(body), 0x10000))
            conn.request("POST", path, body=chunks, headers=headers, encode_chunked=True)
            resp = conn.getresponse()
            data = resp.read()
            LOG.debug("%s: HTTP %d, %d bytes, headers %s", path, resp.status, len(data),
                      dict(resp.getheaders()))
            if resp.will_close:
                self.close()
            return resp.status
        except (http.client.HTTPException, OSError):
            self.close()
            raise

    def send_files(self, paths: Sequence[Path], fmt: str = "framed") -> dict:
        """Execute full Discover -> Ask -> Upload flow."""
        try:
            info = self.discover()
            LOG.info("/Discover: %s", {k: v for k, v in info.items() if not isinstance(v, (bytes, bytearray))})
            if not self.ask(paths):
                raise PermissionError("Remote peer declined the transfer")
            self.upload(paths, fmt)
            return info
        finally:
            self.close()
