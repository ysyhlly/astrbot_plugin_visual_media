"""Bounded decoding and atomic, non-evicting storage for role-approved QQ stickers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import math
import re
import sqlite3
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..models import StickerEntry
from ..store import VisualStore
from .persona_review import Verdict
from .sticker_utils import hamming_distance, inspect_image_bytes

MAX_BYTES = 4 * 1024 * 1024
_MAX_FRAMES = 24
_MAX_PIXELS = 1_600_000
_MAX_DECODED = 9_000_000
_TEMP_NAME = re.compile(r"media_image_[a-zA-Z0-9_-]{6,75}\.(?:png|gif|jpe?g|webp)", re.I)


@dataclass(frozen=True, slots=True)
class Picture:
    content: bytes
    original_sha: str
    sha: str
    phash: str
    width: int
    height: int
    fmt: str
    preview: str
    frames: int


def read_materialized(item: dict[str, Any], temp_dir: Path, limit: int) -> bytes:
    """No network or arbitrary paths. Use the image normalized by the host for this event."""
    direct = item.get("bytes")
    if isinstance(direct, (bytes, bytearray, memoryview)) and 0 < len(direct) <= limit:
        return bytes(direct)
    ref = str(item.get("file_path") or item.get("url") or "")
    inline = str(item.get("base64") or "")
    if ref.startswith("base64://"):
        inline = ref[9:]
    elif ref.startswith("data:image/") and ";base64," in ref:
        inline = ref.partition(";base64,")[2]
    if inline:
        if len(inline) > (limit + 2) // 3 * 4:
            return b""
        data = base64.b64decode(inline, validate=True)
        return data if len(data) <= limit else b""
    if not ref or len(ref) > 512:
        return b""
    path = Path(ref)
    if (not path.is_absolute() or not _TEMP_NAME.fullmatch(path.name) or path.is_symlink()
            or path.resolve().parent != temp_dir.resolve() or not path.is_file() or path.stat().st_size > limit):
        return b""
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    return data if len(data) <= limit else b""


def decode(data: bytes) -> Picture:
    """Review every frame of short animations. Strip file metadata instead of copying unreviewed payloads."""
    from PIL import Image, ImageOps

    if not data or len(data) > MAX_BYTES:
        raise ValueError("sticker byte budget")
    frames, durations = [], []
    with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP")) as im:
        w, h = im.size
        if min(w, h) < 44 or max(w, h) > 3 * min(w, h) or w * h > _MAX_PIXELS:
            raise ValueError("sticker geometry")
        for i in range(_MAX_FRAMES + 1):
            try:
                im.seek(i)
            except EOFError:
                break
            if (i >= _MAX_FRAMES or (i + 1) * w * h > _MAX_DECODED or im.size != (w, h)):
                raise ValueError("animation exceeds review budget")
            frame = ImageOps.exif_transpose(im).convert("RGBA")
            frame.info.clear()
            frames.append(frame)
            durations.append(max(20, min(5000, int(im.info.get("duration", 100) or 100))))
    n = len(frames)
    if not n:
        raise ValueError("empty image")
    buffer = io.BytesIO()
    if n == 1:
        frames[0].save(buffer, "PNG")
    else:
        frames[0].save(buffer, "GIF", save_all=True, append_images=frames[1:], duration=durations,
                       loop=0, disposal=2, optimize=False)
    content = buffer.getvalue()
    if not content or len(content) > MAX_BYTES:
        raise ValueError("normalized image too large")
    width, height, fmt, phash = inspect_image_bytes(content)
    # Render the bytes that would actually be sent, including GIF palette and transparency.
    cols = math.ceil(math.sqrt(n))
    tile = 512 if n == 1 else min(288, 960 // cols)
    preview = Image.new("RGB", (tile * cols, tile * math.ceil(n / cols)), "white")
    with Image.open(io.BytesIO(content)) as check:
        if check.n_frames != n:
            raise ValueError("different frames after encoding")
        for i in range(n):
            check.seek(i)
            frame = check.convert("RGBA")
            frame.thumbnail((tile, tile), Image.Resampling.LANCZOS)
            if n == 1:
                # Keep the original aspect ratio. A large white frame hides small captions at model resolution.
                preview = Image.new("RGB", frame.size, "white")
                preview.paste(frame, (0, 0), frame.getchannel("A"))
                break
            x, y = (i % cols) * tile + (tile - frame.width) // 2, (i // cols) * tile + (tile - frame.height) // 2
            preview.paste(frame, (x, y), frame.getchannel("A"))
    inline = io.BytesIO()
    preview.save(inline, "PNG", compress_level=2)
    if n > 1:
        phash = inspect_image_bytes(inline.getvalue())[3]
    return Picture(content, hashlib.sha256(data).hexdigest(), hashlib.sha256(content).hexdigest(),
                   phash, width, height, fmt, "base64://" + base64.b64encode(inline.getvalue()).decode("ascii"), n)


def duplicate_or_full(db: sqlite3.Connection, pic: Picture, cfg: dict[str, Any]) -> str:
    if db.execute("SELECT 1 FROM stickers WHERE sha256 IN (?,?) UNION ALL "
                  "SELECT 1 FROM gallery_reserved WHERE sha256 IN (?,?)",
                  (pic.original_sha, pic.sha) * 2).fetchone():
        return "duplicate"
    threshold = int(cfg.get("phash_hamming_threshold", 20))
    if pic.phash:
        for (prior,) in db.execute("SELECT phash FROM stickers WHERE phash<>'' UNION ALL "
                                   "SELECT phash FROM gallery_reserved WHERE phash<>''"):
            if hamming_distance(prior, pic.phash) <= threshold:
                return "similar"
    count, size = db.execute(
        "SELECT count(*),coalesce(sum(max(byte_size,0)),0) FROM stickers WHERE scope_mode IN ('group','public')"
    ).fetchone()
    if count >= int(cfg.get("max_reg_num", 100)) or size + len(pic.content) > int(cfg.get("max_disk_mb", 256)) * 1024**2:
        return "full"
    return ""


def check(store: VisualStore, pic: Picture, cfg: dict[str, Any]) -> str:
    with store.pending_transaction() as db:
        return duplicate_or_full(db, pic, cfg)


def _commit(
    store: VisualStore, folder: Path, pic: Picture, decision: Verdict, origin: str,
    allowed: Callable[[], bool], cfg_get: Callable[[], dict[str, Any]], cancelled: threading.Event,
) -> str:
    if decision.scope not in {"public", "group"} or not origin or cancelled.is_set():
        return "cancelled"
    sid = "pick_" + uuid.uuid4().hex[:16]
    path = folder / (sid + "." + pic.fmt)
    item = StickerEntry(
        sticker_id=sid, sha256=pic.sha, phash=pic.phash, file_path=str(path), scope_mode=decision.scope,
        origin_scope=origin if decision.scope == "group" else "", description=decision.description,
        category="reaction", overlay_text=decision.text, tags=list(dict.fromkeys((*decision.tags, decision.trait))),
        scenes=[decision.scene], emotions=[decision.emotion], width=pic.width, height=pic.height,
        img_format=pic.fmt, byte_size=len(pic.content),
    )
    owns = committed = False
    try:
        with path.open("xb") as fp:
            owns = True
            fp.write(pic.content)
        with store.pending_transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            if cancelled.is_set() or not allowed():
                return "cancelled"
            if why := duplicate_or_full(db, pic, cfg_get()):
                return why
            if cancelled.is_set() or not allowed():
                return "cancelled"
            store.upsert_sticker(item)
            if cancelled.is_set() or not allowed():
                raise RuntimeError("collection cancelled")
        committed = True
        return decision.scope
    finally:
        if owns and not committed:
            path.unlink(missing_ok=True)


async def save(
    store: VisualStore, folder: Path, pic: Picture, decision: Verdict, origin: str,
    allowed: Callable[[], bool], cfg_get: Callable[[], dict[str, Any]],
) -> str:
    cancelled = threading.Event()
    try:
        return await asyncio.to_thread(_commit, store, folder, pic, decision, origin, allowed, cfg_get, cancelled)
    except asyncio.CancelledError:
        cancelled.set()
        raise
