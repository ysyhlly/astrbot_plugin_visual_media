"""Bound automatic, unreviewed image intake without evicting any existing media."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..models import StickerEntry
from ..store import VisualStore
from .sticker_utils import hamming_distance


class PendingLimitReached(ValueError):
    """A background attachment does not fit in the current review pool."""


class PendingPool:
    """The early check is advisory. The SQLite writer makes the final decision."""

    def __init__(self, store: VisualStore, config: Callable[[], dict[str, Any]]) -> None:
        self.store = store
        self.config = config
        self._blocked: tuple[tuple[int, int], float] | None = None
        self._probe_lock = asyncio.Lock()

    def limits(self) -> tuple[int, int]:
        cfg = self.config()
        count = int(cfg.get("steal_pool_capacity", 200))
        size = int(cfg.get("max_pending_disk_mb", 128))
        return count, size * 1024 * 1024

    @staticmethod
    def _fits(db: sqlite3.Connection, limits: tuple[int, int], size: int) -> bool:
        row = db.execute(
            "SELECT count(*),coalesce(sum(max(byte_size,0)),0) FROM stickers WHERE scope_mode='pending'"
        ).fetchone()
        return row[0] < limits[0] and row[1] + size <= limits[1]

    def _room(self, limits: tuple[int, int], size: int) -> bool:
        with self.store.pending_transaction() as db:
            return self._fits(db, limits, size)

    def invalidate(self) -> None:
        self._blocked = None

    async def available(self) -> bool:
        # Cache refusals only. Administrator changes take effect immediately. An
        # external removal or a different process can reopen the pool within 2 s.
        async with self._probe_lock:
            try:
                limits = self.limits()
                blocked = self._blocked
                if blocked and limits == blocked[0] and time.monotonic() < blocked[1]:
                    return False
                if await asyncio.to_thread(self._room, limits, 1):
                    self.invalidate()
                    return True
                self._blocked = (limits, time.monotonic() + 2.0)
            except (RuntimeError, sqlite3.Error, ValueError, TypeError):
                return False
            return False

    async def add(self, entry: StickerEntry, data: bytes, threshold: int | None) -> tuple[StickerEntry, bool]:
        if entry.scope_mode != "pending" or not data or len(data) != entry.byte_size:
            raise ValueError("Invalid pending sticker.")
        cancelled = threading.Event()
        try:
            return await asyncio.to_thread(self._commit, entry, data, threshold, cancelled)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    def _commit(
        self, entry: StickerEntry, data: bytes, threshold: int | None, cancelled: threading.Event
    ) -> tuple[StickerEntry, bool]:
        # An exact lookup is cheap, including for animated images without a perceptual hash.
        with self.store.pending_transaction() as db:
            existing = self.store.get_sticker_by_sha256(entry.sha256)
            if existing:
                return existing, False
            if cancelled.is_set() or not self._fits(db, self.limits(), len(data)):
                raise PendingLimitReached()

        # Stage with exclusive creation. Neither disk I/O nor decoding holds the DB writer.
        path = Path(entry.file_path)
        own_file = committed = False
        try:
            with path.open("xb") as fp:
                own_file = True
                fp.write(data)
            with self.store.pending_transaction() as db:
                if not db.in_transaction:
                    db.execute("BEGIN IMMEDIATE")
                existing = self.store.get_sticker_by_sha256(entry.sha256)
                if existing:
                    return existing, False
                if not self._fits(db, self.limits(), len(data)):
                    raise PendingLimitReached()
                if db.execute("SELECT 1 FROM gallery_reserved WHERE sha256=?", (entry.sha256,)).fetchone():
                    raise PendingLimitReached()
                if entry.phash and threshold is not None:
                    archived = db.execute("SELECT phash FROM gallery_reserved WHERE scope_mode='pending' AND phash<>''")
                    if any(hamming_distance(entry.phash, prior) <= threshold for (prior,) in archived):
                        raise PendingLimitReached()
                    matches = db.execute(
                        "SELECT sticker_id, phash FROM stickers WHERE scope_mode='pending' "
                        "AND phash<>'' ORDER BY updated_at DESC"
                    )
                    for sid, phash in matches:
                        if hamming_distance(entry.phash, phash) <= threshold:
                            duplicate = self.store.get_sticker(sid)
                            if duplicate:
                                return duplicate, False
                if cancelled.is_set():
                    raise PendingLimitReached()
                self.store.upsert_sticker(entry)
            committed = True
            return entry, True
        finally:
            if own_file and not committed:
                path.unlink(missing_ok=True)

