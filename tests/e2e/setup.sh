#!/bin/bash
# Test bed for the desktop flow: two network namespaces joined by a veth pair (awdl0 in "a",
# the peer's end in "b"), the system bus with the shipped policy, a session bus and an X
# display for user tester with an Xfce panel as the tray host. Sourced by run.sh.
export PYTHONPATH=/src PYTHONDONTWRITEBYTECODE=1
export SESSION_BUS=unix:path=/tmp/e2e-session
OUT=${OUT:-/out}; mkdir -p $OUT; chmod 777 $OUT
ip netns add a; ip netns add b
ip link add awdl0 type veth peer name awdlb
ip link set awdl0 netns a; ip link set awdlb netns b
ip -n a link set awdl0 address 02:aa:00:00:00:01; ip -n b link set awdlb address 02:bb:00:00:00:02
for n in a b; do ip -n $n link set lo up; done
# the system bus, with the policy file the package installs
install -D -m644 /src/packaging/dbus/org.aurora.Awdl1.conf /usr/share/dbus-1/system.d/org.aurora.Awdl1.conf
mkdir -p /run/dbus; dbus-daemon --system --fork
# the user's session: bus, display, panel
sudo -u tester dbus-daemon --session --address=$SESSION_BUS --fork
Xvfb :99 -screen 0 1100x780x24 >/dev/null 2>&1 &
sleep 1
U() { sudo -u tester env DISPLAY=:99 DBUS_SESSION_BUS_ADDRESS=$SESSION_BUS XDG_RUNTIME_DIR=/tmp/xdg-tester \
      PYTHONPATH=/src PYTHONDONTWRITEBYTECODE=1 GSK_RENDERER=cairo GTK_A11Y=none NO_AT_BRIDGE=1 "$@"; }
mkdir -p /tmp/xdg-tester; chown tester /tmp/xdg-tester; chmod 700 /tmp/xdg-tester
X=/home/tester/.config/xfce4/xfconf/xfce-perchannel-xml; mkdir -p $X
cp /src/tests/e2e/xfce/xfce4-panel.xml $X/; chown -R tester /home/tester/.config
U xfce4-panel --disable-wm-check > $OUT/panel.log 2>&1 &
sleep 2
