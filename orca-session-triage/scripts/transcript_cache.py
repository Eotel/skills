"""Summaries of session transcripts, kept so an unchanged file is not parsed again."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any

UNUSED_AFTER = 7 * 86400
LOCK_TIMEOUT = 5


class SummaryCache:
    """One JSON value per kind and file, valid while the file's inode, size, and mtime and the parser's source stay.

    Each value is committed as it is made, so a run killed at its time limit leaves its work to the next one. A
    database that cannot be used is reported once, and every file is parsed.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.parser = hashlib.sha256(Path(__file__).with_name("scan_sessions.py").read_bytes()).hexdigest()
        self.used: set[tuple[str, str]] = set()
        self.db: sqlite3.Connection | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(mode=0o600)
            self.db = sqlite3.connect(path, timeout=LOCK_TIMEOUT, isolation_level=None)
            self.db.execute("pragma journal_mode = wal")
            self.db.execute("pragma synchronous = normal")
            self.db.execute("create table if not exists summaries (kind text, file text, state text, value text, "
                            "used_at real, primary key (kind, file))")
        except (OSError, sqlite3.Error) as error:
            self._give_up(error)

    def summary(self, kind: str, path: Path, parse: Callable[[], Any], keep: Callable[[Any], bool]) -> Any:  # noqa: ANN401
        """The kept value of `path`, else what `parse` returns, kept for the next run when `keep` accepts it."""
        if self.db is None:
            return parse()
        stat = path.stat()
        state = f"{self.parser}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"
        key = (kind, str(path))
        try:
            found = self.db.execute("select value from summaries where kind = ? and file = ? and state = ?",
                                    (*key, state)).fetchone()
        except sqlite3.Error as error:
            self._give_up(error)
            return parse()
        if found:
            self.used.add(key)
            return json.loads(found[0])
        value = parse()
        if keep(value):
            try:
                self.db.execute("insert or replace into summaries values (?, ?, ?, ?, ?)",
                                (*key, state, json.dumps(value), time.time()))
            except sqlite3.Error as error:
                self._give_up(error)
        return value

    def close(self) -> None:
        """Drop the values no run has used for a week."""
        if self.db is None:
            return
        now = time.time()
        try:
            self.db.execute("begin")
            self.db.executemany("update summaries set used_at = ? where kind = ? and file = ?",
                                [(now, *key) for key in self.used])
            self.db.execute("delete from summaries where used_at < ?", (now - UNUSED_AFTER,))
            self.db.execute("commit")
        except sqlite3.Error as error:
            self._give_up(error)
            return
        self.db.close()
        self.db = None

    def _give_up(self, error: Exception) -> None:
        print(f"transcript cache unusable, reading the transcripts: {self.path}: {error}", file=sys.stderr)
        if self.db is not None:
            self.db.close()
            self.db = None
