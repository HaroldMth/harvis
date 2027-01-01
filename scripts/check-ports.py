#!/usr/bin/env python3
"""Fail if another Linux account already listens on a HARVIS port.

All accounts share the same ports, so a phone would silently talk to the other
account's server. Set HARVIS_IGNORE_PORTS=1 to continue anyway.
"""
from __future__ import annotations

import os
import pwd
import sys

PORTS = (18790, 18791, 18792, 18801)
TABLES = ("/proc/net/tcp", "/proc/net/tcp6")


def foreign_listeners(tables=TABLES, uid: int | None = None) -> dict[int, int]:
    uid = os.getuid() if uid is None else uid
    found: dict[int, int] = {}
    for table in tables:
        try:
            with open(table, encoding="ascii") as fh:
                rows = fh.readlines()[1:]
        except OSError:
            continue
        for row in rows:
            cols = row.split()
            if len(cols) < 8 or cols[3] != "0A":  # 0A = LISTEN
                continue
            port = int(cols[1].rsplit(":", 1)[1], 16)
            owner = int(cols[7])
            if port in PORTS and owner != uid:
                found[port] = owner
    return found


def main() -> int:
    found = foreign_listeners()
    if not found:
        return 0
    names = []
    for port, uid in sorted(found.items()):
        try:
            name = pwd.getpwuid(uid).pw_name
        except KeyError:
            name = str(uid)
        names.append(name)
        print(f"Port {port} is already used by the account '{name}'.")
    for name in sorted(set(names)):
        print(f"Stop its HARVIS first:  sudo loginctl disable-linger {name}; sudo pkill -u {name}")
    return 0 if os.environ.get("HARVIS_IGNORE_PORTS") == "1" else 1


if __name__ == "__main__":
    sys.exit(main())
