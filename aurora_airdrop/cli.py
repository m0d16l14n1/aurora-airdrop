# SPDX-License-Identifier: GPL-2.0-only
"""Command-line interface for aurora-airdrop."""

from __future__ import annotations

import argparse
import faulthandler
import hashlib
import logging
from pathlib import Path
import secrets
import signal
import socket
import queue
import sys
import threading
import time
from types import SimpleNamespace
import uuid
from typing import Optional

from .awdl import (
    bring_interface_down,
    build_airdrop_service_tlvs,
    clear_awdl_service_tlvs,
    ensure_interface_up,
    SessionWatch,
    quiet_start,
    ensure_peer_neighbor,
    get_interface_info,
    mac_to_eui64_link_local,
    read_awdl_link_peers,
    read_awdl_service_peers,
    read_awdl_status,
    set_awdl_arpa,
    set_awdl_service_tlvs,
)
from .ble import BlueZAdvertiser, BlueZWakeListener, build_wake_payload
from .http_proto import AirDropClient, AirDropServer, IncomingOffer
from .mdns import DEFAULT_AIRDROP_FLAGS, AirDropPeer, LinkLocalMdns

LOG = logging.getLogger("aurora-airdrop")


class BackgroundOnce:
    """Runs fn(key) on one worker thread, at most once per key within min_interval seconds."""

    def __init__(self, fn, min_interval: float = 10.0) -> None:
        self.fn = fn
        self.min_interval = min_interval
        self._last: dict[str, float] = {}
        self._q: "queue.Queue[Optional[str]]" = queue.Queue()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="peer-hook", daemon=True)
        self._thread.start()

    def submit(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            last = self._last.get(key)
            if last is not None and now - last < self.min_interval:
                return False
            self._last[key] = now
        self._q.put(key)
        return True

    def _run(self) -> None:
        while True:
            key = self._q.get()
            if key is None:
                return
            t0 = time.monotonic()
            try:
                self.fn(key)
            except Exception as exc:
                LOG.debug("background hook for %s failed: %s", key, exc)
            took = time.monotonic() - t0
            if took > 1.0:
                LOG.warning("peer registration for %s took %.1f s", key, took)

    def stop(self) -> None:
        self._q.put(None)
        self._thread.join(timeout=2.0)


def _prompt_accept(offer: IncomingOffer) -> bool:
    names = ", ".join(f.get("FileName", "?") for f in offer.files)
    if not names and offer.items:
        names = f"{len(offer.items)} item(s)"
    names = names or "(empty)"
    if not sys.stdin.isatty():
        LOG.info("Incoming offer from %s (%s): %s -> auto-declined (non-interactive)",
                 offer.sender_name, offer.sender_model, names)
        return False
    reply = input(
        f"Accept AirDrop from {offer.sender_name} ({offer.sender_model}): {names}? [y/N] "
    ).strip().lower()
    return reply in ("y", "yes")


def cmd_status(args: argparse.Namespace) -> int:
    info = get_interface_info(args.interface)
    if not info:
        print(f"{args.interface}: not found")
        return 1
    print(f"interface: {info.name} (ifindex={info.ifindex})")
    print(f"state:     {'up' if info.is_up else 'down'}")
    print(f"mac:       {info.mac}")
    print(f"ipv6:      {info.ipv6_link_local}")
    drv_status = read_awdl_status()
    if drv_status:
        print("driver:")
        for line in drv_status.splitlines():
            print(f"  {line}")
    return 0


def boot_instance_id(host_label: str, boot_id_path: str = "/proc/sys/kernel/random/boot_id") -> str:
    """A 12-hex AirDrop instance ID that stays the same for this boot.

    A new random ID per receiver start made the iPhone list this machine twice
    (2026-11-27: the old entry stays cached next to the new one). Keyed on the
    boot ID, so every user and restart of the receiver uses the same one, and a
    reboot changes it (no identifier that tracks the machine across boots).
    """
    try:
        boot = Path(boot_id_path).read_text().strip()
    except OSError:
        return secrets.token_hex(6)
    return hashlib.sha256(f"aurora-airdrop\0{boot}\0{host_label}".encode()).hexdigest()[:12]


def host_label_for(arg: Optional[str], computer_name: str) -> str:
    """The DNS label of our host name (SRV target, AAAA, the AWDL arpa TLV).

    The computer name by default. "random" gives a new UUID for this run, as the Apple peers
    on AWDL use (a Mac's SRV target changes between its AWDL sessions; seen in captures); the
    name shown to the other side comes from /Discover, not from this label.
    """
    if arg == "random":
        return str(uuid.uuid4())
    if arg:
        return arg
    return computer_name.replace(" ", "-")


def cmd_receive(args: argparse.Namespace) -> int:
    # Peers answered the sessions that began with nothing published, and mostly not the
    # ones that began with our services in them (J815 runs 20261128-101959, -104531)
    quiet_start(args.interface, args.quiet_start)
    info = ensure_interface_up(args.interface)
    if not info:
        LOG.error("AWDL interface %s is not available", args.interface)
        return 1

    receive_dir = Path(args.dir).expanduser()
    receive_dir.mkdir(parents=True, exist_ok=True)
    cert_dir = Path(args.cert_dir).expanduser() if args.cert_dir else (
        Path.home() / ".config" / "aurora-airdrop" / "tls"
    )
    computer_name = args.name or socket.gethostname()
    host_label = host_label_for(args.host_label, computer_name)
    instance_id = args.instance_id or boot_instance_id(computer_name.replace(" ", "-"))
    set_awdl_arpa(host_label)

    def ask_cb(offer: IncomingOffer) -> bool:
        if args.auto_accept:
            LOG.info("Auto-accepting transfer from %s (%d file(s), %d item(s))",
                     offer.sender_name, len(offer.files), len(offer.items))
            return True
        return _prompt_accept(offer)

    def _on_peer(peer: AirDropPeer) -> None:
        ensure_peer_neighbor(info.name, peer.ipv6)

    # Off the request thread: the driver write waits on its lock, and the body must be read
    # whatever it does (each POST used to call it before its body was read)
    peer_hook = BackgroundOnce(lambda ip: ensure_peer_neighbor(info.name, ip), min_interval=10.0)

    def _on_peer_addr(remote_ip: str) -> None:
        peer_hook.submit(remote_ip)

    server = AirDropServer(
        bind_ipv6=info.ipv6_link_local,
        port=args.port,
        ifindex=info.ifindex,
        receive_dir=receive_dir,
        computer_name=computer_name,
        model_name=args.model,
        ask_callback=ask_cb,
        on_peer_addr=_on_peer_addr,
        cert_dir=cert_dir,
        keep_failed_dir=Path(args.keep_failed).expanduser() if args.keep_failed else None,
    )
    server.start()
    quic_server = None
    quic_instance = None
    if args.quic:
        from .quic import AirDropQuicServer, quic_available
        if not quic_available():
            LOG.error("--quic needs aioquic (not importable); receiving over HTTPS only")
        else:
            quic_instance = args.quic_instance or str(uuid.uuid4()).upper()
            ctx = SimpleNamespace(computer_name=computer_name, model_name=args.model,
                                  receive_dir=receive_dir, ask_callback=ask_cb, on_received=None,
                                  keep_failed_dir=Path(args.keep_failed).expanduser() if args.keep_failed else None)
            try:
                quic_server = AirDropQuicServer(
                    info.ipv6_link_local, info.name, args.quic_port, server.cert_path, server.key_path, ctx,
                    log_dir=Path(args.quic_log_dir).expanduser() if args.quic_log_dir else None)
                quic_server.start()
                LOG.info("HTTP/3 (QUIC) receiver on UDP port %d as %s._asquic._udp",
                         quic_server.actual_port, quic_instance)
            except Exception as exc:
                LOG.error("HTTP/3 receiver did not start: %s", exc)
                quic_server, quic_instance = None, None
    svc_tlvs = b""
    try:
        if args.no_service_tlvs:
            raise ValueError("--no-service-tlvs: mDNS only")
        svc_tlvs = build_airdrop_service_tlvs(
            instance_id=instance_id,
            host_label=host_label,
            port=server.actual_port,
            flags=args.flags,
            quic_instance=quic_instance if args.quic_tlv else None,
        )
        set_awdl_service_tlvs(svc_tlvs)
    except ValueError as exc:
        (LOG.info if args.no_service_tlvs else LOG.debug)("Skipping AWDL service TLVs: %s", exc)
    mdns = LinkLocalMdns(
        ifname=info.name,
        instance_id=instance_id,
        host_label=host_label,
        ipv6=info.ipv6_link_local,
        port=server.actual_port,
        flags=args.flags,
        on_peer=_on_peer,
        # Every sender on the link gets a neighbor entry before its first SYN (no PEER_ADD: the
        # one unicast ring stays with whoever transfers)
        on_source=lambda ip: ensure_peer_neighbor(info.name, ip, register=False),
        quic_instance=quic_instance,
        quic_port=quic_server.actual_port if quic_server else 0,
    )
    mdns.start()

    wake_listener = BlueZWakeListener(
        adapter_index=args.hci,
        on_wake=lambda _payload: mdns.announce_burst(count=3, interval=0.2),
    )
    if not args.no_ble:
        wake_listener.start()

    stop = False

    def _handle_sig(_signum, _frame) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)
    # `kill -USR1` writes every thread's stack to stderr (the kit does before it stops a receiver
    # that still has a connection open)
    faulthandler.register(signal.SIGUSR1, all_threads=True)
    LOG.info(
        "Listening on [%s%%%s]:%d as %s (host %s.local, id=%s, flags=%#x), saving to %s",
        info.ipv6_link_local,
        info.name,
        server.actual_port,
        computer_name,
        host_label,
        instance_id,
        args.flags,
        receive_dir,
    )
    # Every AWDL peer the driver hears gets its neighbor entry at once: a Mac connects to us within
    # a second of seeing our services and never answers our solicitations, and on_source fires
    # only after its first mDNS frame (its SYNs waited over 6 s in 20261128-094944).
    seeded: set[str] = set()

    def _republish() -> None:
        if svc_tlvs:
            set_awdl_service_tlvs(svc_tlvs)
        seeded.clear()  # peers come back on new addresses
        mdns.announce_burst(count=3, interval=0.2)

    session_watch = SessionWatch(clear_awdl_service_tlvs, _republish, quiet=args.quiet_start)
    try:
        while not stop:
            session_watch.poll()
            for mac in read_awdl_link_peers():
                if mac not in seeded:
                    seeded.add(mac)
                    ensure_peer_neighbor(info.name, mac_to_eui64_link_local(mac), mac=mac, register=False)
            time.sleep(0.5)
    finally:
        peer_hook.stop()
        if quic_server is not None:
            quic_server.stop()
        clear_awdl_service_tlvs()
        wake_listener.stop()
        mdns.stop()
        server.stop()
        if args.down_on_exit:
            bring_interface_down(info.name)
    return 0


def _merge_discovered_peers(ifname: str, mdns_peers: list[AirDropPeer]) -> list[AirDropPeer]:
    merged: dict[str, AirDropPeer] = {p.instance_id: p for p in mdns_peers}
    for peer in read_awdl_service_peers(ifname=ifname):
        if peer.instance_id not in merged:
            ensure_peer_neighbor(ifname, peer.ipv6)
            merged[peer.instance_id] = peer
    return list(merged.values())


def cmd_discover(args: argparse.Namespace) -> int:
    info = ensure_interface_up(args.interface)
    if not info:
        LOG.error("AWDL interface %s is not available", args.interface)
        return 1

    set_awdl_arpa(socket.gethostname())
    ble = BlueZAdvertiser(adapter_index=args.hci)
    if not args.no_ble:
        ble.start(build_wake_payload(args.contacts or ()))

    mdns = LinkLocalMdns(
        ifname=info.name,
        on_peer=lambda peer: ensure_peer_neighbor(info.name, peer.ipv6),
        on_source=lambda ip: ensure_peer_neighbor(info.name, ip, register=False),
    )
    mdns.start()
    try:
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            mdns.send_query()
            time.sleep(1.0)
        peers = _merge_discovered_peers(info.name, mdns.peers())
    finally:
        mdns.stop()
        ble.stop()

    if not peers:
        print("No AirDrop peers discovered.")
        return 0
    for idx, peer in enumerate(peers, 1):
        print(f"[{idx}] id={peer.instance_id} host={peer.host_name} addr=[{peer.ipv6}%{peer.ifname}]:{peer.port} flags=0x{peer.flags:x}")
    return 0


def _flagged_first(peers: list) -> list:
    """Peers that advertise AirDrop flags before those with an empty TXT (seen on devices that never answered)."""
    return sorted(peers, key=lambda p: p.flags == 0)


def _pick_by_model(info, peers, want: str, sender_name: str, model: str, window: float = 30.0,
                   refresh=None):
    """The first discovered peer whose /Discover reply names `want` (e.g. "iPhone").

    One short /Discover per peer in turn, round after round until `window` s have passed: a phone
    just woken over BLE can take a while to answer on AWDL, and it need not be the first peer.
    `refresh` (optional) returns the peers discovered so far: each round adds the new ones, so a
    phone that shows up after the first one does not wait behind it. Peers with AirDrop flags go
    first. `want` is matched against the model and the computer name: an iPhone's reply carries
    only ReceiverComputerName and IsAirDropable, no model. A peer that
    answered is not asked again; one that says it cannot take files now is skipped.
    """
    for peer in peers:
        LOG.info("peer %s: host %s port %d flags 0x%x", peer.instance_id, peer.host_name,
                 peer.port, peer.flags)
    pending = _flagged_first(peers)
    seen = {p.instance_id for p in peers}
    answered: list = []
    deadline = time.monotonic() + window
    attempt = 0
    while time.monotonic() < deadline:
        if refresh is not None:
            new = [p for p in refresh() if p.instance_id not in seen]
            for peer in new:
                seen.add(peer.instance_id)
                LOG.info("peer %s: host %s port %d flags 0x%x (found while trying the others)",
                         peer.instance_id, peer.host_name, peer.port, peer.flags)
            pending = _flagged_first(pending + new)
        if not pending:
            if refresh is None:
                break
            time.sleep(0.5)
            continue
        attempt += 1
        for peer in list(pending):
            if time.monotonic() >= deadline:
                break
            ensure_peer_neighbor(info.name, peer.ipv6)
            client = AirDropClient(ipv6=peer.ipv6, port=peer.port, ifindex=info.ifindex,
                                   sender_name=sender_name, sender_model=model, timeout=5.0)
            try:
                reply = client.discover()
            except Exception as exc:
                LOG.info("peer %s: /Discover attempt %d failed: %s", peer.instance_id, attempt, exc)
                continue
            finally:
                client.close()
            pending.remove(peer)
            if not _discover_matches(reply, want, answered):
                LOG.info("peer %s: /Discover model %r, not a match", peer.instance_id,
                         reply.get("ReceiverModelName"))
                continue
            return peer
        time.sleep(0.5)
    if answered:
        LOG.error("Peers that answered /Discover: %s", ", ".join(answered))
    return None


def _discover_matches(reply: dict, want: str, answered: list) -> bool:
    """Whether a /Discover reply names `want` in its model or computer name and takes files."""
    model = str(reply.get("ReceiverModelName") or "")
    name = str(reply.get("ReceiverComputerName") or "")
    takes_files = reply.get("IsAirDropable", True) is not False
    answered.append(f"{name or '?'} ({model or 'no model'}{'' if takes_files else ', not taking files'})")
    return takes_files and want.lower() in f"{model} {name}".lower()


def cmd_send(args: argparse.Namespace) -> int:
    paths = [Path(p) for p in args.files]
    for p in paths:
        if not p.exists():
            LOG.error("File not found: %s", p)
            return 1

    info = ensure_interface_up(args.interface)
    if not info:
        LOG.error("AWDL interface %s is not available", args.interface)
        return 1

    sender_name = args.name or socket.gethostname()
    set_awdl_arpa(host_label_for(args.host_label, sender_name))

    if args.peer_ip:
        target_ip = args.peer_ip
        target_port = args.peer_port
        ensure_peer_neighbor(info.name, target_ip)
        return _send_to(args, info, paths, sender_name, target_ip, target_port)

    # The BLE wake and our mDNS stay up until the transfer ends: a Mac sending keeps
    # advertising through the whole connection (seen in captures); a phone that stops seeing the wake can drop
    # its AWDL presence while we connect.
    ble = BlueZAdvertiser(adapter_index=args.hci)
    if not args.no_ble:
        ble.start(build_wake_payload(args.contacts or ()))
    mdns = LinkLocalMdns(
        ifname=info.name,
        on_peer=lambda peer: ensure_peer_neighbor(info.name, peer.ipv6),
        on_source=lambda ip: ensure_peer_neighbor(info.name, ip, register=False),
    )
    mdns.start()
    try:
        deadline = time.monotonic() + args.timeout
        peers = []
        while time.monotonic() < deadline:
            mdns.send_query()
            peers = _merge_discovered_peers(info.name, mdns.peers())
            if peers and not args.to_model:  # with --to-model, collect every peer first
                break
            time.sleep(0.8)
        if not peers:
            LOG.error("No AirDrop peers found on %s within %.1fs", args.interface, args.timeout)
            return 1
        peer = peers[0]
        if args.to_model:
            def _refresh() -> list:
                mdns.send_query()
                return _merge_discovered_peers(info.name, mdns.peers())

            peer = _pick_by_model(info, peers, args.to_model, sender_name, args.model,
                                  refresh=_refresh)
            if peer is None:
                LOG.error("No peer answered /Discover with a model or name containing %r", args.to_model)
                return 1
        if args.peer_id:
            matched = [p for p in peers if p.instance_id == args.peer_id]
            if not matched:
                LOG.error("Peer %s not found", args.peer_id)
                return 1
            peer = matched[0]
        ensure_peer_neighbor(info.name, peer.ipv6)
        if args.transport in ("quic", "auto"):
            quic_port = _find_asquic_port(mdns, peer, args.timeout)
            if quic_port:
                try:
                    return _send_to(args, info, paths, sender_name, peer.ipv6, quic_port, quic=True)
                except Exception as exc:
                    if args.transport == "quic":
                        raise
                    LOG.warning("HTTP/3 send failed (%s); trying HTTPS", exc)
            elif args.transport == "quic":
                LOG.error("%s advertises no _asquic._udp service on host %s", peer.instance_id,
                          peer.host_name)
                return 1
        return _send_to(args, info, paths, sender_name, peer.ipv6, peer.port)
    finally:
        mdns.stop()
        ble.stop()


def _find_asquic_port(mdns: LinkLocalMdns, peer: AirDropPeer, timeout: float) -> int:
    """The UDP port of the peer's _asquic._udp service: the one on its _airdrop SRV host."""
    deadline = time.monotonic() + max(2.0, timeout)
    while time.monotonic() < deadline:
        found = mdns.asquic_endpoints(peer.host_name)
        if found:
            inst, host, port = found[0]
            LOG.info("%s: _asquic._udp %s on %s port %d", peer.instance_id, inst, host, port)
            return port
        mdns.send_query("_asquic._udp.local.")
        time.sleep(0.8)
    LOG.info("%s: no _asquic._udp service heard (all: %s)", peer.instance_id, mdns.asquic_endpoints())
    return 0


def _send_to(args, info, paths, sender_name: str, target_ip: str, target_port: int,
             quic: bool = False) -> int:
    cls = AirDropClient
    if quic:
        from .quic import make_quic_client
        cls = make_quic_client(AirDropClient, info.name)
        LOG.info("Sending over HTTP/3 to [%s]:%d", target_ip, target_port)
    client = cls(
        ipv6=target_ip,
        port=target_port,
        ifindex=info.ifindex,
        sender_name=sender_name,
        sender_model=args.model,
    )
    receiver = client.send_files(paths, args.upload_format)
    LOG.info(
        "Transfer complete to %s (%s)",
        receiver.get("ReceiverComputerName", target_ip),
        receiver.get("ReceiverModelName", "peer"),
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aurora-airdrop",
        description="Peer-to-peer file sharing over AWDL and BLE for Aurora Linux",
    )
    parser.add_argument("-i", "--interface", default="awdl0", help="AWDL network interface (default: awdl0)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Show AWDL interface status")

    p_recv = sub.add_parser("receive", help="Run AirDrop receiver daemon")
    p_recv.add_argument("-d", "--dir", default="~/Downloads/AirDrop", help="Directory for received files")
    p_recv.add_argument("-p", "--port", type=int, default=8770, help="HTTPS listen port (default: 8770)")
    p_recv.add_argument("--name", default=None, help="Advertised computer name")
    p_recv.add_argument("--model", default="MacBookAir", help="Advertised model name (default: MacBookAir)")
    p_recv.add_argument("--cert-dir", default=None, help="Directory for TLS certificate/key")
    p_recv.add_argument("--auto-accept", action="store_true", help="Accept incoming transfers without prompting")
    p_recv.add_argument("--quiet-start", type=float, default=20.0, metavar="SECONDS",
                        help="When the AWDL interface is down: bring it up with nothing published "
                             "for SECONDS first (default 20; 0 = publish at once)")
    p_recv.add_argument("--down-on-exit", action="store_true",
                        help="Take the AWDL interface down when the receiver stops (AirDrop off)")
    p_recv.add_argument("--hci", type=int, default=0, help="Bluetooth adapter index for BLE wake listener")
    p_recv.add_argument("--no-ble", action="store_true", help="Disable BLE wake listener")
    p_recv.add_argument("--no-service-tlvs", action="store_true",
                        help="Never put our services in the AWDL frames (peers find us by mDNS only)")
    p_recv.add_argument("--flags", type=lambda v: int(v, 0), default=DEFAULT_AIRDROP_FLAGS,
                        help="AirDrop receiver flags advertised in mDNS and the AWDL service TLVs "
                             f"(default: {DEFAULT_AIRDROP_FLAGS:#x})")
    p_recv.add_argument("--quic", action="store_true",
                        help="Also receive over HTTP/3 (QUIC) and advertise <UUID>._asquic._udp (needs aioquic)")
    p_recv.add_argument("--quic-port", type=int, default=0, help="UDP port for --quic (default: any)")
    p_recv.add_argument("--quic-instance", default=None, help="_asquic._udp instance name (default: a new UUID)")
    p_recv.add_argument("--quic-log-dir", default=None,
                        help="Keep every HTTP/3 request (headers + body) here, for analysis")
    p_recv.add_argument("--quic-tlv", action="store_true",
                        help="With --quic, put the _asquic PTR in the AWDL service TLVs too")
    p_recv.add_argument("--keep-failed", default=None,
                        help="Directory to keep uploads that could not be unpacked (they are the sender's files)")
    p_recv.add_argument("--instance-id", default=None,
                        help="12-hex AirDrop instance ID (default: one per boot, the same for every run)")
    p_recv.add_argument("--host-label", default=None,
                        help='Host name label for the SRV target, AAAA and AWDL arpa TLV (default: the computer '
                             'name; "random": a new UUID for this run)')

    p_disc = sub.add_parser("discover", help="Wake and discover nearby AirDrop peers")
    p_disc.add_argument("-t", "--timeout", type=float, default=6.0, help="Discovery timeout in seconds")
    p_disc.add_argument("--hci", type=int, default=0, help="Bluetooth adapter index for BLE wake")
    p_disc.add_argument("--no-ble", action="store_true", help="Do not transmit BLE proximity wake")
    p_disc.add_argument("--contacts", action="append", default=[], help="Contact email/phone to hash into BLE wake")

    p_send = sub.add_parser("send", help="Send files or directories to a nearby AirDrop peer")
    p_send.add_argument("files", nargs="+", help="Files or directories to send")
    p_send.add_argument("--peer-id", default=None, help="Target peer mDNS instance ID")
    p_send.add_argument("--peer-ip", default=None, help="Direct target IPv6 address (skip mDNS)")
    p_send.add_argument("--peer-port", type=int, default=8770, help="Target HTTPS port with --peer-ip")
    p_send.add_argument("--name", default=None, help="Sender computer name")
    p_send.add_argument("--model", default="MacBookAir", help="Sender model name (default: MacBookAir)")
    p_send.add_argument("--host-label", default=None,
                        help='Host name label for the AWDL arpa TLV (default: the computer name; "random": a new UUID)')
    p_send.add_argument("-t", "--timeout", type=float, default=8.0, help="Discovery timeout in seconds")
    p_send.add_argument("--hci", type=int, default=0, help="Bluetooth adapter index for BLE wake")
    p_send.add_argument("--no-ble", action="store_true", help="Do not transmit BLE proximity wake")
    p_send.add_argument("--contacts", action="append", default=[], help="Contact email/phone to hash into BLE wake")
    p_send.add_argument("--to-model", default=None,
                        help="Send to the first peer whose /Discover model or computer name contains this "
                             "(an iPhone sends no model: give a part of its name)")
    p_send.add_argument("--transport", choices=("tcp", "quic", "auto"), default="tcp",
                        help="HTTPS (default), HTTP/3 to the peer's _asquic._udp service, or HTTP/3 "
                             "falling back to HTTPS")
    p_send.add_argument("--upload-format", choices=("gzip", "framed"), default="framed",
                        help="Upload body: the iPhone's DVZip frames (default, chunked) or one gzip CPIO stream")

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s.%(msecs)03d %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if args.command == "status":
        return cmd_status(args)
    if args.command == "receive":
        return cmd_receive(args)
    if args.command == "discover":
        return cmd_discover(args)
    if args.command == "send":
        return cmd_send(args)
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
