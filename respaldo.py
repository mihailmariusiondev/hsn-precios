#!/usr/bin/env python3
"""Back up and verify the price and subscription databases on a configured volume."""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import comun as c

mount_value = c.setting("HSN_BACKUP_MOUNT")
MOUNT = Path(mount_value).expanduser() if mount_value else None
BACKUPS = MOUNT / "hsnstore" if MOUNT else None
KEEP = 7
OWNED = re.compile(r"^\d{4}-\d{2}-\d{2}\.sqlite$")
OWNED_SUBS = re.compile(r"^\d{4}-\d{2}-\d{2}\.bot\.sqlite$")
SUBS = c.RAIZ_DATOS / "bot.sqlite"
SUBS_TABLES = ("suscripciones", "ajustes", "objetivos", "compras")


def open_readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)


def verify_prices(conn: sqlite3.Connection, day: str) -> None:
    """The copy on its own: a sound file, with the day it is named after as a complete photo whose rows are all
    there (the photo's own `filas` against the rows the copy holds). Nothing is compared with the live source."""
    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RuntimeError("SQLite integrity_check failed")
    photo = conn.execute("SELECT filas FROM fotos WHERE fecha=? AND ok=1", (day,)).fetchone()
    if photo is None:
        raise RuntimeError(f"the copy has no complete photo of {day}")
    rows = conn.execute("SELECT COUNT(*) FROM precios WHERE fecha=?", (day,)).fetchone()[0]
    if rows != photo[0] or rows == 0:
        raise RuntimeError(f"the copy holds {rows} rows of {day}, its photo says {photo[0]}")


def verify_subs(conn: sqlite3.Connection) -> None:
    """The bot copy on its own: a sound file whose tables can all be read."""
    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RuntimeError("subscriptions backup failed its check")
    for table in SUBS_TABLES:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()  # name comes from the constant above


def trash(path: Path) -> None:
    if path.exists():
        subprocess.run(["trash-put", str(path)], check=True, stdout=subprocess.DEVNULL)


def prepare() -> None:
    if MOUNT is None:
        raise RuntimeError("set HSN_BACKUP_MOUNT to a mounted backup filesystem")
    if not os.path.ismount(MOUNT):
        raise RuntimeError(f"{MOUNT} is not a mounted filesystem; refusing to back up onto the system disk")
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Owner-only read, write and directory traversal.
    os.chmod(BACKUPS, 0o700)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions


def staging(prefix: str) -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=BACKUPS)  # same directory = same device
    os.close(fd)
    return Path(name)


def publish(tmp: Path, target: Path) -> None:
    if tmp.stat().st_dev != BACKUPS.stat().st_dev:
        raise RuntimeError("staging and backup directory are on different filesystems; refusing non-atomic publication")
    os.replace(tmp, target)


def create() -> Path:
    if not c.BASE.is_file():
        raise RuntimeError("price database does not exist")
    prepare()
    tmp = staging("hsn-snapshot-")
    try:
        with closing(open_readonly(c.BASE)) as source:
            dates = source.execute("SELECT fecha FROM fotos WHERE ok=1 ORDER BY fecha DESC LIMIT 1").fetchone()
            if not dates:
                raise RuntimeError("no complete snapshot to back up")
            day = dates[0]
            with closing(sqlite3.connect(tmp)) as copy:
                source.backup(copy)
                # The copy inherits WAL mode; any later read-only open would then leave -wal/-shm sidecars behind.
                copy.execute("PRAGMA journal_mode=DELETE")
        with closing(open_readonly(tmp)) as copy:
            verify_prices(copy, day)
        target = BACKUPS / f"{day}.sqlite"
        publish(tmp, target)
    finally:
        trash(tmp)

    if SUBS.is_file():
        backup_subs(BACKUPS / f"{day}.bot.sqlite")
    for owned in (OWNED, OWNED_SUBS):
        copies = sorted((p for p in BACKUPS.iterdir() if owned.fullmatch(p.name)), reverse=True)
        for old in copies[KEEP:]:
            trash(old)
    return target


def backup_subs(target: Path) -> None:
    """The bot's subscriptions, targets, settings and purchases: online backup, checked as a file on its own."""
    prepare()
    tmp = staging("hsn-subs-")
    try:
        with closing(open_readonly(SUBS)) as source, closing(sqlite3.connect(tmp)) as copy:
            source.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
        with closing(open_readonly(tmp)) as copy:
            verify_subs(copy)
        publish(tmp, target)
    finally:
        trash(tmp)


def cli() -> int:
    parser = argparse.ArgumentParser(description="Create and verify local SQLite backups on the configured volume.")
    parser.parse_args()
    try:
        print(create())
    except (OSError, sqlite3.Error, RuntimeError, subprocess.CalledProcessError) as e:
        print(f"backup failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
