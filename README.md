# aurora-airdrop

Peer-to-peer file sharing over AWDL (`awdl0`) and Bluetooth Low Energy for Aurora Linux.

## Components

- **BLE proximity wake (`aurora_airdrop/ble.py`)**: Encodes and parses short BLE manufacturer-specific wake advertisements and optionally broadcasts them via BlueZ `btmgmt` so nearby peers bring up their peer-to-peer Wi-Fi radio.
- **AWDL interface management (`aurora_airdrop/awdl.py`)**: Brings `awdl0` up, assigns its RFC 4291 EUI-64 IPv6 link-local address (`fe80::/64`), and optionally updates kernel peer cache state.
- **Link-local mDNS (`aurora_airdrop/mdns.py`)**: Zero-dependency RFC 6762/6763 `_airdrop._tcp.local.` advertiser and browser pinned strictly to `awdl0` multicast (`ff02::fb:5353`).
- **HTTPS transfer protocol (`aurora_airdrop/http_proto.py`)**: IPv6 link-local TLS server and client implementing `POST /Discover`, `POST /Ask`, and `POST /Upload` with binary property lists and hardened gzip + POSIX `odc` CPIO archiving (`aurora_airdrop/archive.py`).

## Usage

```bash
# Inspect awdl0
aurora-airdrop status

# Receive incoming files into ~/Downloads/AirDrop
aurora-airdrop receive --interface awdl0 --dir ~/Downloads/AirDrop

# Discover nearby peers
aurora-airdrop discover --interface awdl0

# Send files or folders
aurora-airdrop send --interface awdl0 photo.jpg notes.md
```

## Testing with an iPhone or a Mac

You need a Mac with an N1 Wi-Fi/Bluetooth chip running a kernel with the `awdl0` interface
(aurora-silicon/linux#3462), BlueZ and `iproute2`. The receiver and sender bring `awdl0` up and
write the driver's debugfs files, so run them as root.

```bash
git clone https://github.com/m0d16l14n1/aurora-airdrop && cd aurora-airdrop
sudo install -m 644 packaging/80-centauri-awdl.rules /etc/udev/rules.d/   # or: nmcli dev set awdl0 managed no
sudo sysctl -w net.ipv6.conf.awdl0.disable_ipv6=0 net.ipv6.conf.awdl0.accept_dad=0
```

On the iPhone: Settings > General > AirDrop > Everyone for 10 Minutes, screen unlocked, close to the Mac.

**Receive** (phone to Linux): start the receiver, then share a photo or file on the phone and pick
this Mac in the AirDrop row. Files land in `--dir`.

```bash
sudo python3 -m aurora_airdrop.cli -v receive --auto-accept --dir /tmp/airdrop-in
```

**Send** (Linux to phone): with the phone's AirDrop sheet open, give part of its name
(an iPhone's replies carry no model):

```bash
sudo python3 -m aurora_airdrop.cli -v send --to-model iPhone -t 8 photo.jpg
```

Accept on the phone. If the phone refuses the default upload body, try `--upload-format gzip`.

**A Mac** works the same way. To receive, start the receiver as above, then on the Mac drag a
file from a Finder window onto this machine's name in Finder's AirDrop window. To send, keep
the Mac's AirDrop window open and pick it with `--to-model Mac`:

```bash
sudo python3 -m aurora_airdrop.cli -v send --to-model Mac -t 8 notes.md
```

If a Mac shows this machine but its send never starts or keeps saying Waiting, while an
iPhone gets through, quit and reopen Finder on the Mac (or restart it) and try again.

When reporting, include your Mac model, the kernel commit, what was sent each way and whether it
arrived, and `sudo cat /sys/kernel/debug/apple_centauri/*/awdl_status` after the transfer, with
MAC addresses removed. Leave out file names and device names.

## Packaging

- `packaging/80-centauri-awdl.rules`: Keeps `awdl0` unmanaged by NetworkManager.
- `packaging/aurora-airdrop.service`: Systemd user unit for the receiver daemon.

## Unit tests

```bash
python3 -m unittest discover -s tests -v
```

## License

GPL-2.0-only, see `LICENSE`. Written for Aurora from public protocol descriptions and our own captures
of transfers between our own devices. It contains no vendor code, binaries or captured data.
