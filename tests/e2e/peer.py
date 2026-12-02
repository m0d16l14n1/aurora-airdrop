# SPDX-License-Identifier: GPL-2.0-only
"""The other device in the end-to-end test: an Engine on the far end of the veth pair.

Commands, one per line on the FIFO given as argv[2]: "send <path>", "policy accept|decline",
"quit". Every engine event is appended to argv[3] as one JSON line.
"""

import json
import logging
import sys
import threading
import time
from pathlib import Path

from aurora_awdl.engine import Engine

ifname, fifo, events_path = sys.argv[1], sys.argv[2], sys.argv[3]
logging.basicConfig(level=logging.INFO, format="peer %(asctime)s %(name)s %(message)s")
policy = {"accept": True}
lock = threading.Lock()


def emit(kind, payload):
    payload = {k: (v.hex()[:16] if isinstance(v, bytes) else v) for k, v in payload.items()}
    with lock, open(events_path, "a") as f:
        f.write(json.dumps({"t": time.time(), "kind": kind, **payload}) + "\n")
    if kind == "offer":
        threading.Thread(target=lambda: (time.sleep(1.0), eng.answer(payload["id"], policy["accept"])),
                         daemon=True).start()


eng = Engine(emit=emit, ifname=ifname, computer_name="Test iPhone", model="iPhone",
             ble=False, quiet_start=0, neighbors=False, staging_dir=Path("/tmp/peer-in"))
eng.set_enabled(True)
while not eng.enabled:
    if eng.status == "error":
        sys.exit(f"peer engine did not start: {eng.status_detail}")
    time.sleep(0.2)
eng.set_receiving(600)
eng.browse(True)
with open(fifo) as cmds:
    for line in cmds:
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "quit":
            break
        if parts[0] == "resolve":  # ask the first peer its name again (/Discover)
            peers = eng.peers()
            if peers:
                eng._resolve(peers[0]["id"])
                emit("resolved", {"name": eng.peers()[0].get("name", "")})
            continue
        if parts[0] == "policy":
            policy["accept"] = parts[1] == "accept"
        elif parts[0] == "send":
            for _ in range(60):
                peers = eng.peers()
                if peers and peers[0].get("resolved"):
                    break
                time.sleep(0.5)
            if not peers:
                emit("error", {"what": "no peers to send to"})
                continue
            eng.send(peers[0]["id"], [Path(parts[1])])
eng.shutdown()
