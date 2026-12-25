"""Versioned in-memory sticker search index (pre-tokenized BM25 + L2-normalized embeddings)."""

from __future__ import annotations

import math
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..models import StickerEntry, StickerSearchResult
from ..store import VisualStore
from .sticker_utils import build_search_document, hamming_distance, tokenize_text

_BM25_K1, _BM25_B = 1.5, 0.75
_NP_SENTINEL = object()
_NP_MOD: Any = _NP_SENTINEL


def _get_numpy() -> Any:
    """Lazy-import numpy so importing visual_media never loads heavy native deps eagerly."""
    global _NP_MOD
    if _NP_MOD is _NP_SENTINEL:
        try:
            import numpy as np
            _NP_MOD = np
        except ImportError:  # pragma: no cover
            _NP_MOD = None
    return _NP_MOD


@dataclass(slots=True)
class StickerIndexSnapshot:
    """Immutable cached index snapshot for a ``(scope_modes, character, origin_scope)`` slice."""

    version: int
    entries: tuple[StickerEntry, ...]
    doc_sets: tuple[frozenset[str], ...]
    doc_norm_factors: tuple[float, ...]
    idf: dict[str, float]
    postings: dict[str, tuple[tuple[int, int], ...]]
    has_embeddings: bool
    emb_entry_indices: tuple[int, ...]
    emb_dim: int
    emb_matrix: Any
    emb_fallback: dict[int, tuple[float, ...]]


def _normalize_py_vec(vec: list[float]) -> tuple[float, ...] | None:
    norm = math.sqrt(sum(x * x for x in vec))
    return tuple(x / norm for x in vec) if norm > 1e-12 else None


def _build_embedding_index(
    entries: tuple[StickerEntry, ...], embeddings: dict[str, list[float]]
) -> tuple[bool, tuple[int, ...], int, Any, dict[int, tuple[float, ...]]]:
    indexed = [(i, vec) for i, e in enumerate(entries) if (vec := embeddings.get(e.sticker_id))] if embeddings else []
    if not indexed:
        return False, (), 0, None, {}
    dims, entry_indices = {len(v) for _, v in indexed}, tuple(i for i, _ in indexed)
    if (np := _get_numpy()) is not None and len(dims) == 1:
        mat = np.asarray([v for _, v in indexed], dtype=np.float32)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norm_mat = np.where(norms > 1e-12, mat / np.where(norms > 1e-12, norms, 1.0), 0.0).astype(np.float32, copy=False)
        return True, entry_indices, next(iter(dims)), norm_mat, {}
    fallback = {i: nv for i, v in indexed if (nv := _normalize_py_vec(v)) is not None}
    return bool(fallback), entry_indices, (next(iter(dims)) if len(dims) == 1 else 0), None, fallback


class StickerSearchIndex:
    """Thread-safe LRU snapshot cache invalidated via a monotonic write-version counter."""

    def __init__(self, store: VisualStore, *, max_snapshots: int = 32) -> None:
        self.store = store
        self._max_snapshots = max(1, int(max_snapshots))
        self._lock = threading.RLock()
        self._version = 0
        self._snapshots: OrderedDict[tuple[tuple[str, ...] | None, str, str | None], StickerIndexSnapshot] = OrderedDict()
        self._attach_store_hooks()

    def _attach_store_hooks(self) -> None:
        hooks: list[Callable[[], Any]] | None = getattr(self.store, "_sticker_index_invalidators", None)
        if hooks is not None:
            hooks.append(self.invalidate)
            return
        hooks = [self.invalidate]
        self.store._sticker_index_invalidators = hooks  # type: ignore[attr-defined]
        for name in ("upsert_sticker", "delete_sticker", "save_embedding", "record_sticker_use"):
            orig = getattr(self.store, name, None)
            if callable(orig):
                def _make_wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
                    def _wrapped(*args: Any, **kwargs: Any) -> Any:
                        res = fn(*args, **kwargs)
                        for cb in list(hooks):
                            cb()
                        return res
                    return _wrapped
                setattr(self.store, name, _make_wrap(orig))

    @property
    def version(self) -> int:
        return self._version

    def invalidate(self) -> int:
        with self._lock:
            self._version += 1
            self._snapshots.clear()
            return self._version

    @staticmethod
    def _key(scope_modes: tuple[str, ...] | None, character: str, origin_scope: str | None) -> tuple[tuple[str, ...] | None, str, str | None]:
        return (tuple(scope_modes) if scope_modes is not None else None, character, origin_scope)

    def peek_snapshot(self, *, scope_modes: tuple[str, ...] | None, character: str, origin_scope: str | None) -> StickerIndexSnapshot | None:
        key = self._key(scope_modes, character, origin_scope)
        with self._lock:
            snap = self._snapshots.get(key)
            if snap is not None and snap.version == self._version:
                self._snapshots.move_to_end(key)
                return snap
            return None

    def get_snapshot(self, *, scope_modes: tuple[str, ...] | None, character: str, origin_scope: str | None) -> StickerIndexSnapshot:
        if cached := self.peek_snapshot(scope_modes=scope_modes, character=character, origin_scope=origin_scope):
            return cached
        build_ver = self._version
        entries = tuple(self.store.all_stickers(scope_modes=scope_modes, character=character, origin_scope=origin_scope))
        n, doc_sets, doc_lens, plist_map = len(entries), [], [], {}
        for idx, entry in enumerate(entries):
            tokens = tokenize_text(build_search_document(entry, for_bm25=True))
            counts = Counter(tokens)
            doc_sets.append(frozenset(counts.keys()))
            doc_lens.append(len(tokens))
            for term, tf in counts.items():
                plist_map.setdefault(term, []).append((idx, tf))
        avgdl = (sum(doc_lens) / max(1, n)) if n else 0.0
        norm_factors = tuple(_BM25_K1 * (1.0 - _BM25_B + _BM25_B * dl / avgdl) for dl in doc_lens) if avgdl > 0 else (0.0,) * n
        idf = {t: math.log((n - len(pl) + 0.5) / (len(pl) + 0.5) + 1.0) for t, pl in plist_map.items()} if avgdl > 0 else {}
        embeddings = self.store.get_embeddings([e.sticker_id for e in entries]) if entries else {}
        has_emb, emb_indices, emb_dim, emb_matrix, emb_fallback = _build_embedding_index(entries, embeddings)
        snap = StickerIndexSnapshot(
            version=build_ver, entries=entries, doc_sets=tuple(doc_sets), doc_norm_factors=norm_factors,
            idf=idf, postings={t: tuple(pl) for t, pl in plist_map.items()}, has_embeddings=has_emb,
            emb_entry_indices=emb_indices, emb_dim=emb_dim, emb_matrix=emb_matrix, emb_fallback=emb_fallback,
        )
        key = self._key(scope_modes, character, origin_scope)
        with self._lock:
            if self._version == build_ver:
                self._snapshots[key] = snap
                self._snapshots.move_to_end(key)
                while len(self._snapshots) > self._max_snapshots:
                    self._snapshots.popitem(last=False)
        return snap

    @staticmethod
    def bm25_scores(snapshot: StickerIndexSnapshot, query_tokens: list[str]) -> list[float]:
        n = len(snapshot.entries)
        if not n or not query_tokens or not snapshot.idf:
            return [0.0] * n
        scores, nf = [0.0] * n, snapshot.doc_norm_factors
        for term in query_tokens:
            if (term_idf := snapshot.idf.get(term)) is None:
                continue
            for idx, tf in snapshot.postings[term]:
                scores[idx] += term_idf * (tf * (_BM25_K1 + 1.0)) / (tf + nf[idx])
        max_s = max(scores) if scores else 0.0
        return [s / max_s for s in scores] if max_s > 0.0 else scores

    @staticmethod
    def embedding_scores(snapshot: StickerIndexSnapshot, query_vec: list[float] | None) -> dict[int, float]:
        if not query_vec or not snapshot.has_embeddings:
            return {}
        if snapshot.emb_matrix is not None and (np := _get_numpy()) is not None:
            if len(query_vec) != snapshot.emb_dim:
                return {}
            q = np.asarray(query_vec, dtype=np.float32)
            qn = float(np.linalg.norm(q))
            if qn <= 1e-12:
                return {}
            dots = snapshot.emb_matrix @ (q / qn)
            return {idx: max(0.0, float(dots[pos])) for pos, idx in enumerate(snapshot.emb_entry_indices)}
        if (q_norm := _normalize_py_vec(query_vec)) is None:
            return {}
        return {
            idx: max(0.0, sum(a * b for a, b in zip(q_norm, vec, strict=True)))
            for idx, vec in snapshot.emb_fallback.items() if len(vec) == len(q_norm)
        }

    def score_snapshot(
        self, snapshot: StickerIndexSnapshot, *, query: str, query_vec: list[float] | None,
        cfg: dict[str, Any], recent_ids: set[str], recent_phashes: list[str], limit: int | None,
        category: str = "", favorite_only: bool = False,
    ) -> list[StickerSearchResult]:
        """Rank eligible hits. A page needs the full filtered count before slicing."""
        if not snapshot.entries:
            return []
        q_clean = str(query or "").strip()
        q_tokens = tokenize_text(q_clean)
        q_set, q_lower = set(q_tokens), q_clean.casefold()
        bm25_norm, emb_scores = self.bm25_scores(snapshot, q_tokens), self.embedding_scores(snapshot, query_vec)
        repeat_guard, similar_demotion = bool(cfg.get("repeat_guard_enabled", True)), bool(cfg.get("similar_demotion_enabled", True))
        raw_sd = cfg.get("similar_distance")
        similar_dist = 8 if raw_sd is None or raw_sd == "" else int(raw_sd)
        lex_w, emb_w = {"keyword": (0.75, 0.25), "semantic": (0.35, 0.65), "strict": (0.80, 0.20)}.get(
            str(cfg.get("sim_weight_preset", "balanced")), (0.55, 0.45)
        )
        results: list[StickerSearchResult] = []
        for idx, entry in enumerate(snapshot.entries):
            if (category and entry.category != category) or (favorite_only and not entry.is_favorite):
                continue
            doc_set = snapshot.doc_sets[idx]
            overlap = sorted(q_set & doc_set)
            jaccard = len(overlap) / max(1, len(q_set | doc_set)) if q_set else 0.0
            tag_boost = (
                (0.25 if entry.overlay_text and q_lower in entry.overlay_text.casefold() else 0.0)
                + (0.20 if any(q_lower in t.casefold() or t.casefold() in q_lower for t in entry.tags) else 0.0)
                + (0.10 if entry.category and entry.category.casefold() in q_lower else 0.0)
            ) if q_lower else 0.0
            lexical = min(1.0, 0.55 * bm25_norm[idx] + 0.25 * jaccard + tag_boost)
            emb_score = emb_scores.get(idx, 0.0)
            score = (lex_w * lexical + emb_w * emb_score) if (idx in emb_scores) else lexical
            score = (0.2 + (0.1 if entry.is_favorite else 0.0)) if not q_clean else (score + 0.05 if (entry.is_favorite and score > 0.0) else score)
            if repeat_guard and (
                entry.sticker_id in recent_ids
                or (similar_demotion and entry.phash and any(hamming_distance(entry.phash, rp) <= similar_dist for rp in recent_phashes))
            ):
                score *= 0.25
            if score > 0.0:
                results.append(StickerSearchResult(
                    sticker=entry, score=score, lexical_score=lexical, embedding_score=emb_score, matched_terms=overlap[:6],
                ))
        results.sort(key=lambda r: (r.score, r.sticker.is_favorite, -r.sticker.use_count), reverse=True)
        if limit is None:
            return results
        return results[: max(1, min(int(limit), 50))]


def collect_recent_receipts(
    store: VisualStore, get_policy: Callable[[str, str], Any], *, scope_key: str, persona_id: str, cfg: dict[str, Any]
) -> tuple[set[str], list[str]]:
    """Fetch recent receipt sticker IDs and pHashes for repeat-guard demotion."""
    if not scope_key or not bool(cfg.get("repeat_guard_enabled", True)):
        return set(), []
    raw_rw = cfg.get("repeat_window_seconds")
    repeat_win = 1800.0 if raw_rw is None or raw_rw == "" else float(raw_rw)
    since_ts = time.time() - max(0.0, max(float(get_policy(scope_key, persona_id).cooldown_seconds), repeat_win))
    recent_ids, recent_phashes = set(), []
    for rec in store.recent_receipts(scope_key, since_ts=since_ts):
        recent_ids.add(rec["sticker_id"])
        if rec.get("phash"):
            recent_phashes.append(rec["phash"])
    return recent_ids, recent_phashes
