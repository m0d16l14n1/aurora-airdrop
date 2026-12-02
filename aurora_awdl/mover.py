# SPDX-License-Identifier: GPL-2.0-only
"""Run as the receiving user by aurora-awdld: move one transfer into their Downloads folder.

Self-contained (the service runs it with python -I): argv[1] is the staging directory of one
transfer, already owned by this user. Prints the final paths as a JSON list. Never overwrites:
a name that is taken gets " (1)", " (2)" ... before its extension, as a Mac does.
"""

import json
import os
from pathlib import Path
import shutil
import sys


def downloads_dir(home: Path) -> Path:
    """XDG_DOWNLOAD_DIR from ~/.config/user-dirs.dirs, else ~/Downloads."""
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "user-dirs.dirs"
    try:
        for line in cfg.read_text().splitlines():
            line = line.strip()
            if line.startswith("XDG_DOWNLOAD_DIR="):
                val = line.split("=", 1)[1].strip().strip('"').replace("$HOME", str(home))
                if val and val != str(home):
                    return Path(val)
    except OSError:
        pass
    return home / "Downloads"


def free_name(dest_dir: Path, name: str) -> Path:
    target = dest_dir / name
    if not os.path.lexists(target):
        return target
    stem, suffix = (name, "") if name.startswith(".") else (Path(name).stem, Path(name).suffix)
    n = 1
    while True:
        target = dest_dir / f"{stem} ({n}){suffix}"
        if not os.path.lexists(target):
            return target
        n += 1


def main() -> int:
    box = Path(sys.argv[1])
    dest = downloads_dir(Path(os.environ.get("HOME") or os.path.expanduser("~")))
    dest.mkdir(parents=True, exist_ok=True)
    out = []
    for entry in sorted(box.iterdir()):
        target = free_name(dest, entry.name)
        shutil.move(str(entry), str(target))
        out.append(str(target))
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
