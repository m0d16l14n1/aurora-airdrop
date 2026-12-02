#!/bin/bash
# The desktop flow end to end, with real mouse clicks: the service (root, system bus, the shipped
# policy), the window and the tray icon (user tester, Xvfb, an Xfce panel as the tray host) and a
# scripted peer over a veth pair standing in for awdl0. D-Bus is only used to check results.
# Screenshots and logs go to /out. Run in a privileged container (see README).
set -u
. /src/tests/e2e/setup.sh
export DISPLAY=:99 LANG=C.UTF-8 LC_ALL=C.UTF-8
fail() { echo "FAIL: $*"; tail -20 $OUT/daemon.log; tail -5 $OUT/ui.log; exit 1; }
shot() { sleep ${2:-1}; import -window root $OUT/$1.png; echo "shot $1"; }
CTL() { sudo -u tester env PYTHONPATH=/src python3 /src/tests/e2e/ctl.py "$@"; }
win() { xdotool search --name "^AWDL$" | head -1; }
click() { xdotool mousemove --window "$(win)" "$1" "$2" click 1; }   # window coordinates
tray() { xdotool mousemove 1016 15 click "${1:-3}"; sleep 1; }       # the panel icon
menu() { xdotool mousemove 900 "$1" click 1; }                         # a tray menu row
daemon() {
  (ip netns exec a python3 -m aurora_awdl.daemon --no-ble --quiet-start 0 --no-neighbors \
     --no-polkit --allow-user tester --state-dir /tmp/state-a --name "Aurora Air" -v >> $OUT/daemon.log 2>&1 &)
}
peer_send() { echo "send $1" > /tmp/peer.fifo; }

daemon; sleep 2
(U python3 -m aurora_awdl.gtk_app > $OUT/ui.log 2>&1 &); sleep 4
xdotool windowmove "$(win)" 20 50; shot 01-off

# Turn On (the status page button), then Discoverable (the switch row)
click 279 490; CTL wait-state enabled true || fail "Turn On"
click 488 197; CTL wait-state discoverable true || fail "Discoverable"
grep -q '"discoverable": true' /tmp/state-a/state.json || fail "discoverable not saved"

mkfifo /tmp/peer.fifo
(ip netns exec b python3 /src/tests/e2e/peer.py awdlb /tmp/peer.fifo $OUT/peer-events.jsonl > $OUT/peer.log 2>&1 &)
(sleep 3000 > /tmp/peer.fifo &)
CTL wait-peer || fail "no peer"
shot 02-nearby 2

# the name others see: typed into the Name row, with the characters that break naive code
NAME='Nick’s Air, 15"/test; <ok> & _x_ 🚀'
click 280 148; xdotool key ctrl+a; xdotool type --delay 30 "$NAME"; xdotool key Return; sleep 1.5
CTL state | grep -qF "$NAME" || fail "name not applied"
python3 -c 'import json,sys; assert json.load(open("/tmp/state-a/state.json"))["name"] == sys.argv[1]' "$NAME" || fail "name not saved"
echo resolve > /tmp/peer.fifo; sleep 2
python3 - "$NAME" <<'PY' || fail "the peer does not see the new name"
import json, sys
names = [json.loads(l).get("name") for l in open("/out/peer-events.jsonl") if '"resolved"' in l]
assert names and names[-1] == sys.argv[1], names
PY
shot 02b-named 0.5

# 1. accept in the dialog
convert -size 640x480 gradient:'#4fb3ff-#1c6fe0' /tmp/photo.jpg
peer_send /tmp/photo.jpg; CTL wait-offer || fail "no offer"
shot 03-request 1.5
click 364 386; CTL wait-transfer done >/dev/null || fail "accept in the dialog"
f=/home/tester/Downloads/photo.jpg
[ -f $f ] && [ "$(stat -c %U $f)" = tester ] || fail "file not delivered to tester"
shot 04-received 1

# 2. decline in the dialog
peer_send /tmp/photo.jpg; CTL wait-offer >/dev/null || fail "no offer 2"; sleep 1
click 196 386; sleep 2
grep -q '"state": "declined"' $OUT/peer-events.jsonl || fail "decline in the dialog"

# 3. accept from the tray menu (the dialog must close, the file must arrive)
peer_send /tmp/photo.jpg; CTL wait-offer >/dev/null || fail "no offer 3"; sleep 1
tray 3; shot 05-tray-request 0.5
menu 148; CTL wait-no-offer || fail "tray accept left the offer"
for i in $(seq 1 40); do [ -f "/home/tester/Downloads/photo (1).jpg" ] && break; sleep 0.5; done
[ -f "/home/tester/Downloads/photo (1).jpg" ] || fail "accept from the tray"
[ "$(grep -c '"state": "declined"' $OUT/peer-events.jsonl)" = 1 ] || fail "the tray accept was taken as a decline"
shot 06-after-tray-accept 1

# 4. send: "Send Files with AWDL…" (--send), then a click on the tile
head -c 3000000 /dev/urandom > /home/tester/report.bin; chown tester /home/tester/report.bin
(U python3 -m aurora_awdl.gtk_app --send /home/tester/report.bin >/dev/null 2>&1 &); sleep 2
shot 07-send-pick 0.5
click 93 403
for i in $(seq 1 60); do cmp -s /home/tester/report.bin /tmp/peer-in/report.bin && break; sleep 0.5; done
cmp /home/tester/report.bin /tmp/peer-in/report.bin || fail "send by tile click"
shot 08-sent 1

# 5. the settings stay: restart the service, both switches come back on
pkill -f "^python3 -m aurora_awdl.daemon"; sleep 2; daemon
CTL wait-state enabled true || fail "AWDL not back on after a restart"
CTL wait-state discoverable true || fail "Discoverable not back on after a restart"
CTL state | grep -qF "$NAME" || fail "name lost in a restart"
shot 09-after-restart 2

# 6. the tray menu toggles: Discoverable off, then AWDL off
tray 3; shot 10-tray-menu 0.5
menu 97; CTL wait-state discoverable false || fail "tray Discoverable"
tray 3; menu 72; CTL wait-state enabled false || fail "tray AWDL off"
shot 11-off-from-tray 1.5

# 7. closing the window keeps the tray; clicking the icon brings the window back
click 531 28; sleep 1
[ -z "$(xdotool search --onlyvisible --name '^AWDL$' 2>/dev/null)" ] || fail "window did not close"
pgrep -f "aurora_awdl.gtk_app" >/dev/null || fail "the app quit with the window (tray gone)"
tray 1; sleep 1
[ -n "$(xdotool search --onlyvisible --name '^AWDL$')" ] || fail "tray click did not reopen the window"
shot 12-reopened 1
echo "ALL PASS"
