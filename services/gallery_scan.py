"""Exact, scoped dHash components shared by overview, preview and duplicate listing."""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from typing import Any

from ..store import VisualStore
from ..store.gallery import CHANGE_WINDOW
from .gallery_scope import group_origin


def eligible(mode: str, origin: str) -> bool:
    # Never collapse aliases across instances or infer ownership from a private UMO.
    if mode not in {"public", "group", "pending"}:
        return False
    if not origin:
        return mode != "group"
    try:
        return group_origin(origin) == origin
    except ValueError:
        return False


def _bits(mask: int):
    while mask:
        low = mask & -mask
        yield low.bit_length() - 1
        mask ^= low


class _Partition:
    """One exact (scope, origin, hash width). Identical hashes share one vertex.

    Keep adjacency bitsets, not just a union-find tree. Deleting a bridge can
    split a component without repeating any Hamming tests among surviving nodes.
    """

    def __init__(self, width: int, threshold: int) -> None:
        self.width, self.threshold = width, threshold
        self.members: dict[int, set[str]] = defaultdict(set)
        self.positions: dict[int, int] = {}
        self.links: list[int] = []
        self.free: list[int] = []
        self.groups: list[tuple[str, ...]] = []
        self.comparisons = 0

    def update(self) -> None:
        self.comparisons = 0
        removed = self.positions.keys() - self.members.keys()
        if removed:
            dead = 0
            for value in removed:
                index = self.positions.pop(value)
                self.free.append(index)
                self.links[index] = 0
                dead |= 1 << index
            self.links = [mask & ~dead for mask in self.links]
        added = self.members.keys() - self.positions.keys()
        if added:
            self._connect(added)

        by_index = {index: value for value, index in self.positions.items()}
        remaining = (1 << len(self.links)) - 1
        for i in self.free:
            remaining ^= 1 << i
        self.groups = []
        while remaining:
            frontier = remaining & -remaining
            members = []
            while frontier:
                remaining &= ~frontier
                adjacent = 0
                for i in _bits(frontier):
                    members.extend(self.members[by_index[i]])
                    adjacent |= self.links[i]
                frontier = adjacent & remaining
            if len(members) > 1:
                self.groups.append(tuple(sorted(members)))

    def _connect(self, added: set[int]) -> None:
        # At most T different bits leave at least one of T+1 disjoint bands
        # identical. For short hashes or high T a direct integer XOR is cheaper.
        count = self.threshold + 1
        step = self.width // count
        bands = []
        if step >= 9 and count <= 32 and len(self.members) >= 256:
            bands = [(i * step, (1 << step) - 1, defaultdict(list)) for i in range(count)]

        def index(value: int) -> None:
            for shift, mask, bucket in bands:
                bucket[(value >> shift) & mask].append(value)

        if bands:
            for old in self.positions:
                index(old)
        for value in added:
            if self.free:
                i = self.free.pop()
            else:
                i = len(self.links)
                self.links.append(0)
            bit = 1 << i
            if bands:
                candidates: set[int] = set()
                for shift, mask, bucket in bands:
                    candidates.update(bucket.get((value >> shift) & mask, ()))
                prior = candidates
            else:
                prior = self.positions.keys()
            self.comparisons += len(prior)
            neighbors = 0
            for other in prior:
                if (other ^ value).bit_count() <= self.threshold:
                    j = self.positions[other]
                    neighbors |= 1 << j
                    self.links[j] |= bit
            self.links[i] = neighbors
            self.positions[value] = i
            index(value)


@dataclass(frozen=True)
class Scan:
    revision: int
    threshold: int
    scanned_at: float
    groups: tuple[tuple[str, ...], ...]
    comparisons: int
    changed: int


_Key = tuple[str, str, int]


class _Graph:
    def __init__(self, threshold: int) -> None:
        self.threshold = threshold
        self.partitions: dict[_Key, _Partition] = {}
        self.rows: dict[str, tuple[_Key, int]] = {}
        self.result: Scan | None = None

    def apply(self, revision: int, changes: list[Any]) -> Scan:
        dirty: set[_Key] = set()
        for sid, mode, origin, phash in changes:
            previous = self.rows.pop(sid, None)
            if previous:
                key, value = previous
                part = self.partitions[key]
                part.members[value].remove(sid)
                if not part.members[value]:
                    del part.members[value]
                dirty.add(key)
            if not phash or not eligible(mode, origin) or not re.fullmatch("[0-9a-fA-F]+", phash):
                continue
            key = (mode, origin, len(phash) * 4)
            if key not in self.partitions:
                self.partitions[key] = _Partition(key[2], self.threshold)
            value = int(phash, 16)
            self.rows[sid] = key, value
            self.partitions[key].members[value].add(sid)
            dirty.add(key)
        comparisons = 0
        for key in dirty:
            part = self.partitions[key]
            if not part.members:
                del self.partitions[key]
                continue
            part.update()
            comparisons += part.comparisons
        groups = sorted((g for p in self.partitions.values() for g in p.groups), key=lambda g: (-len(g), g))
        self.result = Scan(revision, self.threshold, time.time(), tuple(groups), comparisons, len(changes))
        return self.result


class GalleryScan:
    """Serialize scans in worker threads. Overview reads only published immutable results."""

    def __init__(self, store: VisualStore) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._graphs: OrderedDict[int, _Graph] = OrderedDict()
        self._published: dict[int, Scan] = {}

    def status(self, threshold: int) -> tuple[dict[str, Any], frozenset[str] | None]:
        result = self._published.get(threshold)
        revision = self.store.fetchone("SELECT revision FROM gallery_version")["revision"]
        current = bool(result and result.revision == revision)
        return {
            "threshold": threshold, "revision": revision, "current": current,
            "scanned_at": result.scanned_at if result else None,
            "count": len(result.groups) if result else 0,
        }, frozenset(sid for group in result.groups for sid in group) if current else None

    def run(self, threshold: int) -> Scan:
        threshold = max(0, min(128, int(threshold)))
        with self._lock:
            graph = self._graphs.get(threshold)
            with self.store.pending_transaction() as db:
                if not db.in_transaction:
                    db.execute("BEGIN")
                revision = db.execute("SELECT revision FROM gallery_version").fetchone()[0]
                last = graph.result.revision if graph and graph.result else -1
                if graph and last == revision:
                    self._graphs.move_to_end(threshold)
                    return graph.result
                if graph is None or last < 0 or not 0 < revision - last <= CHANGE_WINDOW:
                    graph = _Graph(threshold)
                    changes = db.execute(
                        "SELECT sticker_id,scope_mode,origin_scope,phash FROM stickers WHERE phash<>''"
                    ).fetchall()
                else:
                    changes = db.execute(
                        "SELECT c.sticker_id,s.scope_mode,s.origin_scope,s.phash FROM gallery_changes c "
                        "LEFT JOIN stickers s USING(sticker_id) WHERE c.revision>?", (last,)
                    ).fetchall()
            # Do not hold the store lock during CPU work. A failed update must
            # never be reused as the starting point for a later delta.
            self._graphs.pop(threshold, None)
            result = graph.apply(revision, changes)
            self._graphs[threshold] = graph
            if len(self._graphs) > 3:
                self._graphs.popitem(last=False)
            self._published = {th: g.result for th, g in self._graphs.items() if g.result}
            return result
