"""Unified lightweight sticker sheet splitter (grid + contour/connected-component).

Replaces v1's dual 3600-line splitters with one focused, lazy-import module
supporting both regular grid sheets and free-form white/transparent sheets.
"""

from __future__ import annotations

import base64
import io
from collections import deque
from pathlib import Path

from ..defaults import MAX_IMAGE_BYTES, VALID_SPLIT_MODES
from ..models import SplitSticker


def _load_image_rgba(
    *,
    image_bytes: bytes | None = None,
    image_base64: str = "",
    file_path: str | Path | None = None,
):
    """Lazy-import Pillow and return an RGBA PIL Image."""
    from PIL import Image

    if image_bytes is not None:
        if not isinstance(image_bytes, (bytes, bytearray, memoryview)):
            raise ValueError("image_bytes must be raw bytes.")
        raw = bytes(image_bytes)
    elif image_base64:
        text = image_base64.strip()
        if "," in text and text.lower().startswith("data:"):
            text = text.split(",", 1)[1]
        raw = base64.b64decode(text, validate=False)
    elif file_path:
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"Sticker sheet not found: {path}")
        raw = path.read_bytes()
    else:
        raise ValueError("Provide image_bytes, image_base64, or file_path.")
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("Sticker sheet is empty or exceeds max allowed size.")
    try:
        with Image.open(io.BytesIO(raw)) as im:
            return im.convert("RGBA")
    except Exception as exc:
        raise ValueError(f"不支持或已损坏的表情合图文件：{type(exc).__name__}") from exc


def _sample_border_color(rgba) -> tuple[int, int, int, int]:
    """Estimate background color from the four corners and border midpoints."""
    w, h = rgba.size
    px = rgba.load()
    samples = [
        px[0, 0],
        px[w - 1, 0],
        px[0, h - 1],
        px[w - 1, h - 1],
        px[w // 2, 0],
        px[w // 2, h - 1],
        px[0, h // 2],
        px[w - 1, h // 2],
    ]
    transparent = sum(1 for s in samples if s[3] < 20)
    if transparent >= 4:
        return (255, 255, 255, 0)
    r = sorted(s[0] for s in samples)[len(samples) // 2]
    g = sorted(s[1] for s in samples)[len(samples) // 2]
    b = sorted(s[2] for s in samples)[len(samples) // 2]
    return (r, g, b, 255)


def _is_bg_pixel(
    pixel: tuple[int, int, int, int],
    bg: tuple[int, int, int, int],
    tolerance: int,
) -> bool:
    if pixel[3] < 20:
        return True
    if bg[3] == 0:
        return False
    return (
        abs(pixel[0] - bg[0]) <= tolerance
        and abs(pixel[1] - bg[1]) <= tolerance
        and abs(pixel[2] - bg[2]) <= tolerance
    )


def _flood_fill_background(rgba, *, tolerance: int = 24) -> list[bytearray]:
    """Return foreground mask (1=fg, 0=bg) via border flood-fill."""
    w, h = rgba.size
    px = rgba.load()
    bg = _sample_border_color(rgba)
    visited = [bytearray(w) for _ in range(h)]
    queue: deque[tuple[int, int]] = deque()

    def _try_seed(x: int, y: int) -> None:
        if not visited[y][x] and _is_bg_pixel(px[x, y], bg, tolerance):
            visited[y][x] = 1
            queue.append((x, y))

    for x in range(w):
        _try_seed(x, 0)
        _try_seed(x, h - 1)
    for y in range(h):
        _try_seed(0, y)
        _try_seed(w - 1, y)

    while queue:
        cx, cy = queue.popleft()
        for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
            if 0 <= nx < w and 0 <= ny < h and not visited[ny][nx]:
                if _is_bg_pixel(px[nx, ny], bg, tolerance):
                    visited[ny][nx] = 1
                    queue.append((nx, ny))

    fg = [bytearray(w) for _ in range(h)]
    for y in range(h):
        vrow = visited[y]
        frow = fg[y]
        for x in range(w):
            frow[x] = 0 if vrow[x] else 1
    return fg


def _extract_contour_boxes(
    rgba,
    *,
    tolerance: int = 24,
    padding: int = 4,
    min_area_ratio: float = 0.004,
) -> tuple[list[tuple[int, int, int, int]], list[bytearray]]:
    """Extract connected-component sticker bounding boxes in reading order."""
    w, h = rgba.size
    # Downscale large sheets for fast mask labeling, then map boxes back
    scale = 1.0
    max_dim = max(w, h)
    work_img = rgba
    if max_dim > 512:
        from PIL import Image

        scale = 512.0 / max_dim
        work_img = rgba.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.BILINEAR)

    ww, wh = work_img.size
    fg = _flood_fill_background(work_img, tolerance=tolerance)
    seen = [bytearray(ww) for _ in range(wh)]
    raw_comps: list[tuple[int, int, int, int, int]] = []  # (x0, y0, x1, y1, area)

    for y in range(wh):
        frow = fg[y]
        srow = seen[y]
        for x in range(ww):
            if not frow[x] or srow[x]:
                continue
            srow[x] = 1
            q: deque[tuple[int, int]] = deque([(x, y)])
            x0 = x1 = x
            y0 = y1 = y
            area = 0
            while q:
                cx, cy = q.popleft()
                area += 1
                if cx < x0:
                    x0 = cx
                if cx > x1:
                    x1 = cx
                if cy < y0:
                    y0 = cy
                if cy > y1:
                    y1 = cy
                for nx, ny in (
                    (cx - 1, cy),
                    (cx + 1, cy),
                    (cx, cy - 1),
                    (cx, cy + 1),
                    (cx - 1, cy - 1),
                    (cx + 1, cy - 1),
                    (cx - 1, cy + 1),
                    (cx + 1, cy + 1),
                ):
                    if 0 <= nx < ww and 0 <= ny < wh and fg[ny][nx] and not seen[ny][nx]:
                        seen[ny][nx] = 1
                        q.append((nx, ny))
            raw_comps.append((x0, y0, x1 + 1, y1 + 1, area))

    if not raw_comps:
        return [], fg

    max_area = max(c[4] for c in raw_comps)
    min_area = max(16, int(ww * wh * min_area_ratio), int(max_area * 0.02))
    major = [c for c in raw_comps if c[4] >= min_area]
    minor = [c for c in raw_comps if 4 <= c[4] < min_area]

    # Attach nearby small floating text/accent fragments to their nearest major sticker
    merged: list[list[int]] = [[c[0], c[1], c[2], c[3]] for c in major]
    merge_dist = max(6, int(min(ww, wh) * 0.035))
    for mx0, my0, mx1, my1, _ in minor:
        best_idx = -1
        best_gap = merge_dist + 1
        for idx, box in enumerate(merged):
            dx = max(0, max(box[0] - mx1, mx0 - box[2]))
            dy = max(0, max(box[1] - my1, my0 - box[3]))
            gap = max(dx, dy)
            if gap < best_gap:
                best_gap = gap
                best_idx = idx
        if best_idx >= 0:
            box = merged[best_idx]
            box[0] = min(box[0], mx0)
            box[1] = min(box[1], my0)
            box[2] = max(box[2], mx1)
            box[3] = max(box[3], my1)

    inv = 1.0 / scale
    boxes: list[tuple[int, int, int, int]] = []
    for bx0, by0, bx1, by1 in merged:
        x0 = max(0, int(round(bx0 * inv)) - padding)
        y0 = max(0, int(round(by0 * inv)) - padding)
        x1 = min(w, int(round(bx1 * inv)) + padding)
        y1 = min(h, int(round(by1 * inv)) + padding)
        if x1 - x0 >= 8 and y1 - y0 >= 8:
            boxes.append((x0, y0, x1, y1))

    return _sort_reading_order(boxes), fg


def _sort_reading_order(boxes: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
    """Sort bounding boxes top-to-bottom in visual rows, then left-to-right."""
    if len(boxes) <= 1:
        return boxes
    avg_h = sum(b[3] - b[1] for b in boxes) / len(boxes)
    row_tol = max(12.0, avg_h * 0.45)
    ordered = sorted(boxes, key=lambda b: (b[1], b[0]))
    rows: list[list[tuple[int, int, int, int]]] = []
    for box in ordered:
        cy = (box[1] + box[3]) / 2.0
        placed = False
        for row in rows:
            row_cy = sum((r[1] + r[3]) / 2.0 for r in row) / len(row)
            if abs(cy - row_cy) <= row_tol:
                row.append(box)
                placed = True
                break
        if not placed:
            rows.append([box])
    rows.sort(key=lambda r: min(b[1] for b in r))
    out: list[tuple[int, int, int, int]] = []
    for row in rows:
        row.sort(key=lambda b: b[0])
        out.extend(row)
    return out


def _edge_projections(rgba) -> tuple[list[float], list[float], list[list[int]]]:
    """Compute horizontal & vertical edge-energy profiles for grid cut refinement."""
    w, h = rgba.size
    gray = rgba.convert("L")
    px = gray.load()
    row_energy = [0.0] * h
    col_energy = [0.0] * w
    edge_grid = [[0] * w for _ in range(h)]
    for y in range(h):
        for x in range(w):
            v = px[x, y]
            dx = abs(v - px[x - 1, y]) if x > 0 else 0
            dy = abs(v - px[x, y - 1]) if y > 0 else 0
            e = dx + dy
            if e > 24:
                edge_grid[y][x] = 1
                row_energy[y] += e
                col_energy[x] += e
    return row_energy, col_energy, edge_grid


def _refine_cuts(
    total_len: int,
    parts: int,
    energy: list[float],
    *,
    search_pct: float = 0.06,
) -> tuple[list[int], float]:
    """Refine uniform grid cut positions by finding minimum-energy valleys nearby."""
    if parts <= 1:
        return [0, total_len], 0.0
    step = total_len / parts
    window = max(2, int(total_len * search_pct))
    cuts = [0]
    cut_energies: list[float] = []
    for idx in range(1, parts):
        nominal = int(round(idx * step))
        lo = max(cuts[-1] + 4, nominal - window)
        hi = min(total_len - 4, nominal + window)
        if lo >= hi:
            best_pos = max(1, min(total_len - 1, nominal))
        else:
            best_pos = min(range(lo, hi + 1), key=lambda pos: energy[pos])
        cuts.append(best_pos)
        cut_energies.append(energy[best_pos])
    cuts.append(total_len)
    mean_energy = (sum(energy) / max(1, len(energy))) + 1e-6
    avg_cut_ratio = (sum(cut_energies) / max(1, len(cut_energies))) / mean_energy
    return cuts, avg_cut_ratio


def _detect_grid_boxes(
    rgba,
    *,
    rows: int | None = None,
    cols: int | None = None,
    max_grid: int = 6,
) -> list[tuple[int, int, int, int]]:
    """Detect or refine a grid of sticker boxes using edge-valley minimization."""
    w, h = rgba.size
    scale = 1.0
    work = rgba
    if max(w, h) > 360:
        from PIL import Image

        scale = 360.0 / max(w, h)
        work = rgba.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.BILINEAR)
    ww, wh = work.size
    row_energy, col_energy, edge_grid = _edge_projections(work)

    if rows and cols:
        best_r_cuts, _ = _refine_cuts(wh, max(1, rows), row_energy)
        best_c_cuts, _ = _refine_cuts(ww, max(1, cols), col_energy)
    else:
        row_range = [rows] if rows else list(range(1, max(2, max_grid) + 1))
        col_range = [cols] if cols else list(range(1, max(2, max_grid) + 1))
        best_score = -1e9
        best_r_cuts = [0, wh]
        best_c_cuts = [0, ww]

        for r in row_range:
            r_cuts, r_pen = _refine_cuts(wh, r, row_energy)
            for c in col_range:
                if r == 1 and c == 1:
                    continue
                c_cuts, c_pen = _refine_cuts(ww, c, col_energy)
                occupied = 0
                total_cells = r * c
                for ri in range(r):
                    y0, y1 = r_cuts[ri], r_cuts[ri + 1]
                    for ci in range(c):
                        x0, x1 = c_cuts[ci], c_cuts[ci + 1]
                        cell_edges = sum(sum(edge_grid[y][x0:x1]) for y in range(y0, y1))
                        if cell_edges >= max(8, int((x1 - x0) * (y1 - y0) * 0.005)):
                            occupied += 1
                coverage = occupied / total_cells
                valley_bonus = max(0.0, 1.0 - 0.5 * (r_pen + c_pen))
                aspect_cell = (ww / c) / max(1.0, wh / r)
                aspect_bonus = max(0.0, 1.0 - abs(1.0 - aspect_cell) * 0.35)
                score = coverage * 0.50 + valley_bonus * 0.35 + aspect_bonus * 0.15
                if score > best_score:
                    best_score = score
                    best_r_cuts = r_cuts
                    best_c_cuts = c_cuts

    inv = 1.0 / scale
    r_full = [0] + [max(1, min(h - 1, int(round(y * inv)))) for y in best_r_cuts[1:-1]] + [h]
    c_full = [0] + [max(1, min(w - 1, int(round(x * inv)))) for x in best_c_cuts[1:-1]] + [w]
    boxes: list[tuple[int, int, int, int]] = []
    for ri in range(len(r_full) - 1):
        for ci in range(len(c_full) - 1):
            x0, y0, x1, y1 = c_full[ci], r_full[ri], c_full[ci + 1], r_full[ri + 1]
            if x1 - x0 >= 8 and y1 - y0 >= 8:
                boxes.append((x0, y0, x1, y1))
    return boxes


def _trim_and_transparent(crop, *, transparent: bool, tolerance: int = 24):
    """Optionally remove border-connected background pixels and trim empty margins."""
    if not transparent:
        return crop
    from PIL import Image

    w, h = crop.size
    if w < 2 or h < 2:
        return crop
    # Downscale large crops for fast bounded-RAM background flood-fill, then upscale mask
    work = crop
    if max(w, h) > 512:
        scale = 512.0 / max(w, h)
        work = crop.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.BILINEAR)
    ww, wh = work.size
    fg = _flood_fill_background(work, tolerance=tolerance)
    fg_count = sum(sum(row) for row in fg)
    # Guard against full-bleed / tight stickers whose foreground color was sampled as background
    if fg_count < max(4, int(ww * wh * 0.02)):
        return crop

    mask_bytes = bytearray(ww * wh)
    for y in range(wh):
        frow = fg[y]
        off = y * ww
        for x in range(ww):
            if frow[x]:
                mask_bytes[off + x] = 255
    fg_mask = Image.frombytes("L", (ww, wh), bytes(mask_bytes))
    if (ww, wh) != (w, h):
        fg_mask = fg_mask.resize((w, h), Image.Resampling.NEAREST)

    out = crop.copy()
    alpha = out.getchannel("A")
    new_alpha = Image.composite(alpha, Image.new("L", (w, h), 0), fg_mask)
    out.putalpha(new_alpha)
    bbox = fg_mask.getbbox()
    if bbox is not None:
        pad = 2
        x0, y0, x1, y1 = bbox
        return out.crop((max(0, x0 - pad), max(0, y0 - pad), min(w, x1 + pad), min(h, y1 + pad)))
    return out


class StickerSplitter:
    """Single lightweight sticker sheet splitter supporting auto, grid, and contour modes."""

    def split(
        self,
        *,
        image_bytes: bytes | None = None,
        image_base64: str = "",
        file_path: str | Path | None = None,
        mode: str = "auto",
        rows: int | None = None,
        cols: int | None = None,
        transparent: bool = False,
        tolerance: int = 24,
        padding: int = 4,
        max_grid: int = 6,
        min_area_ratio: float = 0.004,
        output_dir: str | Path | None = None,
    ) -> list[SplitSticker]:
        split_mode = mode if mode in VALID_SPLIT_MODES else "auto"
        rows = max(1, min(12, int(rows))) if rows is not None else None
        cols = max(1, min(12, int(cols))) if cols is not None else None
        max_grid = max(2, min(12, int(max_grid)))
        tolerance = max(0, min(100, int(tolerance)))
        padding = max(0, min(40, int(padding)))
        min_area_ratio = max(0.0005, min(0.05, float(min_area_ratio)))
        rgba = _load_image_rgba(image_bytes=image_bytes, image_base64=image_base64, file_path=file_path)

        if split_mode == "grid" or (rows is not None and cols is not None):
            boxes = _detect_grid_boxes(rgba, rows=rows, cols=cols, max_grid=max_grid)
        elif split_mode == "contour":
            boxes, _ = _extract_contour_boxes(
                rgba, tolerance=tolerance, padding=padding, min_area_ratio=min_area_ratio
            )
            if not boxes:
                boxes = [(0, 0, rgba.width, rgba.height)]
        else:
            # Auto: prefer contour when 1..36 clean components exist; avoid forcefully slicing single stickers
            contour_boxes, _ = _extract_contour_boxes(
                rgba, tolerance=tolerance, padding=padding, min_area_ratio=min_area_ratio
            )
            if 2 <= len(contour_boxes) <= 36:
                boxes = contour_boxes
            elif len(contour_boxes) == 1:
                bx0, by0, bx1, by1 = contour_boxes[0]
                area_ratio = ((bx1 - bx0) * (by1 - by0)) / max(1, rgba.width * rgba.height)
                if area_ratio < 0.85:
                    boxes = contour_boxes
                else:
                    boxes = _detect_grid_boxes(rgba, rows=rows, cols=cols, max_grid=max_grid)
            else:
                boxes = _detect_grid_boxes(rgba, rows=rows, cols=cols, max_grid=max_grid)

        out_root = Path(output_dir) if output_dir else None
        if out_root is not None:
            out_root.mkdir(parents=True, exist_ok=True)

        results: list[SplitSticker] = []
        for idx, box in enumerate(boxes):
            crop = rgba.crop(box)
            processed = _trim_and_transparent(crop, transparent=transparent, tolerance=tolerance)
            buf = io.BytesIO()
            processed.save(buf, format="PNG")
            png_bytes = buf.getvalue()
            saved_path = ""
            if out_root is not None:
                dest = out_root / f"split_{idx:03d}.png"
                dest.write_bytes(png_bytes)
                saved_path = str(dest)
            results.append(
                SplitSticker(
                    index=idx,
                    box=box,
                    width=processed.width,
                    height=processed.height,
                    file_path=saved_path,
                    image_bytes=png_bytes,
                )
            )
        return results
