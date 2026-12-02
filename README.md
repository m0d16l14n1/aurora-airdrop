# aurora-awdl

AirDrop-like file sharing with iPhones, iPads and Macs nearby for Aurora Linux, over AWDL
(`awdl0`, the N1 chip's peer-to-peer Wi-Fi link) and Bluetooth Low Energy. The name is the link,
not one feature: Sidecar- and Handoff-like features are planned on the same stack.

## Install

On an N1 Mac running Aurora Linux with a kernel that has `awdl0` (aurora-silicon/linux#3462),
Arch Linux ARM / Omarchy, Debian or Fedora:

```bash
curl -fsSL https://raw.githubusercontent.com/m0d16l14n1/aurora-awdl/main/install.sh | sudo bash
```

It installs the dependencies (Python 3 with PyGObject, GTK 4, libadwaita, iproute2, openssl, BlueZ,
polkit), the code into `/usr/lib/aurora-awdl`, the `aurora-awdl`, `aurora-awdld` and
`aurora-awdl-gtk` commands, the service, D-Bus and polkit files, the app entry, the autostart entry
(the panel icon at login) and the udev rule that keeps NetworkManager off `awdl0`. It lets the user
who ran `sudo` use the service without a polkit prompt, stops the command-line receiver (it holds
`awdl0` too), starts the service and puts the panel icon in the running session. Then open **AWDL**
from the app menu or the panel icon, turn it on and switch on **Discoverable** to receive.

Remove it with `... | sudo bash -s -- --uninstall` (add `--purge` to drop the saved settings in
`/var/lib/aurora-awdl`). From a checkout: `sudo ./install.sh [--uninstall] [--no-deps]`. NixOS:
not with this script.

## Components

- **BLE proximity wake (`aurora_awdl/ble.py`)**: Encodes and parses short BLE manufacturer-specific wake advertisements and optionally broadcasts them via BlueZ `btmgmt` so nearby peers bring up their peer-to-peer Wi-Fi radio.
- **AWDL interface management (`aurora_awdl/awdl.py`)**: Brings `awdl0` up, assigns its RFC 4291 EUI-64 IPv6 link-local address (`fe80::/64`), and optionally updates kernel peer cache state.
- **Link-local mDNS (`aurora_awdl/mdns.py`)**: Zero-dependency RFC 6762/6763 `_airdrop._tcp.local.` advertiser and browser pinned strictly to `awdl0` multicast (`ff02::fb:5353`).
- **HTTPS transfer protocol (`aurora_awdl/http_proto.py`)**: IPv6 link-local TLS server and client implementing `POST /Discover`, `POST /Ask`, and `POST /Upload` with binary property lists and hardened gzip + POSIX `odc` CPIO archiving (`aurora_awdl/archive.py`).

## Usage

```bash
# Inspect awdl0
aurora-awdl status

# Receive incoming files into ~/Downloads/AWDL
aurora-awdl receive --interface awdl0 --dir ~/Downloads/AWDL

# Discover nearby peers
aurora-awdl discover --interface awdl0

# Send files or folders
aurora-awdl send --interface awdl0 photo.jpg notes.md
```

## Testing with an iPhone or a Mac

You need a Mac with an N1 Wi-Fi/Bluetooth chip running a kernel with the `awdl0` interface
(aurora-silicon/linux#3462), BlueZ and `iproute2`. The receiver and sender bring `awdl0` up and
write the driver's debugfs files, so run them as root.

```bash
git clone https://github.com/m0d16l14n1/aurora-awdl && cd aurora-awdl
sudo install -m 644 packaging/80-centauri-awdl.rules /etc/udev/rules.d/   # or: nmcli dev set awdl0 managed no
sudo sysctl -w net.ipv6.conf.awdl0.disable_ipv6=0 net.ipv6.conf.awdl0.accept_dad=0
```

On the iPhone: Settings > General > AirDrop (the iPhone's own menu name) > Everyone for 10 Minutes, screen unlocked, close to the Mac.

**Receive** (phone to Linux): start the receiver, then share a photo or file on the phone and pick
this Mac in the AWDL row. Files land in `--dir`.

```bash
sudo python3 -m aurora_awdl.cli -v receive --auto-accept --dir /tmp/awdl-in
```

**Send** (Linux to phone): with the phone's AWDL sheet open, give part of its name
(an iPhone's replies carry no model):

```bash
sudo python3 -m aurora_awdl.cli -v send --to-model iPhone -t 8 photo.jpg
```

Accept on the phone. If the phone refuses the default upload body, try `--upload-format gzip`.

**A Mac** works the same way. To receive, start the receiver as above, then on the Mac drag a
file from a Finder window onto this machine's name in Finder's AWDL window. To send, keep
the Mac's AWDL window open and pick it with `--to-model Mac`:

```bash
sudo python3 -m aurora_awdl.cli -v send --to-model Mac -t 8 notes.md
```

If a Mac shows this machine but its send never starts or keeps saying Waiting, while an
iPhone gets through, quit and reopen Finder on the Mac (or restart it) and try again.

When reporting, include your Mac model, the kernel commit, what was sent each way and whether it
arrived, and `sudo cat /sys/kernel/debug/apple_centauri/*/awdl_status` after the transfer, with
MAC addresses removed. Leave out file names and device names.

## Desktop app ("AWDL")

![The AWDL window and its panel icon: a name with symbols, an incoming request answered from the panel menu, sent and received files, the menu](docs/awdl-ui.png)

One GTK 4 / libadwaita window for Plasma, GNOME and Hyprland, plus an icon in the panel next to
Wi-Fi and Bluetooth:

- **Window:** a switch that turns AWDL on and off; **Name** (what iPhones and Macs show for this
  computer: any printable text, at most 63 characters; control and invisible formatting characters
  are dropped); **Discoverable** (one switch: while on, everyone nearby can send here, and it
  stays on until switched off, also across restarts); the devices nearby as tiles (click one to
  pick files, or drop files on it); Accept / Decline for incoming files (a dialog, or a
  notification while the window is hidden); recent transfers with Open and Show in Folder.
- **Panel icon:** a StatusNotifierItem with a menu: Open AWDL, AWDL on/off, Discoverable, the
  requests waiting for an answer (Accept / Decline), the devices nearby, Quit. A click opens the
  window. Plasma's system tray and Waybar's tray (Omarchy, Hyprland) show it as is; GNOME needs
  the AppIndicator extension. With the icon shown, closing the window keeps the app running.
- `aurora-awdld` (root, `packaging/systemd/aurora-awdld.service`) owns the radio and the
  protocol and is on the system bus as `org.aurora.Awdl1`. Callers need the polkit action
  `org.aurora.awdl.use` (allowed for the active local session). Files to send are passed as
  file descriptors, so the service never opens a user's paths; files received are moved into the
  accepting user's Downloads by a child process running as that user (`mover.py`). It remembers
  AWDL on/off, Discoverable and the name in `/var/lib/aurora-awdl/state.json`.
- `aurora-awdl-gtk` is the window and the panel icon (`packaging/desktop/org.aurora.Awdl.desktop`);
  `--send FILE...` opens it to pick a device (the KDE service menu entry uses this) and
  `--background` starts it without a window (the autostart entry, so the icon is there at login).

Install from a checkout: `pip install .`, then copy `packaging/dbus/org.aurora.Awdl1.conf` to
`/usr/share/dbus-1/system.d/`, `packaging/dbus/org.aurora.Awdl1.service` to
`/usr/share/dbus-1/system-services/`, the polkit policy to `/usr/share/polkit-1/actions/`, the
unit to `/usr/lib/systemd/system/`, the desktop entries to `/usr/share/applications/` (and the
autostart one to `/etc/xdg/autostart/`), `org.aurora.Awdl.svg` to
`/usr/share/icons/hicolor/scalable/apps/` and the three `-symbolic` icons to
`/usr/share/icons/hicolor/symbolic/apps/`. Disable the command-line receiver
(`systemctl --user disable --now aurora-awdl.service`) first: both use `awdl0` and port 8770.

## Packaging

- `packaging/80-centauri-awdl.rules`: Keeps `awdl0` unmanaged by NetworkManager.
- `packaging/aurora-awdl.service`: Systemd user unit for the command-line receiver.
- `packaging/{systemd,dbus,polkit,desktop,icons}/`: the desktop app and its service.

## Unit tests

```bash
python3 -m unittest tests/test_awdl.py tests/test_desktop.py -v
```

## End-to-end test (no radio)

`tests/e2e/run.sh` runs the whole desktop flow in one privileged container with real mouse clicks
(xdotool): the service as root on the system bus with the shipped D-Bus policy, the window and the
panel icon as a user under Xvfb with an Xfce panel as the tray host, and a scripted peer in a
second network namespace over a veth pair standing in for `awdl0`. It turns AWDL and Discoverable
on, renames the computer to a name full of symbols (and checks the peer sees it), accepts a file in
the dialog, declines one, accepts one from the panel menu, sends a file by clicking a device,
restarts the service (the settings come back), switches things off from the panel menu, and
closes and reopens the window from the panel icon. D-Bus is only used to check the results.
Screenshots go to the output directory.

```bash
docker build -t aurora-awdl-e2e tests/e2e
docker run --rm --privileged -v "$PWD:/src:ro" -v /tmp/out:/out aurora-awdl-e2e bash /src/tests/e2e/run.sh
```

`tests/e2e/systemd/run.sh` covers what that one can't: the service installed by `install.sh` under
its real unit with systemd, polkitd and logind (see the script's header for the commands). It checks
polkit (a user without a rule is refused, a rule lets them in, a refusal is not cached as a grant,
the installing user is allowed), the unit's sandbox (system read-only, homes writable for the
mover), a receive into the user's Downloads and a send through the service, the settings after
`systemctl restart`, and the uninstall.

Not covered by either: the radio itself (BLE wake, the AWDL session, real Apple peers) and polkit's
"active local session" default, which needs a real seat.

## License

GPL-2.0-only, see `LICENSE`. Written for Aurora from public protocol descriptions and our own captures
of transfers between our own devices. It contains no vendor code, binaries or captured data.
