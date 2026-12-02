# SPDX-License-Identifier: GPL-2.0-only
"""Read and drive aurora-awdld over D-Bus: the test's checks (system bus unless
AURORA_AWDL_BUS=session)."""

import os
import sys
import time

from gi.repository import Gio, GLib

bus = Gio.bus_get_sync(Gio.BusType.SESSION if os.environ.get("AURORA_AWDL_BUS") == "session"
                      else Gio.BusType.SYSTEM, None)


def call(method, args=None, fdlist=None):
    if fdlist is not None:
        out, _ = bus.call_with_unix_fd_list_sync("org.aurora.Awdl1", "/org/aurora/Awdl1",
                                                 "org.aurora.Awdl1", method, args, None,
                                                 Gio.DBusCallFlags.NONE, 60000, fdlist, None)
    else:
        out = bus.call_sync("org.aurora.Awdl1", "/org/aurora/Awdl1", "org.aurora.Awdl1",
                            method, args, None, Gio.DBusCallFlags.NONE, 60000, None)
    return out.unpack() if out is not None else None


def wait(pred, what, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            v = pred()
        except GLib.Error:  # the service is (re)starting and not on the bus yet
            v = None
        if v:
            return v
        time.sleep(0.5)
    sys.exit(f"timeout waiting for {what}")


cmd = sys.argv[1]
if cmd == "enable":
    call("SetEnabled", GLib.Variant("(b)", (True,)))
    wait(lambda: call("GetState")[0]["enabled"], "enabled")
elif cmd == "disable":
    call("SetEnabled", GLib.Variant("(b)", (False,)))
elif cmd == "receive":
    call("SetReceiving", GLib.Variant("(i)", (int(sys.argv[2]),)))
elif cmd == "state":
    print(call("GetState")[0])
elif cmd == "wait-state":
    key, want = sys.argv[2], sys.argv[3] == "true"
    wait(lambda: bool(call("GetState")[0].get(key)) == want, f"{key}={want}")
elif cmd == "wait-peer":
    p = wait(lambda: [x for x in call("GetPeers")[0] if x.get("resolved")], "a resolved peer")
    print(p[0]["id"], p[0]["name"], p[0]["kind"])
elif cmd == "wait-no-offer":
    wait(lambda: not call("GetOffers")[0], "no offer left")
elif cmd == "wait-offer":
    o = wait(lambda: call("GetOffers")[0], "an offer")
    print(o[0]["id"], o[0]["sender"], [f["name"] for f in o[0]["files"]])
elif cmd == "answer":
    o = wait(lambda: call("GetOffers")[0], "an offer")
    print(call("Answer", GLib.Variant("(sb)", (o[0]["id"], sys.argv[2] == "accept")))[0])
elif cmd == "send":
    peer = wait(lambda: [x for x in call("GetPeers")[0] if x.get("resolved")], "a peer")[0]
    fdl = Gio.UnixFDList()
    fd = os.open(sys.argv[2], os.O_RDONLY)
    h = fdl.append(fd)
    os.close(fd)
    print(call("Send", GLib.Variant("(sasah)", (peer["id"], [os.path.basename(sys.argv[2])], [h])), fdl)[0])
elif cmd == "wait-transfer":
    want = sys.argv[2]
    t = wait(lambda: [x for x in call("GetTransfers")[0] if x["state"] == want], f"a transfer {want}", 90)
    print(t[-1]["id"], t[-1]["direction"], t[-1]["state"], list(t[-1]["files"]), list(t[-1].get("paths", [])))
