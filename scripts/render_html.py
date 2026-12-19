"""
PCB Craft Studio — Offline Jewelry-Grade 3D WebGL Renderer & Studio PNG Exporter

CLI:
    python scripts/render_html.py <board_ir.json> --out-html <preview_3d.html> [--out-png-dir <dir>] [--lceda-preview-dir <dir>]

Features:
- Generates a 100% offline, ZERO-CDN interactive 3D WebGL HTML viewer (`preview_3d.html`)
  supporting both v1.0 single-board 2D art PCBs and v2.0 multi-board 3D interlocking assemblies.
- Supports authentic **EasyEDA Pro Native 2D Texture Mode** (`--lceda-preview-dir <dir>`,
  plus auto-detection of `<ir_dir>/lceda_native/lceda_2d_<id>.png`): tightly crops EasyEDA Pro's
  real `openPcb2DPreview` PNGs, embeds them inline as base64 data URIs (ZERO external files/CDN),
  defaults to authentic EasyEDA Pro 2D textures with an authenticity badge, and offers a 1-click
  toggle between `[真·在线打板平台 2D 贴图]` and `[8色阻焊打样模拟]`.
- Real extruded 3D PCB thickness (refined satin FR4 fiberglass edge walls, interior milled
  slot cutouts, and hollow drill holes).
- Interactive 3D Stand-Up & Interlock Animation (0% Flat 2D -> 50% Exploded 3D -> 100% Assembled 3D),
  live soldermask color switcher (8 presets), ENIG/HASL finish toggle, DFM & free-tier dashboard,
  and 1-click high-DPI PNG snapshot export.
- Headless Python studio PNG renderer (`preview_front.png`, `preview_back.png`, `preview_iso.png`)
  using a supersampled vectorized NumPy per-pixel Z-buffer ray-slab renderer (automatically
  mapped with EasyEDA Pro's authentic 2D textures when `--lceda-preview-dir` is supplied!).
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image
from shapely.geometry import Point, Polygon
from shapely.ops import triangulate as shp_triangulate, unary_union

from schema import FINISH_PRESETS, SOLDERMASK_PRESETS, load_board_ir


# 100% ±0 ground-truth EasyEDA Pro v4.1.126 / JLCPCB 8 standard soldermask profiles
# (all 8x2 = 16 no-copper & over-copper RGBs sampled directly from official EasyEDA Pro renders)
EASYEDA_UI_SWATCH_ORDER = ("green", "blue", "red", "yellow", "white", "black", "purple", "copper")

VISUAL_MASK_ENHANCE: dict[str, dict[str, Any]] = {
    "green":       {"label": "经典绿 (JLCPCB Green)", "base_rgb": [24, 105, 49], "copper_rgb": [41, 121, 59], "silk_default": "white", "gloss": 0.78, "clearcoat": 0.78},
    "blue":        {"label": "皇家蓝 (Royal Blue)", "base_rgb": [0, 43, 107], "copper_rgb": [0, 97, 190], "silk_default": "white", "gloss": 0.78, "clearcoat": 0.78},
    "red":         {"label": "中国红 (Crimson Red)", "base_rgb": [155, 3, 0], "copper_rgb": [226, 3, 6], "silk_default": "white", "gloss": 0.78, "clearcoat": 0.78},
    "yellow":      {"label": "黄色 (JLCPCB Yellow)", "base_rgb": [192, 167, 13], "copper_rgb": [248, 161, 0], "silk_default": "white", "gloss": 0.74, "clearcoat": 0.74},
    "white":       {"label": "白色 (Pure White)", "base_rgb": [255, 255, 255], "copper_rgb": [245, 245, 245], "silk_default": "black", "gloss": 0.68, "clearcoat": 0.68},
    "black":       {"label": "黑色 (Jet Black)", "base_rgb": [17, 17, 17], "copper_rgb": [0, 0, 0], "silk_default": "white", "gloss": 0.72, "clearcoat": 0.72},
    "purple":      {"label": "紫色 (Deep Purple)", "base_rgb": [26, 0, 31], "copper_rgb": [128, 9, 90], "silk_default": "white", "gloss": 0.80, "clearcoat": 0.80},
    "copper":      {"label": "铜色 (Raw Copper / Clear)", "swatch_rgb": [196, 134, 72], "base_rgb": [109, 100, 75], "copper_rgb": [255, 171, 90], "silk_default": "white", "gloss": 0.42, "clearcoat": 0.42},
    "clear_fr4":   {"label": "铜色 (Raw Copper / Clear)", "swatch_rgb": [196, 134, 72], "base_rgb": [109, 100, 75], "copper_rgb": [255, 171, 90], "silk_default": "white", "gloss": 0.42, "clearcoat": 0.42},
    "matte_black": {"label": "黑色 (Jet Black)", "base_rgb": [17, 17, 17], "copper_rgb": [0, 0, 0], "silk_default": "white", "gloss": 0.72, "clearcoat": 0.72},
    "pink":        {"label": "樱花粉 (Legacy)", "base_rgb": [168, 52, 98], "copper_rgb": [234, 124, 166], "silk_default": "white", "gloss": 0.74, "clearcoat": 0.74},
}


# ---------------------------------------------------------------------------
# EasyEDA Pro Native 2D Preview Texture Loader & Tight-Cropper
# ---------------------------------------------------------------------------

def _locate_lceda_2d_png(board_id: str, lceda_preview_dir: Path | None, ir_dir: Path | None) -> Path | None:
    """Find `lceda_2d_<board_id>.png` in explicit dir (or nested `lceda_native/`) or auto-detect near IR."""
    fname = f"lceda_2d_{board_id}.png"
    candidates: list[Path] = []
    if lceda_preview_dir is not None:
        candidates.append(lceda_preview_dir / fname)
        candidates.append(lceda_preview_dir / "lceda_native" / fname)
        candidates.append(lceda_preview_dir / "lceda_preview" / fname)
    if ir_dir is not None:
        candidates.append(ir_dir / "lceda_native" / fname)
        candidates.append(ir_dir / fname)
    for c in candidates:
        if c.exists() and c.is_file():
            return c
    return None


def _crop_and_prepare_lceda_2d(
    png_path: Path,
    board: dict[str, Any],
    max_dim: int = 1024,
) -> dict[str, Any]:
    """
    Tightly crop EasyEDA Pro's native 2D preview PNG (stripping `#000000` viewport margins),
    dilate 2px outward into pure-black exterior pixels (eliminating edge bleed while keeping
    100% of interior pixels untouched), verify aspect ratio vs board mm dimensions, and return
    both the cropped RGB numpy array and a compact inline base64 PNG data URI.
    """
    raw = np.array(Image.open(png_path).convert("RGB"))
    fg = np.max(raw, axis=2) > 10
    ys, xs = np.where(fg)
    if len(xs) == 0 or len(ys) == 0:
        raise ValueError(f"EasyEDA 2D preview image appears completely blank: {png_path}")

    x0, x1 = int(xs.min()), int(xs.max()) + 1
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    crop = raw[y0:y1, x0:x1].copy()
    ch, cw = crop.shape[:2]

    crop_ar = cw / max(ch, 1)
    bw = float(board["width_mm"])
    bh = float(board["height_mm"])
    ir_ar = bw / max(bh, 1e-6)
    ar_diff_pct = abs(crop_ar - ir_ar) / max(ir_ar, 1e-6) * 100.0

    # Fill ONLY exterior pure-black margin pixels (2px edge bleed prevention for linear texture filtering)
    # without altering ANY interior pixel (including slots/holes which are masked by 3D mesh/alpha).
    crop_bg = (np.max(crop, axis=2) <= 10)
    if np.any(crop_bg):
        dil = crop.copy()
        valid_mask = (~crop_bg).astype(np.uint8)
        for _ in range(3):
            # Pull nearest valid neighbor color into 1px pure-black border ring
            for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                shifted_v = np.roll(np.roll(valid_mask, dy, axis=0), dx, axis=1)
                fill_here = (valid_mask == 0) & (shifted_v > 0)
                if np.any(fill_here):
                    shifted_c = np.roll(np.roll(dil, dy, axis=0), dx, axis=1)
                    dil[fill_here] = shifted_c[fill_here]
                    valid_mask[fill_here] = 1
        crop_clean = dil
    else:
        crop_clean = crop

    # Resize cleanly (Lanczos) to <= max_dim for crisp, lightweight inline HTML embedding
    if max(cw, ch) > max_dim:
        scale = max_dim / float(max(cw, ch))
        tw = max(32, int(round(cw * scale)))
        th = max(32, int(round(ch * scale)))
        pil_resized = Image.fromarray(crop_clean, mode="RGB").resize((tw, th), Image.Resampling.LANCZOS)
    else:
        pil_resized = Image.fromarray(crop_clean, mode="RGB")

    buf = io.BytesIO()
    pil_resized.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    return {
        "board_id": board["id"],
        "source_path": str(png_path),
        "crop_px": [cw, ch],
        "embed_px": [pil_resized.width, pil_resized.height],
        "crop_ar": round(crop_ar, 4),
        "ir_ar": round(ir_ar, 4),
        "ar_diff_pct": round(ar_diff_pct, 2),
        "rgb": crop_clean,
        "data_uri": f"data:image/png;base64,{b64}",
    }


def collect_lceda_textures(
    ir: dict[str, Any],
    lceda_preview_dir: str | Path | None = None,
    ir_path: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Discover and prepare real EasyEDA Pro 2D textures for any matching boards in `ir`."""
    pdir = Path(lceda_preview_dir) if lceda_preview_dir else None
    ir_dir = Path(ir_path).resolve().parent if ir_path else None
    found: dict[str, dict[str, Any]] = {}
    for b in ir["boards"]:
        bid = str(b["id"])
        png = _locate_lceda_2d_png(bid, pdir, ir_dir)
        if png is not None:
            info = _crop_and_prepare_lceda_2d(png, b)
            found[bid] = info
            print(
                f"  [EasyEDA Native 2D] {bid:8s}: {png.name} -> crop {info['crop_px'][0]}x{info['crop_px'][1]} "
                f"(crop_ar={info['crop_ar']:.4f} vs board_ar={info['ir_ar']:.4f}, diff={info['ar_diff_pct']:.2f}%)"
            )
    return found


# ---------------------------------------------------------------------------
# 2D Polygon & Ear-Clipping Triangulation (with Holes & Cutouts)
# ---------------------------------------------------------------------------

def _signed_area(ring: list[list[float]]) -> float:
    n = len(ring)
    if n < 3:
        return 0.0
    s = 0.0
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return 0.5 * s


def _ensure_orientation(ring: list[list[float]], ccw: bool = True) -> list[list[float]]:
    pts = [[float(p[0]), float(p[1])] for p in ring]
    if len(pts) >= 2 and abs(pts[0][0] - pts[-1][0]) < 1e-6 and abs(pts[0][1] - pts[-1][1]) < 1e-6:
        pts = pts[:-1]
    dedup: list[list[float]] = []
    for p in pts:
        if not dedup or (abs(p[0] - dedup[-1][0]) > 1e-5 or abs(p[1] - dedup[-1][1]) > 1e-5):
            dedup.append(p)
    if len(dedup) >= 2 and abs(dedup[0][0] - dedup[-1][0]) < 1e-5 and abs(dedup[0][1] - dedup[-1][1]) < 1e-5:
        dedup.pop()
    area = _signed_area(dedup)
    if (ccw and area < 0) or (not ccw and area > 0):
        dedup.reverse()
    return dedup


def _cross2d(o: list[float], a: list[float], b: list[float]) -> float:
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _point_in_tri(p: list[float], a: list[float], b: list[float], c: list[float], eps: float = 1e-7) -> bool:
    c1 = _cross2d(a, b, p)
    c2 = _cross2d(b, c, p)
    c3 = _cross2d(c, a, p)
    has_neg = (c1 < -eps) or (c2 < -eps) or (c3 < -eps)
    has_pos = (c1 > eps) or (c2 > eps) or (c3 > eps)
    return not (has_neg and has_pos)


def _bridge_holes(outer: list[list[float]], holes: list[list[list[float]]]) -> list[list[float]]:
    """Splice CW hole rings into a CCW outer ring via non-crossing bridge edges (Eberly method)."""
    poly = [list(p) for p in outer]
    if not holes:
        return poly

    hole_info = []
    for h in holes:
        if len(h) < 3:
            continue
        max_idx = max(range(len(h)), key=lambda i: (h[i][0], -h[i][1]))
        hole_info.append((h[max_idx][0], max_idx, h))
    hole_info.sort(key=lambda item: item[0], reverse=True)

    for _, m_idx, hole in hole_info:
        M = hole[m_idx]
        mx, my = M[0], M[1]
        n = len(poly)

        best_edge_i = -1
        best_ix = float("inf")
        for i in range(n):
            a = poly[i]
            b = poly[(i + 1) % n]
            if (a[1] <= my < b[1]) or (b[1] <= my < a[1]):
                dy = b[1] - a[1]
                if abs(dy) < 1e-9:
                    continue
                t = (my - a[1]) / dy
                ix = a[0] + t * (b[0] - a[0])
                if ix >= mx - 1e-6 and ix < best_ix:
                    best_ix = ix
                    best_edge_i = i

        if best_edge_i == -1:
            p_idx = min(range(n), key=lambda i: (poly[i][0] - mx) ** 2 + (poly[i][1] - my) ** 2)
        else:
            a = poly[best_edge_i]
            b = poly[(best_edge_i + 1) % n]
            I = [best_ix, my]
            if abs(a[0] - best_ix) < 1e-6 and abs(a[1] - my) < 1e-6:
                p_idx = best_edge_i
            elif abs(b[0] - best_ix) < 1e-6 and abs(b[1] - my) < 1e-6:
                p_idx = (best_edge_i + 1) % n
            else:
                p_idx = best_edge_i if a[0] >= b[0] else (best_edge_i + 1) % n
                P = poly[p_idx]
                best_ang = float("inf")
                best_dist = float("inf")
                cand_idx = p_idx
                for j in range(n):
                    if j == p_idx:
                        continue
                    prev_v = poly[(j - 1) % n]
                    curr_v = poly[j]
                    next_v = poly[(j + 1) % n]
                    if _cross2d(prev_v, curr_v, next_v) < 1e-7:
                        if _point_in_tri(curr_v, M, I, P):
                            dx = curr_v[0] - mx
                            dy = curr_v[1] - my
                            if dx < -1e-6:
                                continue
                            ang = abs(math.atan2(dy, max(dx, 1e-9)))
                            dist = dx * dx + dy * dy
                            if ang < best_ang - 1e-6 or (abs(ang - best_ang) <= 1e-6 and dist < best_dist):
                                best_ang = ang
                                best_dist = dist
                                cand_idx = j
                p_idx = cand_idx

        rotated_hole = hole[m_idx:] + hole[:m_idx]
        poly = poly[: p_idx + 1] + rotated_hole + [rotated_hole[0], poly[p_idx]] + poly[p_idx + 1 :]

    return poly


def _ear_clip(poly: list[list[float]]) -> list[tuple[int, int, int]]:
    """Ear-clip a CCW simple polygon into triangle index triples."""
    n = len(poly)
    if n < 3:
        return []
    indices = list(range(n))
    tris: list[tuple[int, int, int]] = []
    guard = n * n + 50
    steps = 0

    while len(indices) > 3 and steps < guard:
        steps += 1
        ear_found = False
        m = len(indices)
        for i in range(m):
            i_prev = indices[(i - 1) % m]
            i_curr = indices[i]
            i_next = indices[(i + 1) % m]
            a, b, c = poly[i_prev], poly[i_curr], poly[i_next]
            area2 = _cross2d(a, b, c)
            if area2 <= 1e-7:
                continue
            blocked = False
            for j in range(m):
                idx = indices[j]
                if idx in (i_prev, i_curr, i_next):
                    continue
                v = poly[idx]
                if (
                    (abs(v[0] - a[0]) < 1e-6 and abs(v[1] - a[1]) < 1e-6)
                    or (abs(v[0] - b[0]) < 1e-6 and abs(v[1] - b[1]) < 1e-6)
                    or (abs(v[0] - c[0]) < 1e-6 and abs(v[1] - c[1]) < 1e-6)
                ):
                    continue
                if _point_in_tri(v, a, b, c, eps=1e-7):
                    blocked = True
                    break
            if not blocked:
                tris.append((i_prev, i_curr, i_next))
                indices.pop(i)
                ear_found = True
                break

        if not ear_found:
            removed = False
            for i in range(len(indices)):
                i_prev = indices[(i - 1) % len(indices)]
                i_curr = indices[i]
                i_next = indices[(i + 1) % len(indices)]
                if abs(_cross2d(poly[i_prev], poly[i_curr], poly[i_next])) <= 1e-5:
                    indices.pop(i)
                    removed = True
                    break
            if not removed:
                break

    if len(indices) == 3:
        a, b, c = poly[indices[0]], poly[indices[1]], poly[indices[2]]
        if _cross2d(a, b, c) > 1e-7:
            tris.append((indices[0], indices[1], indices[2]))
    return tris


def _densify_ring(ring: list[list[float]], max_seg_mm: float = 1.0) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    n = len(ring)
    for i in range(n):
        x0, y0 = ring[i]
        x1, y1 = ring[(i + 1) % n]
        dist = math.hypot(x1 - x0, y1 - y0)
        steps = max(1, int(math.ceil(dist / max_seg_mm)))
        for s in range(steps):
            t = s / steps
            pts.append((x0 + (x1 - x0) * t, y0 + (y1 - y0) * t))
    return pts


def build_board_triangulation(board: dict[str, Any]) -> dict[str, Any]:
    """Build verified 2D face triangulation + wall rings (outline minus cutouts & holes)."""
    outer_ring = _ensure_orientation(board["outline"], ccw=True)
    outer_poly = Polygon(outer_ring).buffer(0)
    if outer_poly.geom_type == "MultiPolygon":
        outer_poly = max(outer_poly.geoms, key=lambda p: p.area)

    sub_geoms = []
    for cut in board.get("cutouts", []):
        ring = cut["outer"] if isinstance(cut, dict) else cut
        if len(ring) >= 3:
            p = Polygon(ring).buffer(0)
            if not p.is_empty and p.area > 0.01:
                sub_geoms.append(p)
    for h in board.get("holes", []):
        r = float(h["diameter_mm"]) / 2.0
        if r > 0.05:
            sub_geoms.append(Point(float(h["cx"]), float(h["cy"])).buffer(r, resolution=16))

    solid = outer_poly
    if sub_geoms:
        solid = outer_poly.difference(unary_union(sub_geoms)).buffer(0)

    parts: list[Polygon] = []
    if solid.geom_type == "Polygon":
        parts = [solid]
    elif solid.geom_type == "MultiPolygon":
        parts = [p for p in solid.geoms if p.area > 0.05]

    all_verts: list[list[float]] = []
    all_tris: list[int] = []
    wall_rings: list[list[list[float]]] = []

    for part in parts:
        ext_ring = _ensure_orientation([[x, y] for x, y in part.exterior.coords], ccw=True)
        hole_rings = [
            _ensure_orientation([[x, y] for x, y in intr.coords], ccw=False)
            for intr in part.interiors
            if Polygon(intr).area > 0.02
        ]
        wall_rings.append(ext_ring)
        for hr in hole_rings:
            wall_rings.append(hr)

        bridged = _bridge_holes(ext_ring, hole_rings)
        tris = _ear_clip(bridged)

        tri_area = 0.0
        for i0, i1, i2 in tris:
            tri_area += 0.5 * abs(_cross2d(bridged[i0], bridged[i1], bridged[i2]))

        if part.area > 0.1 and abs(tri_area - part.area) / part.area < 0.015 and len(tris) > 0:
            base = len(all_verts)
            for p in bridged:
                all_verts.append([round(p[0], 3), round(p[1], 3)])
            for i0, i1, i2 in tris:
                all_tris.extend([base + i0, base + i1, base + i2])
        else:
            dense_ext = _densify_ring(ext_ring, max_seg_mm=1.2)
            dense_holes = [_densify_ring(hr, max_seg_mm=0.9) for hr in hole_rings]
            dense_poly = Polygon(dense_ext, dense_holes).buffer(0)
            del_tris = shp_triangulate(dense_poly)
            for dt in del_tris:
                if dt.area < 1e-4:
                    continue
                if part.contains(dt.representative_point()):
                    coords = list(dt.exterior.coords)[:3]
                    if _signed_area([[c[0], c[1]] for c in coords]) < 0:
                        coords.reverse()
                    base = len(all_verts)
                    for c in coords:
                        all_verts.append([round(float(c[0]), 3), round(float(c[1]), 3)])
                    all_tris.extend([base, base + 1, base + 2])

    return {
        "verts": all_verts,
        "tris": all_tris,
        "wall_rings": [[[round(p[0], 3), round(p[1], 3)] for p in r] for r in wall_rings],
    }


# ---------------------------------------------------------------------------
# 3D Transform Math (Shared between Python Studio Renderer & WebGL Viewer)
# ---------------------------------------------------------------------------

def _rot_matrix_yxz(rot_deg: list[float]) -> np.ndarray:
    """Euler rotation matrix R = Ry(ry) @ Rx(rx) @ Rz(rz) matching WebGL shader."""
    rx, ry, rz = [math.radians(float(a)) for a in rot_deg]
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)

    Rx = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx], [0.0, sx, cx]], dtype=np.float64)
    Ry = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=np.float64)
    Rz = np.array([[cz, -sz, 0.0], [sz, cz, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    return Ry @ Rx @ Rz


# ---------------------------------------------------------------------------
# Python High-Res Jewelry-Grade Material Rasterizer
# ---------------------------------------------------------------------------

def _poly_to_px(ring: list[list[float]], scale: float, h_px: int, mirror_x: bool = False, w_mm: float = 0.0) -> np.ndarray:
    pts = []
    for x, y in ring:
        xx = (w_mm - x) if mirror_x else x
        px = int(round(xx * scale))
        py = int(round(h_px - y * scale))
        pts.append([px, py])
    return np.array(pts, dtype=np.int32)


def _fill_poly_dicts(mask: np.ndarray, poly_dicts: list[dict[str, Any]], scale: float, h_px: int, mirror_x: bool = False, w_mm: float = 0.0):
    for d in poly_dicts:
        outer = d.get("outer", [])
        if len(outer) < 3:
            continue
        cv2.fillPoly(mask, [_poly_to_px(outer, scale, h_px, mirror_x, w_mm)], 255, lineType=cv2.LINE_AA)
        for hole in d.get("holes", []):
            if len(hole) >= 3:
                cv2.fillPoly(mask, [_poly_to_px(hole, scale, h_px, mirror_x, w_mm)], 0, lineType=cv2.LINE_AA)


def rasterize_board_face(
    board: dict[str, Any],
    mfg: dict[str, Any],
    side: str = "top",
    px_per_mm: float = 16.0,
    mirror_x: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    Rasterize a single board face into:
      - albedo: (H, W, 3) float32 sRGB in [0, 1]
      - mat:    (H, W, 4) float32 [metallic, roughness, height, clearcoat]
      - alpha:  (H, W) float32 in [0, 1] (anti-aliased board solid mask minus cutouts & holes)
      - gold_m: (H, W) float32 in [0, 1] (exposed gold/HASL mask for micro-bevel highlights)
    """
    bw = float(board["width_mm"])
    bh = float(board["height_mm"])
    W = max(64, int(round(bw * px_per_mm)))
    H = max(64, int(round(bh * px_per_mm)))

    mask_key = mfg.get("soldermask", "matte_black")
    preset = SOLDERMASK_PRESETS.get(mask_key, SOLDERMASK_PRESETS["matte_black"])
    enh = VISUAL_MASK_ENHANCE.get(mask_key, {})
    finish_key = mfg.get("finish", "ENIG")
    fin = FINISH_PRESETS.get(finish_key, FINISH_PRESETS["ENIG"])
    silk_col_name = mfg.get("silkscreen", preset["silk_default"])

    base_rgb = np.array(enh.get("base_rgb", preset["base_rgb"]), dtype=np.float32) / 255.0
    copper_rgb = np.array(enh.get("copper_rgb", preset["copper_rgb"]), dtype=np.float32) / 255.0
    gold_rgb = (
        np.array([230.0, 188.0, 78.0], dtype=np.float32) / 255.0
        if finish_key == "ENIG"
        else np.array([160.0, 160.0, 160.0], dtype=np.float32) / 255.0
    )
    bare_rgb = np.array([174.0, 174.0, 103.0], dtype=np.float32) / 255.0
    silk_rgb = (
        np.array([0.0, 0.0, 0.0], dtype=np.float32) / 255.0
        if silk_col_name == "black"
        else np.array([255.0, 255.0, 255.0], dtype=np.float32) / 255.0
    )
    mask_rough = float(np.clip(1.0 - preset.get("gloss", 0.50) * 0.80, 0.16, 0.68))
    mask_cc = float(enh.get("clearcoat", preset.get("gloss", 0.55)))

    solid_u8 = np.zeros((H, W), dtype=np.uint8)
    cv2.fillPoly(solid_u8, [_poly_to_px(board["outline"], px_per_mm, H, mirror_x, bw)], 255, lineType=cv2.LINE_AA)
    for cut in board.get("cutouts", []):
        ring = cut["outer"] if isinstance(cut, dict) else cut
        if len(ring) >= 3:
            cv2.fillPoly(solid_u8, [_poly_to_px(ring, px_per_mm, H, mirror_x, bw)], 0, lineType=cv2.LINE_AA)
    for h in board.get("holes", []):
        hx = (bw - float(h["cx"])) if mirror_x else float(h["cx"])
        hy = float(h["cy"])
        r_px = max(1, int(round(float(h["diameter_mm"]) * 0.5 * px_per_mm)))
        cv2.circle(solid_u8, (int(round(hx * px_per_mm)), int(round(H - hy * px_per_mm))), r_px, 0, -1, lineType=cv2.LINE_AA)

    layers = board.get("layers", {})
    m_copper = np.zeros((H, W), dtype=np.uint8)
    m_gold = np.zeros((H, W), dtype=np.uint8)
    m_silk = np.zeros((H, W), dtype=np.uint8)
    m_bare = np.zeros((H, W), dtype=np.uint8)

    _fill_poly_dicts(m_copper, layers.get(f"{side}_copper", []), px_per_mm, H, mirror_x, bw)
    _fill_poly_dicts(m_gold, layers.get(f"{side}_gold", []), px_per_mm, H, mirror_x, bw)
    _fill_poly_dicts(m_silk, layers.get(f"{side}_silk", []), px_per_mm, H, mirror_x, bw)
    _fill_poly_dicts(m_bare, layers.get(f"{side}_bare", []), px_per_mm, H, mirror_x, bw)

    f_cop = m_copper.astype(np.float32) / 255.0
    f_bare = m_bare.astype(np.float32) / 255.0
    f_gold = m_gold.astype(np.float32) / 255.0
    f_silk = m_silk.astype(np.float32) / 255.0

    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    weave_fine = 0.015 * (np.sin(xx * 0.85) * np.sin(yy * 0.85)) + 0.008 * np.cos((xx - yy) * 0.42)
    brushed_gold = 0.025 * np.sin(xx * 0.08 + yy * 0.05) + 0.012 * np.cos(xx * 0.22 - yy * 0.14)

    albedo = np.empty((H, W, 3), dtype=np.float32)
    albedo[:] = base_rgb
    albedo += weave_fine[:, :, None]

    mat = np.zeros((H, W, 4), dtype=np.float32)
    mat[:, :, 0] = 0.03
    mat[:, :, 1] = mask_rough
    mat[:, :, 2] = 0.22
    mat[:, :, 3] = mask_cc

    def _blend_layer(cov: np.ndarray, col: np.ndarray, m_val: float, r_val: float, h_val: float, cc_val: float):
        c3 = cov[:, :, None]
        albedo[:] = albedo * (1.0 - c3) + col * c3
        mat[:, :, 0] = mat[:, :, 0] * (1.0 - cov) + m_val * cov
        mat[:, :, 1] = mat[:, :, 1] * (1.0 - cov) + r_val * cov
        mat[:, :, 2] = mat[:, :, 2] * (1.0 - cov) + h_val * cov
        mat[:, :, 3] = mat[:, :, 3] * (1.0 - cov) + cc_val * cov

    cop_col = np.clip(copper_rgb[None, None, :] + weave_fine[:, :, None] * 0.45, 0.0, 1.0)
    _blend_layer(f_cop, cop_col, 0.16, max(0.14, mask_rough - 0.10), 0.50, min(0.95, mask_cc + 0.12))

    bare_col = np.clip(bare_rgb[None, None, :] + weave_fine[:, :, None] * 2.4, 0.0, 1.0)
    _blend_layer(f_bare, bare_col, 0.02, 0.56, 0.12, 0.12)

    g_col = np.clip(gold_rgb[None, None, :] + brushed_gold[:, :, None], 0.0, 1.0)
    _blend_layer(f_gold, g_col, 0.96, 0.15 if finish_key == "ENIG" else 0.21, 0.78, 0.35)

    s_col = np.broadcast_to(silk_rgb[None, None, :], (H, W, 3))
    _blend_layer(f_silk, s_col, 0.02, 0.58, 0.94, 0.18)

    albedo = np.clip(albedo, 0.0, 1.0)
    alpha = solid_u8.astype(np.float32) / 255.0
    return albedo, mat, alpha, f_gold


def _shade_jewelry_pbr(
    alb_srgb: np.ndarray,
    metallic: np.ndarray,
    rough: np.ndarray,
    clearcoat: np.ndarray,
    N: np.ndarray,
    V: np.ndarray,
    is_enig: bool = True,
) -> np.ndarray:
    """Jewelry-grade linear-space PBR shader for simulation mode."""
    alb = np.power(np.clip(alb_srgb, 0.0, 1.0), 2.2)

    L1 = np.array([0.46, 0.74, 0.49], dtype=np.float32)
    L1 /= np.linalg.norm(L1)
    L1_col = np.array([1.22, 1.15, 1.02], dtype=np.float32)

    L2 = np.array([-0.68, 0.44, -0.58], dtype=np.float32)
    L2 /= np.linalg.norm(L2)
    L2_col = np.array([0.58, 0.72, 0.96], dtype=np.float32)

    L3 = np.array([-0.26, 0.32, 0.91], dtype=np.float32)
    L3 /= np.linalg.norm(L3)
    L3_col = np.array([0.52, 0.50, 0.48], dtype=np.float32)

    shininess = np.clip(2.0 / (rough * rough + 0.018) - 2.0, 10.0, 220.0)
    f0 = alb * metallic[:, None] + (1.0 - metallic[:, None]) * 0.032

    ndotv = np.clip(np.sum(N * V, axis=1), 0.0, 1.0)
    ref = 2.0 * ndotv[:, None] * N - V

    env_sky = np.clip(ref[:, 1] * 0.5 + 0.5, 0.0, 1.0)
    strip_pos = ref[:, 0] * 0.72 + ref[:, 1] * 0.58 + ref[:, 2] * 0.38
    sb_champagne = np.exp(-((strip_pos - 0.62) ** 2) / 0.075) * 1.75
    sb_cool = np.exp(-((ref[:, 0] + 0.52) ** 2 + (ref[:, 1] - 0.42) ** 2) * 5.2) * 0.82
    dark_card = np.exp(-((strip_pos + 0.22) ** 2) / 0.14)
    base_env_scale = 1.0 - 0.64 * dark_card

    champ_tint = np.array([1.24, 1.14, 0.84], dtype=np.float32) if is_enig else np.array([1.12, 1.15, 1.20], dtype=np.float32)
    bronze_amb = np.array([0.34, 0.22, 0.07], dtype=np.float32) if is_enig else np.array([0.22, 0.24, 0.28], dtype=np.float32)

    env_col = (
        np.stack([0.06 + 0.14 * env_sky, 0.07 + 0.15 * env_sky, 0.09 + 0.18 * env_sky], axis=1) * base_env_scale[:, None]
        + sb_champagne[:, None] * champ_tint
        + sb_cool[:, None] * np.array([0.58, 0.72, 0.98], dtype=np.float32)
    )

    fresnel = f0 + (1.0 - f0) * np.power(1.0 - ndotv, 4.5)[:, None]
    env_weight = (1.0 - rough * 0.72)[:, None] * (0.08 + 0.92 * metallic[:, None])

    nl1 = np.clip(N @ L1, 0.0, 1.0)
    nl2 = np.clip(N @ L2, 0.0, 1.0)
    nl3 = np.clip(N @ L3, 0.0, 1.0)
    diff_gain = np.minimum(0.32 + 0.56 * nl1 + 0.22 * nl2 + 0.40 * nl3, 1.00)

    color = (
        alb * (1.0 - 0.80 * metallic[:, None]) * diff_gain[:, None]
        + bronze_amb[None, :] * (metallic * (1.0 - dark_card * 0.30))[:, None] * 0.26
        + env_col * fresnel * env_weight
    )

    cc_fresnel = 0.02 + 0.98 * np.power(1.0 - ndotv, 5.2)
    cc_env = (np.power(np.clip(sb_champagne * 0.45, 0.0, 1.0), 2.5) * 0.06 + sb_cool * 0.04) * clearcoat * (0.14 + 0.86 * cc_fresnel) * (1.0 - metallic * 0.75)
    color += cc_env[:, None] * np.array([0.96, 0.98, 1.0], dtype=np.float32)

    spec_tint = f0 * (1.0 - 0.35 * metallic[:, None]) + (champ_tint[None, :] * 0.52 + alb * 0.48) * (0.35 * metallic[:, None])
    for L, Lc, ndotl in ((L1, L1_col, nl1), (L2, L2_col, nl2), (L3, L3_col, nl3)):
        H = L[None, :] + V
        H /= (np.linalg.norm(H, axis=1, keepdims=True) + 1e-6)
        ndoth = np.clip(np.sum(N * H, axis=1), 0.0, 1.0)
        spec = np.power(ndoth, shininess) * (0.04 + 1.28 * metallic) * (ndotl > 0.0)
        cc_spec = np.power(ndoth, 128.0) * clearcoat * 0.20 * (ndotl > 0.0) * (1.0 - metallic * 0.65)
        color += (spec_tint * spec[:, None] * 1.55 + cc_spec[:, None]) * Lc[None, :]

    knee = 0.90
    over = np.maximum(color - knee, 0.0)
    color = np.where(color <= knee, color, knee + over / (1.0 + over / (1.0 - knee)))
    return np.clip(color, 0.0, 1.0)


def _shade_lceda_authentic(
    alb_srgb: np.ndarray,
    metallic: np.ndarray,
    N: np.ndarray,
    V: np.ndarray,
) -> np.ndarray:
    """
    Faithful 3D shading for real EasyEDA Pro 2D textures: preserves EasyEDA Pro's exact
    colors 1:1 while adding gentle 3D directional lighting and subtle specular gleam on gold!
    Returns linear RGB so final sRGB gamma yields pixel-faithful EasyEDA Pro tone.
    """
    alb_lin = np.power(np.clip(alb_srgb, 0.0, 1.0), 2.2)
    L1 = np.array([0.46, 0.74, 0.49], dtype=np.float32)
    L1 /= np.linalg.norm(L1)
    L2 = np.array([-0.64, 0.40, -0.65], dtype=np.float32)
    L2 /= np.linalg.norm(L2)

    nl1 = np.clip(N @ L1, 0.0, 1.0)
    nl2 = np.clip(N @ L2, 0.0, 1.0)
    # Gentle wrapped 3D diffuse so EasyEDA Pro's authentic colors stay bright, crisp, and true!
    shade = 0.66 + 0.38 * nl1 + 0.16 * nl2

    H1 = L1[None, :] + V
    H1 /= (np.linalg.norm(H1, axis=1, keepdims=True) + 1e-6)
    ndh1 = np.clip(np.sum(N * H1, axis=1), 0.0, 1.0)
    gold_spec = np.power(ndh1, 64.0) * metallic * 0.55
    clear_spec = np.power(ndh1, 96.0) * (1.0 - metallic) * 0.08

    col = alb_lin * shade[:, None] + (alb_lin * 0.6 + 0.4) * gold_spec[:, None] + clear_spec[:, None]
    return np.clip(col, 0.0, 1.0)


def _shade_flat_face(albedo: np.ndarray, mat: np.ndarray, alpha: np.ndarray, gold_m: np.ndarray, is_enig: bool = True) -> np.ndarray:
    """Apply jewelry-grade directional PBR + gold micro-bevel shading to a flat 2D face."""
    H, W = alpha.shape
    h_field = mat[:, :, 2] + cv2.GaussianBlur(gold_m, (5, 5), 1.1) * 0.48
    h_blur = cv2.GaussianBlur(h_field, (3, 3), 0.65)
    gx = cv2.Sobel(h_blur, cv2.CV_32F, 1, 0, ksize=3) * 0.55
    gy = cv2.Sobel(h_blur, cv2.CV_32F, 0, 1, ksize=3) * 0.55

    nx = -gx
    ny = gy
    nz = np.ones_like(nx)
    nlen = np.sqrt(nx * nx + ny * ny + nz * nz) + 1e-6
    N = np.stack([nx / nlen, ny / nlen, nz / nlen], axis=2).reshape(-1, 3)

    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    u = (xx / max(W - 1, 1)) * 2.0 - 1.0
    v = 1.0 - (yy / max(H - 1, 1)) * 2.0
    vx = -u * 0.34
    vy = -v * 0.34 + 0.14
    vz = np.ones_like(u)
    vlen = np.sqrt(vx * vx + vy * vy + vz * vz) + 1e-6
    V = np.stack([vx / vlen, vy / vlen, vz / vlen], axis=2).reshape(-1, 3)

    col_lin = _shade_jewelry_pbr(
        albedo.reshape(-1, 3),
        mat[:, :, 0].reshape(-1),
        mat[:, :, 1].reshape(-1),
        mat[:, :, 3].reshape(-1),
        N,
        V,
        is_enig=is_enig,
    ).reshape(H, W, 3)

    srgb = np.power(np.clip(col_lin, 0.0, 1.0), 1.0 / 2.2)
    return (srgb * 255.0).astype(np.uint8)


def render_static_front_back(
    ir: dict[str, Any],
    side: str,
    out_path: Path,
    canvas_w: int = 1280,
    canvas_h: int = 960,
    lceda_textures: dict[str, dict[str, Any]] | None = None,
) -> Path:
    """Render a clean studio flat Front or Back PNG (uses EasyEDA Pro native 2D texture on front when supplied)."""
    boards = ir["boards"]
    mfg = ir["manufacturing"]
    mirror_x = (side == "bottom")
    is_enig = mfg.get("finish", "ENIG") == "ENIG"

    yy, xx = np.mgrid[0:canvas_h, 0:canvas_w].astype(np.float32)
    dx = (xx - canvas_w * 0.5) / (canvas_w * 0.58)
    dy = (yy - canvas_h * 0.45) / (canvas_h * 0.58)
    rad = np.exp(-((dx * dx + dy * dy) * 0.85))
    bg = np.zeros((canvas_h, canvas_w, 3), dtype=np.float32)
    bg[:, :, 0] = 22.0 + 28.0 * rad
    bg[:, :, 1] = 27.0 + 34.0 * rad
    bg[:, :, 2] = 38.0 + 44.0 * rad
    canvas = bg.astype(np.uint8)

    gap_mm = 10.0
    total_w_mm = sum(float(b["width_mm"]) for b in boards) + gap_mm * max(0, len(boards) - 1)
    max_h_mm = max(float(b["height_mm"]) for b in boards)

    margin_x = 105
    margin_y = 95
    scale = min((canvas_w - 2 * margin_x) / max(total_w_mm, 1.0), (canvas_h - 2 * margin_y) / max(max_h_mm, 1.0))
    scale = max(5.0, min(scale, 22.0))

    cur_x = int(round((canvas_w - total_w_mm * scale) * 0.5))
    for b in boards:
        albedo, mat, alpha, gold_m = rasterize_board_face(b, mfg, side=side, px_per_mm=scale, mirror_x=mirror_x)
        bh_px, bw_px = alpha.shape
        if side == "top" and lceda_textures and b["id"] in lceda_textures:
            src_rgb = lceda_textures[b["id"]]["rgb"]
            shaded = np.array(Image.fromarray(src_rgb, mode="RGB").resize((bw_px, bh_px), Image.Resampling.LANCZOS), dtype=np.uint8)
        else:
            shaded = _shade_flat_face(albedo, mat, alpha, gold_m, is_enig=is_enig)

        x0 = cur_x
        y0 = int(round((canvas_h - bh_px) * 0.5))

        sh_pad = 40
        sh_mask = np.zeros((bh_px + 2 * sh_pad, bw_px + 2 * sh_pad), dtype=np.float32)
        sh_mask[sh_pad : sh_pad + bh_px, sh_pad : sh_pad + bw_px] = alpha
        sh_mask = cv2.GaussianBlur(sh_mask, (0, 0), 16.0) * 0.56

        sx0, sy0 = x0 - sh_pad + 8, y0 - sh_pad + 16
        sx1, sy1 = sx0 + sh_mask.shape[1], sy0 + sh_mask.shape[0]
        cx0, cy0 = max(0, sx0), max(0, sy0)
        cx1, cy1 = min(canvas_w, sx1), min(canvas_h, sy1)
        if cx1 > cx0 and cy1 > cy0:
            sub_sh = sh_mask[cy0 - sy0 : cy1 - sy0, cx0 - sx0 : cx1 - sx0]
            canvas[cy0:cy1, cx0:cx1] = (canvas[cy0:cy1, cx0:cx1].astype(np.float32) * (1.0 - sub_sh[:, :, None])).astype(np.uint8)

        bx0, by0 = max(0, x0), max(0, y0)
        bx1, by1 = min(canvas_w, x0 + bw_px), min(canvas_h, y0 + bh_px)
        if bx1 > bx0 and by1 > by0:
            sub_a = alpha[by0 - y0 : by1 - y0, bx0 - x0 : bx1 - x0, None]
            sub_rgb = shaded[by0 - y0 : by1 - y0, bx0 - x0 : bx1 - x0].astype(np.float32)
            dst = canvas[by0:by1, bx0:bx1].astype(np.float32)
            canvas[by0:by1, bx0:bx1] = np.clip(sub_rgb * sub_a + dst * (1.0 - sub_a), 0, 255).astype(np.uint8)

        cur_x += bw_px + int(round(gap_mm * scale))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(canvas, mode="RGB").save(out_path)
    return out_path


# ---------------------------------------------------------------------------
# Python Supersampled 3D Ray-Slab Z-Buffer Hero Renderer (`preview_iso.png`)
# ---------------------------------------------------------------------------

def render_static_iso_3d(
    ir: dict[str, Any],
    out_path: Path,
    canvas_w: int = 1280,
    canvas_h: int = 960,
    lceda_textures: dict[str, dict[str, Any]] | None = None,
) -> Path:
    """
    Supersampled true 3D perspective Z-buffer studio hero renderer in pure NumPy + OpenCV.
    When `lceda_textures` is provided, maps EasyEDA Pro's authentic cropped 2D renders directly
    onto the 3D extruded PCB slabs for 100% WYSIWYG verification!
    """
    boards = ir["boards"]
    mfg = ir["manufacturing"]
    thickness = float(mfg.get("thickness_mm", 1.6))
    is_enig = mfg.get("finish", "ENIG") == "ENIG"
    assembly_mode = ir.get("assembly", {}).get("mode", "single_2d")
    is_multi = len(boards) > 1 or assembly_mode != "single_2d"
    is_cross_3d = assembly_mode == "cross_3d"

    ss = 1.35
    rw = int(round(canvas_w * ss))
    rh = int(round(canvas_h * ss))

    board_data = []
    all_corners = []

    for b in boards:
        bw = float(b["width_mm"])
        bh = float(b["height_mm"])
        t3d = b.get("transform_3d", {})
        pos = np.array(t3d.get("pos_mm", [0.0, 0.0, 0.0]), dtype=np.float64)
        rot_deg = list(t3d.get("rot_deg", [0.0, 0.0, 0.0]))

        if not is_multi:
            pos = np.array([0.0, bh * 0.52, 0.0], dtype=np.float64)
            rot_deg = [-11.0, 0.0, 0.0]

        R = _rot_matrix_yxz(rot_deg)
        px_per_mm = max(10.0, min(16.0, 1100.0 / max(bw, bh, 1.0)))

        alb_f, mat_f, alpha_f, gold_f = rasterize_board_face(b, mfg, side="top", px_per_mm=px_per_mm, mirror_x=False)
        alb_b, mat_b, alpha_b, gold_b = rasterize_board_face(b, mfg, side="bottom", px_per_mm=px_per_mm, mirror_x=False)
        th, tw = alpha_f.shape

        use_lceda_f = bool(lceda_textures and b["id"] in lceda_textures)
        use_lceda_b = False
        if use_lceda_f:
            src_rgb = lceda_textures[b["id"]]["rgb"]
            lceda_f = np.array(
                Image.fromarray(src_rgb, mode="RGB").resize((tw, th), Image.Resampling.LANCZOS),
                dtype=np.float32,
            ) / 255.0
            alb_f = lceda_f
            if is_cross_3d:
                # Symmetric cross-slot wings show EasyEDA Pro's authentic 2D render on both sides
                alb_b = lceda_f
                use_lceda_b = True

        hf_b = cv2.GaussianBlur(mat_f[:, :, 2] + cv2.GaussianBlur(gold_f, (5, 5), 1.0) * 0.45, (3, 3), 0.6)
        gx_f = cv2.Sobel(hf_b, cv2.CV_32F, 1, 0, ksize=3) * (0.28 if use_lceda_f else 0.52)
        gy_f = cv2.Sobel(hf_b, cv2.CV_32F, 0, 1, ksize=3) * (0.28 if use_lceda_f else 0.52)

        hb_b = cv2.GaussianBlur(mat_b[:, :, 2] + cv2.GaussianBlur(gold_b, (5, 5), 1.0) * 0.45, (3, 3), 0.6)
        gx_b = cv2.Sobel(hb_b, cv2.CV_32F, 1, 0, ksize=3) * (0.28 if use_lceda_b else 0.52)
        gy_b = cv2.Sobel(hb_b, cv2.CV_32F, 0, 1, ksize=3) * (0.28 if use_lceda_b else 0.52)

        a_blur = cv2.GaussianBlur(alpha_f, (5, 5), 1.2)
        egx = -cv2.Sobel(a_blur, cv2.CV_32F, 1, 0, ksize=3)
        egy = cv2.Sobel(a_blur, cv2.CV_32F, 0, 1, ksize=3)
        elen = np.sqrt(egx * egx + egy * egy) + 1e-6
        egx /= elen
        egy /= elen

        board_data.append({
            "bw": bw,
            "bh": bh,
            "pos": pos,
            "R": R,
            "Rt": R.T,
            "alb_f": alb_f,
            "mat_f": mat_f,
            "gx_f": gx_f,
            "gy_f": gy_f,
            "alb_b": alb_b,
            "mat_b": mat_b,
            "gx_b": gx_b,
            "gy_b": gy_b,
            "alpha": alpha_f,
            "egx": egx,
            "egy": egy,
            "use_lceda_f": use_lceda_f,
            "use_lceda_b": use_lceda_b,
        })

        for sx in (-bw * 0.5, bw * 0.5):
            for sy in (-bh * 0.5, bh * 0.5):
                for sz in (-thickness * 0.5, thickness * 0.5):
                    all_corners.append(R @ np.array([sx, sy, sz]) + pos)

    corners_arr = np.array(all_corners, dtype=np.float64)
    bmin = corners_arr.min(axis=0)
    bmax = corners_arr.max(axis=0)
    center = 0.5 * (bmin + bmax)
    radius = float(np.linalg.norm(bmax - bmin) * 0.5)
    floor_y = float(bmin[1]) - (2.2 if not is_multi else 0.04)

    yaw = math.radians(31.0 if is_multi else 22.0)
    pitch = math.radians(20.0 if is_multi else 13.0)
    fov_y = math.radians(33.0)
    cam_dist = radius / math.sin(fov_y * 0.5) * 1.06

    cam_dir = np.array([
        math.cos(pitch) * math.sin(yaw),
        math.sin(pitch),
        math.cos(pitch) * math.cos(yaw),
    ], dtype=np.float64)
    target = center.copy()
    target[1] -= radius * 0.03
    cam_pos = target + cam_dir * cam_dist

    fwd = target - cam_pos
    fwd /= np.linalg.norm(fwd)
    world_up = np.array([0.0, 1.0, 0.0], dtype=np.float64)
    right = np.cross(fwd, world_up)
    right /= np.linalg.norm(right)
    up = np.cross(right, fwd)

    aspect = rw / float(rh)
    tan_half = math.tan(fov_y * 0.5)
    xs = ((np.arange(rw, dtype=np.float32) + 0.5) / rw * 2.0 - 1.0) * aspect * tan_half
    ys = (1.0 - (np.arange(rh, dtype=np.float32) + 0.5) / rh * 2.0) * tan_half
    gx_ndc, gy_ndc = np.meshgrid(xs, ys)

    ray_d = (
        fwd[None, None, :].astype(np.float32)
        + gx_ndc[:, :, None] * right[None, None, :].astype(np.float32)
        + gy_ndc[:, :, None] * up[None, None, :].astype(np.float32)
    )
    ray_d /= (np.linalg.norm(ray_d, axis=2, keepdims=True) + 1e-8)

    yy, xx = np.mgrid[0:rh, 0:rw].astype(np.float32)
    bg_u = (xx / rw) * 2.0 - 1.0
    bg_v = (yy / rh) * 2.0 - 1.0
    rad_glow = np.exp(-((bg_u * 0.80) ** 2 + (bg_v + 0.12) ** 2) * 1.25)
    img = np.zeros((rh, rw, 3), dtype=np.float32)
    img[:, :, 0] = 0.011 + 0.034 * rad_glow
    img[:, :, 1] = 0.016 + 0.044 * rad_glow
    img[:, :, 2] = 0.028 + 0.068 * rad_glow

    zbuf = np.full((rh, rw), 1e9, dtype=np.float32)

    dy_floor = ray_d[:, :, 1]
    hit_floor = dy_floor < -1e-4
    t_floor = np.where(hit_floor, (floor_y - cam_pos[1]) / np.where(hit_floor, dy_floor, -1.0), 1e9).astype(np.float32)
    hit_floor = hit_floor & (t_floor > 0.1) & (t_floor < cam_dist * 4.8)
    if np.any(hit_floor):
        fx = cam_pos[0] + t_floor * ray_d[:, :, 0]
        fz = cam_pos[2] + t_floor * ray_d[:, :, 2]
        dist_c = np.sqrt((fx - center[0]) ** 2 + (fz - center[2]) ** 2)
        fade = np.exp(-(dist_c / max(radius * 2.15, 22.0)) ** 2)
        grid_x = np.abs(np.mod(fx + 5.0, 10.0) - 5.0)
        grid_z = np.abs(np.mod(fz + 5.0, 10.0) - 5.0)
        grid = ((grid_x < 0.11) | (grid_z < 0.11)).astype(np.float32) * 0.011 * fade
        shadow_r = max(radius * 0.68, 15.0)
        ao_wide = 1.0 - 0.54 * np.exp(-((fx - center[0] - 3.5) ** 2 / (shadow_r ** 2 * 1.15) + (fz - center[2] + 2.5) ** 2 / (shadow_r ** 2 * 0.80)))
        ao_tight = 1.0 - 0.48 * np.exp(-((fx - center[0]) ** 2 / (shadow_r ** 2 * 0.28) + (fz - center[2]) ** 2 / (shadow_r ** 2 * 0.24)))
        ao = ao_wide * ao_tight
        floor_col = np.zeros_like(img)
        floor_col[:, :, 0] = (0.017 + 0.024 * fade + grid) * ao
        floor_col[:, :, 1] = (0.022 + 0.032 * fade + grid) * ao
        floor_col[:, :, 2] = (0.036 + 0.048 * fade + grid) * ao

        blend = np.clip(fade * 1.35, 0.0, 0.94) * hit_floor.astype(np.float32)
        img = img * (1.0 - blend[:, :, None]) + floor_col * blend[:, :, None]
        zbuf = np.where(hit_floor, t_floor, zbuf)

    half_t = thickness * 0.5
    slice_zs = np.linspace(-half_t + 0.09, half_t - 0.09, 10, dtype=np.float32)
    fr4_edge_srgb = np.array([0.34, 0.31, 0.21], dtype=np.float32)

    for bd in board_data:
        bw, bh = bd["bw"], bd["bh"]
        pos = bd["pos"]
        R = bd["R"].astype(np.float32)
        Rt = bd["Rt"].astype(np.float32)
        th, tw = bd["alpha"].shape

        o_loc = (Rt @ (cam_pos - pos).astype(np.float32)).astype(np.float32)
        d_loc = np.einsum("ij,hwj->hwi", Rt, ray_d)
        dz = d_loc[:, :, 2]
        safe_dz = np.where(np.abs(dz) > 1e-5, dz, 1e-5)

        def _render_face(z_plane: float, is_front: bool):
            t_hit = (z_plane - o_loc[2]) / safe_dz
            valid = (np.abs(dz) > 1e-5) & (t_hit > 0.1) & (t_hit < zbuf)
            if not np.any(valid):
                return
            lx = o_loc[0] + t_hit * d_loc[:, :, 0]
            ly = o_loc[1] + t_hit * d_loc[:, :, 1]
            u = (lx + bw * 0.5) / bw
            v = (ly + bh * 0.5) / bh
            valid &= (u >= 0.0) & (u <= 1.0) & (v >= 0.0) & (v <= 1.0)
            ys_hit, xs_hit = np.where(valid)
            if len(xs_hit) == 0:
                return

            px = np.clip((u[ys_hit, xs_hit] * (tw - 1)).astype(np.int32), 0, tw - 1)
            py = np.clip(((1.0 - v[ys_hit, xs_hit]) * (th - 1)).astype(np.int32), 0, th - 1)
            a_vals = bd["alpha"][py, px]
            keep = a_vals > 0.45
            if not np.any(keep):
                return

            ys_hit = ys_hit[keep]
            xs_hit = xs_hit[keep]
            px = px[keep]
            py = py[keep]
            t_vals = t_hit[ys_hit, xs_hit]

            alb = bd["alb_f"][py, px] if is_front else bd["alb_b"][py, px]
            mat = bd["mat_f"][py, px] if is_front else bd["mat_b"][py, px]
            gx = bd["gx_f"][py, px] if is_front else bd["gx_b"][py, px]
            gy = bd["gy_f"][py, px] if is_front else bd["gy_b"][py, px]

            sign = 1.0 if is_front else -1.0
            n_loc = np.stack([-gx * sign, gy * sign, np.full_like(gx, sign)], axis=1)
            n_loc /= (np.linalg.norm(n_loc, axis=1, keepdims=True) + 1e-6)
            N_world = n_loc @ R.T
            V_world = -ray_d[ys_hit, xs_hit]

            is_auth = bd["use_lceda_f"] if is_front else bd["use_lceda_b"]
            if is_auth:
                col = _shade_lceda_authentic(alb, mat[:, 0], N_world, V_world)
            else:
                col = _shade_jewelry_pbr(alb, mat[:, 0], mat[:, 1], mat[:, 3], N_world, V_world, is_enig=is_enig)
            zbuf[ys_hit, xs_hit] = t_vals
            img[ys_hit, xs_hit] = col

        _render_face(+half_t, is_front=True)
        _render_face(-half_t, is_front=False)

        for z_s in slice_zs:
            t_hit = (float(z_s) - o_loc[2]) / safe_dz
            valid = (np.abs(dz) > 1e-5) & (t_hit > 0.1) & (t_hit < zbuf)
            if not np.any(valid):
                continue
            lx = o_loc[0] + t_hit * d_loc[:, :, 0]
            ly = o_loc[1] + t_hit * d_loc[:, :, 1]
            u = (lx + bw * 0.5) / bw
            v = (ly + bh * 0.5) / bh
            valid &= (u >= 0.0) & (u <= 1.0) & (v >= 0.0) & (v <= 1.0)
            ys_hit, xs_hit = np.where(valid)
            if len(xs_hit) == 0:
                continue
            px = np.clip((u[ys_hit, xs_hit] * (tw - 1)).astype(np.int32), 0, tw - 1)
            py = np.clip(((1.0 - v[ys_hit, xs_hit]) * (th - 1)).astype(np.int32), 0, th - 1)
            keep = bd["alpha"][py, px] > 0.55
            if not np.any(keep):
                continue

            ys_hit = ys_hit[keep]
            xs_hit = xs_hit[keep]
            px = px[keep]
            py = py[keep]
            t_vals = t_hit[ys_hit, xs_hit]

            z_ratio = float(z_s) / max(half_t, 0.1)
            bevel_z = np.full(len(xs_hit), z_ratio * 0.25, dtype=np.float32)
            n_loc = np.stack([bd["egx"][py, px], bd["egy"][py, px], bevel_z], axis=1)
            n_norm = np.linalg.norm(n_loc, axis=1, keepdims=True)
            n_loc = np.where(n_norm > 0.1, n_loc / (n_norm + 1e-6), np.array([[0.0, 1.0, 0.0]], dtype=np.float32))
            N_world = n_loc @ R.T
            V_world = -ray_d[ys_hit, xs_hit]
            flip = np.sum(N_world * V_world, axis=1) < 0.0
            N_world[flip] = -N_world[flip]

            seam_ao = 0.78 + 0.22 * (1.0 - z_ratio * z_ratio)
            stripe = (0.90 + 0.10 * math.sin(float(z_s) * 12.0)) * seam_ao
            alb = np.tile(fr4_edge_srgb * stripe, (len(xs_hit), 1))
            metallic = np.full(len(xs_hit), 0.04, dtype=np.float32)
            rough = np.full(len(xs_hit), 0.62, dtype=np.float32)
            cc = np.full(len(xs_hit), 0.10, dtype=np.float32)

            col = _shade_jewelry_pbr(alb, metallic, rough, cc, N_world, V_world, is_enig=is_enig)
            zbuf[ys_hit, xs_hit] = t_vals
            img[ys_hit, xs_hit] = col

    srgb = np.power(np.clip(img, 0.0, 1.0), 1.0 / 2.2)
    hi_u8 = (srgb * 255.0).astype(np.uint8)
    out_u8 = cv2.resize(hi_u8, (canvas_w, canvas_h), interpolation=cv2.INTER_AREA)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(out_u8, mode="RGB").save(out_path)
    return out_path


# ---------------------------------------------------------------------------
# Pure Offline Self-Contained Interactive 3D WebGL HTML Generator (ZERO CDN!)
# ---------------------------------------------------------------------------

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>__PAGE_TITLE__ — PCB Craft Studio 3D Preview</title>
<style>
  :root {
    --bg: #121722;
    --panel: rgba(20, 26, 38, 0.84);
    --border: rgba(255, 255, 255, 0.11);
    --text: #f0f4f9;
    --muted: #9aa7bc;
    --gold: #eab949;
    --ok: #34d399;
    --warn: #fbbf24;
    --bad: #f87171;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body {
    width: 100%; height: 100%; overflow: hidden;
    background: radial-gradient(circle at 50% 40%, #2b354a 0%, #171d29 58%, #0e121a 100%);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    user-select: none;
  }
  #glCanvas {
    position: fixed; inset: 0; width: 100%; height: 100%; display: block; cursor: grab;
  }
  #glCanvas:active { cursor: grabbing; }
  .hud {
    position: fixed; pointer-events: none; z-index: 10;
  }
  .card {
    pointer-events: auto;
    background: var(--panel);
    backdrop-filter: blur(14px);
    -webkit-backdrop-filter: blur(14px);
    border: 1px solid var(--border);
    border-radius: 14px;
    box-shadow: 0 14px 36px rgba(0, 0, 0, 0.42);
  }
  .top-left {
    top: 16px; left: 16px; max-width: 356px; padding: 14px 16px;
  }
  .brand {
    display: flex; align-items: center; gap: 8px; font-size: 11px; letter-spacing: 0.08em;
    text-transform: uppercase; color: var(--gold); font-weight: 700; margin-bottom: 4px;
  }
  .brand-dot {
    width: 8px; height: 8px; border-radius: 50%; background: var(--gold);
    box-shadow: 0 0 10px rgba(234, 185, 73, 0.85);
  }
  .title { font-size: 17px; font-weight: 700; line-height: 1.25; }
  .subtitle { font-size: 12px; color: var(--muted); margin-top: 3px; }
  .auth-badge {
    margin-top: 9px; padding: 6px 10px; border-radius: 9px; font-size: 11px; font-weight: 600;
    background: rgba(52, 211, 153, 0.14); color: #6ee7b7;
    border: 1px solid rgba(52, 211, 153, 0.38); display: none; line-height: 1.35;
  }
  .auth-badge.sim {
    background: rgba(234, 185, 73, 0.12); color: #fde68a;
    border-color: rgba(234, 185, 73, 0.34);
  }
  .dfm-list { margin-top: 10px; display: flex; flex-direction: column; gap: 8px; }
  .dfm-board {
    background: rgba(255, 255, 255, 0.04); border: 1px solid rgba(255, 255, 255, 0.07);
    border-radius: 10px; padding: 8px 10px; font-size: 12px;
  }
  .dfm-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .dfm-name { font-weight: 600; color: #e2e8f0; }
  .badge {
    font-size: 10px; font-weight: 700; padding: 2px 7px; border-radius: 999px;
    letter-spacing: 0.03em;
  }
  .badge-ok { background: rgba(52, 211, 153, 0.16); color: var(--ok); border: 1px solid rgba(52, 211, 153, 0.35); }
  .badge-warn { background: rgba(248, 113, 113, 0.16); color: var(--bad); border: 1px solid rgba(248, 113, 113, 0.35); }
  .dfm-meta { color: var(--muted); font-size: 11px; margin-top: 4px; display: flex; justify-content: space-between; }
  .gold-bar-wrap {
    margin-top: 5px; height: 5px; border-radius: 999px; background: rgba(255, 255, 255, 0.08); overflow: hidden;
  }
  .gold-bar-fill {
    height: 100%; border-radius: 999px; background: linear-gradient(90deg, #d69e2e, #f6d365);
    transition: width 0.25s ease;
  }

  .top-right {
    top: 16px; right: 16px; width: 280px; padding: 14px; display: flex; flex-direction: column; gap: 12px;
  }
  .sec-label {
    font-size: 11px; font-weight: 600; color: var(--muted); letter-spacing: 0.04em;
    display: flex; justify-content: space-between; margin-bottom: 6px;
  }
  .swatch-grid {
    display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px;
  }
  .swatch {
    height: 30px; border-radius: 8px; border: 2px solid transparent; cursor: pointer;
    position: relative; transition: transform 0.14s ease, border-color 0.14s ease;
  }
  .swatch:hover { transform: translateY(-1px); }
  .swatch.active { border-color: var(--gold); box-shadow: 0 0 0 2px rgba(234, 185, 73, 0.30); }
  .btn-row { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
  .btn-row-3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 6px; }
  button.ctrl-btn {
    background: rgba(255, 255, 255, 0.07); color: var(--text);
    border: 1px solid rgba(255, 255, 255, 0.12); border-radius: 8px;
    padding: 7px 9px; font-size: 12px; font-weight: 500; cursor: pointer;
    transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
  }
  button.ctrl-btn:hover { background: rgba(255, 255, 255, 0.13); border-color: rgba(255, 255, 255, 0.24); }
  button.ctrl-btn.active {
    background: rgba(234, 185, 73, 0.18); border-color: rgba(234, 185, 73, 0.65); color: #fde68a;
  }
  button.ctrl-btn.active-ok {
    background: rgba(52, 211, 153, 0.18); border-color: rgba(52, 211, 153, 0.65); color: #6ee7b7;
  }
  button.primary-btn {
    background: linear-gradient(135deg, #c99732, #f1ca63); color: #111318; font-weight: 700;
    border: none; border-radius: 9px; padding: 9px 12px; font-size: 12px; cursor: pointer;
    transition: filter 0.15s ease, transform 0.1s ease;
  }
  button.primary-btn:hover { filter: brightness(1.08); }
  button.primary-btn:active { transform: scale(0.98); }

  .bottom-bar {
    bottom: 16px; left: 50%; transform: translateX(-50%);
    width: min(620px, calc(100vw - 32px)); padding: 12px 16px;
    display: flex; flex-direction: column; gap: 8px;
  }
  .anim-top { display: flex; align-items: center; gap: 10px; }
  .anim-title { font-size: 12px; font-weight: 600; color: var(--gold); white-space: nowrap; }
  .anim-slider-wrap { flex: 1; display: flex; align-items: center; gap: 10px; }
  input[type="range"] {
    -webkit-appearance: none; appearance: none; width: 100%; height: 6px;
    border-radius: 999px; background: rgba(255, 255, 255, 0.16); outline: none; cursor: pointer;
  }
  input[type="range"]::-webkit-slider-thumb {
    -webkit-appearance: none; appearance: none; width: 16px; height: 16px; border-radius: 50%;
    background: var(--gold); border: 2px solid #121620; box-shadow: 0 0 8px rgba(234, 185, 73, 0.75);
  }
  .anim-pct { font-size: 12px; font-variant-numeric: tabular-nums; color: var(--text); width: 42px; text-align: right; }
  .anim-presets { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .hint-text { font-size: 11px; color: var(--muted); }

  @media (max-width: 780px) {
    .top-left { max-width: 220px; padding: 10px 12px; }
    .top-right { width: 220px; padding: 10px; }
  }
</style>
</head>
<body>
<canvas id="glCanvas"></canvas>

<!-- Top-Left: Project & DFM Free-Tier Dashboard -->
<div class="hud top-left card">
  <div class="brand"><span class="brand-dot"></span>PCB Craft Studio · 3D Offline</div>
  <div class="title" id="projTitle"></div>
  <div class="subtitle" id="projSub"></div>
  <div class="auth-badge" id="authBadge">✅ 贴图来源：专业版 EDA Pro 官方真 2D 渲染</div>
  <div class="dfm-list" id="dfmList"></div>
</div>

<!-- Top-Right: Texture Source, Material & Camera Controls -->
<div class="hud top-right card">
  <div id="texSourceSection" style="display:none;">
    <div class="sec-label"><span>贴图来源 Texture Source</span><span id="texSourceLabel">真·在线打板平台</span></div>
    <div class="btn-row">
      <button class="ctrl-btn" id="btnTexLceda">真·在线打板平台 2D 贴图</button>
      <button class="ctrl-btn" id="btnTexSim">8色阻焊打样模拟</button>
    </div>
  </div>
  <div>
    <div class="sec-label"><span>阻焊油墨 Soldermask</span><span id="maskNameLabel"></span></div>
    <div class="swatch-grid" id="swatchGrid"></div>
  </div>
  <div>
    <div class="sec-label"><span>表面工艺 Surface Finish</span><span id="finishLabel"></span></div>
    <div class="btn-row">
      <button class="ctrl-btn" id="btnENIG">沉金 ENIG</button>
      <button class="ctrl-btn" id="btnHASL">喷锡 HASL</button>
    </div>
  </div>
  <div>
    <div class="sec-label"><span>视角控制 Camera</span></div>
    <div class="btn-row-3">
      <button class="ctrl-btn" id="btnReset">重置视角</button>
      <button class="ctrl-btn" id="btnFlip">翻转正反</button>
      <button class="ctrl-btn" id="btnSpin">自动旋转</button>
    </div>
  </div>
  <button class="primary-btn" id="btnSnapshot">导出高清快照 Export PNG</button>
</div>

<!-- Bottom-Center: 3D Stand-Up & Interlock Assembly Timeline -->
<div class="hud bottom-bar card">
  <div class="anim-top">
    <button class="primary-btn" id="btnPlayAnim" style="padding:7px 14px; white-space:nowrap;">▶ 播放立起动画</button>
    <div class="anim-slider-wrap">
      <span class="anim-title" id="animModeLabel">3D 立起拼装</span>
      <input type="range" id="animSlider" min="0" max="100" step="0.5" value="100" />
      <span class="anim-pct" id="animPctLabel">100%</span>
    </div>
  </div>
  <div class="anim-presets">
    <div style="display:flex; gap:6px;">
      <button class="ctrl-btn" id="btnPoseFlat" style="padding:4px 9px; font-size:11px;">2D 平铺 (0%)</button>
      <button class="ctrl-btn" id="btnPoseExplode" style="padding:4px 9px; font-size:11px;">3D 爆炸 (50%)</button>
      <button class="ctrl-btn" id="btnPoseAssembled" style="padding:4px 9px; font-size:11px;">3D 成品 (100%)</button>
    </div>
    <span class="hint-text">左键拖动旋转 · 滚轮缩放 · 右键平移</span>
  </div>
</div>

<script>
"use strict";

const BOARD_IR = __BOARD_IR_JSON__;
const PREBAKED_MESHES = __MESHES_JSON__;
const SOLDERMASK_PRESETS = __SOLDERMASK_JSON__;
const VISUAL_MASK_ENHANCE = __VISUAL_ENHANCE_JSON__;
const FINISH_PRESETS = __FINISH_JSON__;
const LCEDA_NATIVE_TEXTURES = __LCEDA_TEXTURES_JSON__;

(function initStudio3D() {
  const canvas = document.getElementById("glCanvas");
  const gl = canvas.getContext("webgl", {
    antialias: true,
    alpha: true,
    preserveDrawingBuffer: true,
    powerPreference: "high-performance",
  });
  if (!gl) {
    document.body.innerHTML = "<div style='color:#fff;padding:40px;font-size:16px;'>WebGL 不可用，请使用现代桌面浏览器打开此文件。</div>";
    return;
  }

  // ---- State ----
  const mfg = BOARD_IR.manufacturing || {};
  const thickness = Number(mfg.thickness_mm || 1.6);
  const assemblyMode = (BOARD_IR.assembly && BOARD_IR.assembly.mode) || (BOARD_IR.boards.length > 1 ? "multi_3d" : "single_2d");
  const isMulti3D = BOARD_IR.boards.length > 1 || assemblyMode !== "single_2d";
  const isCross3D = assemblyMode === "cross_3d";
  const hasLcedaNative = Object.keys(LCEDA_NATIVE_TEXTURES || {}).length > 0;

  const rawMask = mfg.soldermask || "black";
  const initialMask = rawMask === "matte_black" ? "black" : (rawMask === "clear_fr4" ? "copper" : rawMask);

  const state = {
    texSource: hasLcedaNative ? "lceda" : "sim",
    soldermask: initialMask,
    finish: mfg.finish || "ENIG",
    autoSpin: false,
    yaw: isMulti3D ? 0.54 : 0.34,
    pitch: isMulti3D ? 0.34 : 0.22,
    distance: 140.0,
    panX: 0.0,
    panY: 0.0,
    animProgress: 1.0,
    playing: false,
    lastTime: performance.now(),
    flipped: false,
  };

  // ---- Minimal Matrix Math ----
  function mat4Identity() {
    const m = new Float32Array(16);
    m[0] = m[5] = m[10] = m[15] = 1;
    return m;
  }
  function mat4Perspective(fovyRad, aspect, near, far) {
    const f = 1.0 / Math.tan(fovyRad * 0.5);
    const out = new Float32Array(16);
    out[0] = f / aspect;
    out[5] = f;
    out[10] = (far + near) / (near - far);
    out[11] = -1;
    out[14] = (2 * far * near) / (near - far);
    return out;
  }
  function mat4LookAt(eye, center, up) {
    let zx = eye[0] - center[0], zy = eye[1] - center[1], zz = eye[2] - center[2];
    let zl = Math.hypot(zx, zy, zz) || 1;
    zx /= zl; zy /= zl; zz /= zl;
    let xx = up[1] * zz - up[2] * zy;
    let xy = up[2] * zx - up[0] * zz;
    let xz = up[0] * zy - up[1] * zx;
    let xl = Math.hypot(xx, xy, xz) || 1;
    xx /= xl; xy /= xl; xz /= xl;
    const yx = zy * xz - zz * xy;
    const yy = zz * xx - zx * xz;
    const yz = zx * xy - zy * xx;
    const out = mat4Identity();
    out[0] = xx; out[4] = xy; out[8] = xz; out[12] = -(xx * eye[0] + xy * eye[1] + xz * eye[2]);
    out[1] = yx; out[5] = yy; out[9] = yz; out[13] = -(yx * eye[0] + yy * eye[1] + yz * eye[2]);
    out[2] = zx; out[6] = zy; out[10] = zz; out[14] = -(zx * eye[0] + zy * eye[1] + zz * eye[2]);
    return out;
  }
  function mat4FromTRS(pos, rotDeg) {
    const rx = (rotDeg[0] * Math.PI) / 180;
    const ry = (rotDeg[1] * Math.PI) / 180;
    const rz = (rotDeg[2] * Math.PI) / 180;
    const cx = Math.cos(rx), sx = Math.sin(rx);
    const cy = Math.cos(ry), sy = Math.sin(ry);
    const cz = Math.cos(rz), sz = Math.sin(rz);

    const r00 = cy * cz + sy * sx * sz;
    const r01 = -cy * sz + sy * sx * cz;
    const r02 = sy * cx;
    const r10 = cx * sz;
    const r11 = cx * cz;
    const r12 = -sx;
    const r20 = -sy * cz + cy * sx * sz;
    const r21 = sy * sz + cy * sx * cz;
    const r22 = cy * cx;

    const m = mat4Identity();
    m[0] = r00; m[1] = r10; m[2] = r20;
    m[4] = r01; m[5] = r11; m[6] = r21;
    m[8] = r02; m[9] = r12; m[10] = r22;
    m[12] = pos[0]; m[13] = pos[1]; m[14] = pos[2];
    return m;
  }

  // ---- Dual-Mode PBR Shaders (Authentic EasyEDA Pro 2D Texture + 8-Color Simulation) ----
  const VS_PCB = `
    attribute vec3 aPos;
    attribute vec3 aNormal;
    attribute vec2 aUV;
    attribute float aFaceId;

    uniform mat4 uProj;
    uniform mat4 uView;
    uniform mat4 uModel;

    varying vec3 vWorldPos;
    varying vec3 vNormal;
    varying vec2 vUV;
    varying float vFaceId;
    varying vec3 vLocalPos;

    void main() {
      vec4 wp = uModel * vec4(aPos, 1.0);
      vWorldPos = wp.xyz;
      vNormal = normalize(mat3(uModel) * aNormal);
      vUV = aUV;
      vFaceId = aFaceId;
      vLocalPos = aPos;
      gl_Position = uProj * uView * wp;
    }
  `;

  const FS_PCB = `
    precision highp float;

    uniform sampler2D uAlbedoFront;
    uniform sampler2D uMatFront;
    uniform sampler2D uAlbedoBack;
    uniform sampler2D uMatBack;
    uniform vec3 uCamPos;
    uniform vec2 uTexStep;
    uniform float uIsEnig;
    uniform float uHalfThick;
    uniform float uLcedaFrontMode;
    uniform float uLcedaBackMode;

    varying vec3 vWorldPos;
    varying vec3 vNormal;
    varying vec2 vUV;
    varying float vFaceId;
    varying vec3 vLocalPos;

    void main() {
      vec3 N = normalize(vNormal);
      if (!gl_FrontFacing) N = -N;
      vec3 V = normalize(uCamPos - vWorldPos);

      vec3 albedo;
      float metallic;
      float roughness;
      float clearcoat;
      float isAuthFace = 0.0;

      if (vFaceId > 1.5) {
        // Refined satin olive-charcoal FR4 milled edge with subtle seam AO
        float zRatio = clamp(vLocalPos.z / max(uHalfThick, 0.1), -1.0, 1.0);
        float seamAO = 0.78 + 0.22 * (1.0 - zRatio * zRatio);
        float weave = 0.90 + 0.10 * sin(vLocalPos.z * 13.0) * cos((vLocalPos.x + vLocalPos.y) * 2.4);
        albedo = vec3(0.34, 0.31, 0.21) * weave * seamAO;
        metallic = 0.04;
        roughness = 0.62;
        clearcoat = 0.10;
      } else {
        vec2 uv = vec2(vUV.x, 1.0 - vUV.y);
        vec4 matSample;
        float hR, hU, hL, hD;
        if (vFaceId < 0.5) {
          albedo = texture2D(uAlbedoFront, uv).rgb;
          matSample = texture2D(uMatFront, uv);
          hR = texture2D(uMatFront, uv + vec2(uTexStep.x, 0.0)).b;
          hL = texture2D(uMatFront, uv - vec2(uTexStep.x, 0.0)).b;
          hU = texture2D(uMatFront, uv + vec2(0.0, uTexStep.y)).b;
          hD = texture2D(uMatFront, uv - vec2(0.0, uTexStep.y)).b;
          isAuthFace = uLcedaFrontMode;
        } else {
          albedo = texture2D(uAlbedoBack, uv).rgb;
          matSample = texture2D(uMatBack, uv);
          hR = texture2D(uMatBack, uv + vec2(uTexStep.x, 0.0)).b;
          hL = texture2D(uMatBack, uv - vec2(uTexStep.x, 0.0)).b;
          hU = texture2D(uMatBack, uv + vec2(0.0, uTexStep.y)).b;
          hD = texture2D(uMatBack, uv - vec2(0.0, uTexStep.y)).b;
          isAuthFace = uLcedaBackMode;
        }
        metallic = matSample.r;
        roughness = clamp(matSample.g, 0.12, 0.85);
        clearcoat = matSample.a;

        if (isAuthFace < 0.5) {
          float microWeave = 0.014 * sin(vLocalPos.x * 18.0) * sin(vLocalPos.y * 18.0);
          albedo = clamp(albedo + vec3(microWeave * (1.0 - metallic * 0.85)), 0.0, 1.0);
        }

        float bumpGain = mix(1.15 + 0.85 * metallic, 0.45 + 0.35 * metallic, isAuthFace);
        float dx = (hR - hL) * bumpGain;
        float dy = (hU - hD) * bumpGain;
        vec3 upRef = abs(N.y) < 0.9 ? vec3(0.0, 1.0, 0.0) : vec3(1.0, 0.0, 0.0);
        vec3 T = normalize(cross(upRef, N));
        vec3 B = cross(N, T);
        N = normalize(N - T * dx + B * dy);
      }

      albedo = pow(max(albedo, vec3(0.0001)), vec3(2.2));

      vec3 L1 = normalize(vec3(0.46, 0.74, 0.49));
      vec3 L2 = normalize(vec3(-0.68, 0.44, -0.58));
      vec3 L3 = normalize(vec3(-0.26, 0.32, 0.91));

      if (isAuthFace > 0.5) {
        // Authentic EasyEDA Pro 2D texture mode: faithful colors + gentle 3D lighting & subtle gold gleam!
        float nl1 = max(dot(N, L1), 0.0);
        float nl2 = max(dot(N, L2), 0.0);
        float shade = 0.66 + 0.38 * nl1 + 0.16 * nl2;
        vec3 H1 = normalize(L1 + V);
        float ndh1 = max(dot(N, H1), 0.0);
        float goldSpec = pow(ndh1, 64.0) * metallic * 0.55;
        float clearSpec = pow(ndh1, 96.0) * (1.0 - metallic) * 0.08;
        vec3 colAuth = albedo * shade + mix(vec3(1.0), albedo, 0.6) * goldSpec + vec3(clearSpec);
        colAuth = pow(clamp(colAuth, 0.0, 1.0), vec3(1.0 / 2.2));
        gl_FragColor = vec4(colAuth, 1.0);
        return;
      }

      float shininess = clamp(2.0 / (roughness * roughness + 0.018) - 2.0, 10.0, 220.0);
      vec3 F0 = mix(vec3(0.032), albedo, metallic);
      float NdotV = max(dot(N, V), 0.0);
      vec3 R = reflect(-V, N);

      float envSky = clamp(R.y * 0.5 + 0.5, 0.0, 1.0);
      float stripPos = R.x * 0.72 + R.y * 0.58 + R.z * 0.38;
      float sbChamp = exp(-((stripPos - 0.62) * (stripPos - 0.62)) / 0.075) * 1.75;
      float sbCool = exp(-((R.x + 0.52)*(R.x + 0.52) + (R.y - 0.42)*(R.y - 0.42)) * 5.2) * 0.82;
      float darkCard = exp(-((stripPos + 0.22) * (stripPos + 0.22)) / 0.14);
      float baseEnvScale = 1.0 - 0.64 * darkCard;

      vec3 champTint = mix(vec3(1.12, 1.15, 1.20), vec3(1.24, 1.14, 0.84), uIsEnig);
      vec3 bronzeAmb = mix(vec3(0.22, 0.24, 0.28), vec3(0.34, 0.22, 0.07), uIsEnig);

      vec3 envCol = vec3(0.06 + 0.14 * envSky, 0.07 + 0.15 * envSky, 0.09 + 0.18 * envSky) * baseEnvScale
                  + sbChamp * champTint
                  + sbCool * vec3(0.58, 0.72, 0.98);

      vec3 fresnel = F0 + (1.0 - F0) * pow(1.0 - NdotV, 4.5);
      float envW = (1.0 - roughness * 0.72) * (0.08 + 0.92 * metallic);

      float nl1 = max(dot(N, L1), 0.0);
      float nl2 = max(dot(N, L2), 0.0);
      float nl3 = max(dot(N, L3), 0.0);
      float diffGain = min(0.32 + 0.56 * nl1 + 0.22 * nl2 + 0.40 * nl3, 1.00);

      vec3 col = albedo * (1.0 - 0.80 * metallic) * diffGain
               + bronzeAmb * (metallic * (1.0 - darkCard * 0.30)) * 0.26
               + envCol * fresnel * envW;

      float ccFresnel = 0.02 + 0.98 * pow(1.0 - NdotV, 5.2);
      float ccEnv = (pow(clamp(sbChamp * 0.45, 0.0, 1.0), 2.5) * 0.06 + sbCool * 0.04) * clearcoat * (0.14 + 0.86 * ccFresnel) * (1.0 - metallic * 0.75);
      col += ccEnv * vec3(0.96, 0.98, 1.0);

      vec3 specTint = mix(F0, champTint * 0.52 + albedo * 0.48, 0.35 * metallic);

      vec3 H1 = normalize(L1 + V);
      float ndh1 = max(dot(N, H1), 0.0);
      float sp1 = pow(ndh1, shininess) * (0.04 + 1.28 * metallic) * step(0.001, nl1);
      float cc1 = pow(ndh1, 128.0) * clearcoat * 0.20 * step(0.001, nl1) * (1.0 - metallic * 0.65);
      col += (specTint * sp1 * 1.55 + vec3(cc1)) * vec3(1.15, 1.10, 1.00);

      vec3 H2 = normalize(L2 + V);
      float ndh2 = max(dot(N, H2), 0.0);
      float sp2 = pow(ndh2, shininess) * (0.04 + 1.10 * metallic) * step(0.001, nl2);
      float cc2 = pow(ndh2, 128.0) * clearcoat * 0.16 * step(0.001, nl2) * (1.0 - metallic * 0.65);
      col += (specTint * sp2 * 1.35 + vec3(cc2)) * vec3(0.52, 0.65, 0.90);

      vec3 H3 = normalize(L3 + V);
      float ndh3 = max(dot(N, H3), 0.0);
      float sp3 = pow(ndh3, shininess) * (0.03 + 0.95 * metallic) * step(0.001, nl3);
      float cc3 = pow(ndh3, 128.0) * clearcoat * 0.14 * step(0.001, nl3) * (1.0 - metallic * 0.65);
      col += (specTint * sp3 * 1.05 + vec3(cc3)) * vec3(0.44, 0.43, 0.42);

      // Color-preserving soft-knee shoulder (exact 1:1 linear below 0.90, smooth metallic specular rolloff above)
      vec3 over = max(col - vec3(0.90), vec3(0.0));
      vec3 rolled = vec3(0.90) + over / (vec3(1.0) + over / vec3(0.10));
      col = mix(col, rolled, step(vec3(0.90), col));
      col = pow(clamp(col, 0.0, 1.0), vec3(1.0 / 2.2));
      gl_FragColor = vec4(col, 1.0);
    }
  `;

  const VS_FLOOR = `
    attribute vec3 aPos;
    uniform mat4 uProj;
    uniform mat4 uView;
    varying vec3 vPos;
    void main() {
      vPos = aPos;
      gl_Position = uProj * uView * vec4(aPos, 1.0);
    }
  `;
  const FS_FLOOR = `
    precision mediump float;
    varying vec3 vPos;
    uniform float uRadius;
    void main() {
      float rNorm = length(vPos.xz) / max(uRadius * 1.9, 45.0);
      float fade = exp(-rNorm * rNorm * 2.1);
      float gx = abs(mod(vPos.x + 5.0, 10.0) - 5.0);
      float gz = abs(mod(vPos.z + 5.0, 10.0) - 5.0);
      float grid = (gx < 0.11 || gz < 0.11) ? 0.10 : 0.0;
      float contact = 1.0 - 0.55 * exp(-rNorm * rNorm * 6.5);
      vec3 col = (vec3(0.15, 0.19, 0.27) + vec3(0.24, 0.30, 0.42) * grid) * contact;
      float alpha = clamp((0.36 + grid) * fade, 0.0, 0.68);
      if (alpha < 0.01) discard;
      gl_FragColor = vec4(col, alpha);
    }
  `;

  function compileShader(type, src) {
    const s = gl.createShader(type);
    gl.shaderSource(s, src);
    gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) {
      throw new Error("Shader error: " + gl.getShaderInfoLog(s));
    }
    return s;
  }
  function createProgram(vs, fs) {
    const p = gl.createProgram();
    gl.attachShader(p, compileShader(gl.VERTEX_SHADER, vs));
    gl.attachShader(p, compileShader(gl.FRAGMENT_SHADER, fs));
    gl.linkProgram(p);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
      throw new Error("Link error: " + gl.getProgramInfoLog(p));
    }
    return p;
  }

  const pcbProg = createProgram(VS_PCB, FS_PCB);
  const floorProg = createProgram(VS_FLOOR, FS_FLOOR);

  // ---- Build Extruded 3D Geometry Buffers ----
  function buildBoardBuffers(board, meshData) {
    const bw = board.width_mm;
    const bh = board.height_mm;
    const halfT = thickness * 0.5;
    const verts = meshData.verts;
    const tris = meshData.tris;
    const rings = meshData.wall_rings;

    const data = [];
    function pushV(x, y, z, nx, ny, nz, u, v, fid) {
      data.push(x, y, z, nx, ny, nz, u, v, fid);
    }

    for (let i = 0; i < tris.length; i += 3) {
      const p0 = verts[tris[i]];
      const p1 = verts[tris[i + 1]];
      const p2 = verts[tris[i + 2]];
      pushV(p0[0] - bw * 0.5, p0[1] - bh * 0.5, halfT, 0, 0, 1, p0[0] / bw, p0[1] / bh, 0);
      pushV(p1[0] - bw * 0.5, p1[1] - bh * 0.5, halfT, 0, 0, 1, p1[0] / bw, p1[1] / bh, 0);
      pushV(p2[0] - bw * 0.5, p2[1] - bh * 0.5, halfT, 0, 0, 1, p2[0] / bw, p2[1] / bh, 0);
    }

    for (let i = 0; i < tris.length; i += 3) {
      const p0 = verts[tris[i]];
      const p1 = verts[tris[i + 1]];
      const p2 = verts[tris[i + 2]];
      pushV(p0[0] - bw * 0.5, p0[1] - bh * 0.5, -halfT, 0, 0, -1, p0[0] / bw, p0[1] / bh, 1);
      pushV(p2[0] - bw * 0.5, p2[1] - bh * 0.5, -halfT, 0, 0, -1, p2[0] / bw, p2[1] / bh, 1);
      pushV(p1[0] - bw * 0.5, p1[1] - bh * 0.5, -halfT, 0, 0, -1, p1[0] / bw, p1[1] / bh, 1);
    }

    for (let r = 0; r < rings.length; r++) {
      const ring = rings[r];
      const n = ring.length;
      for (let i = 0; i < n; i++) {
        const a = ring[i];
        const b = ring[(i + 1) % n];
        const dx = b[0] - a[0];
        const dy = b[1] - a[1];
        const len = Math.hypot(dx, dy);
        if (len < 1e-5) continue;
        const nx = dy / len;
        const ny = -dx / len;
        const ax = a[0] - bw * 0.5, ay = a[1] - bh * 0.5;
        const bx = b[0] - bw * 0.5, by = b[1] - bh * 0.5;

        pushV(ax, ay, halfT, nx, ny, 0, 0, 0, 2);
        pushV(ax, ay, -halfT, nx, ny, 0, 0, 1, 2);
        pushV(bx, by, -halfT, nx, ny, 0, 1, 1, 2);

        pushV(ax, ay, halfT, nx, ny, 0, 0, 0, 2);
        pushV(bx, by, -halfT, nx, ny, 0, 1, 1, 2);
        pushV(bx, by, halfT, nx, ny, 0, 1, 0, 2);
      }
    }

    const vbo = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(data), gl.STATIC_DRAW);

    return {
      vbo: vbo,
      vertCount: data.length / 9,
      texFrontAlbedo: gl.createTexture(),
      texFrontMat: gl.createTexture(),
      texBackAlbedo: gl.createTexture(),
      texBackMat: gl.createTexture(),
      texLcedaFront: null,
      hasLcedaReady: false,
      texSize: [1024, 1024],
    };
  }

  // ---- Procedural Canvas2D Texture Synthesizer & EasyEDA Image Loader ----
  function drawPolyList(ctx, list, bw, bh, cw, ch, fillStyle) {
    if (!list || list.length === 0) return;
    ctx.fillStyle = fillStyle;
    const sx = cw / bw;
    const sy = ch / bh;
    for (let i = 0; i < list.length; i++) {
      const poly = list[i];
      const outer = poly.outer;
      if (!outer || outer.length < 3) continue;
      ctx.beginPath();
      ctx.moveTo(outer[0][0] * sx, ch - outer[0][1] * sy);
      for (let j = 1; j < outer.length; j++) {
        ctx.lineTo(outer[j][0] * sx, ch - outer[j][1] * sy);
      }
      ctx.closePath();
      const holes = poly.holes || [];
      for (let h = 0; h < holes.length; h++) {
        const hr = holes[h];
        if (hr.length < 3) continue;
        ctx.moveTo(hr[0][0] * sx, ch - hr[0][1] * sy);
        for (let k = 1; k < hr.length; k++) {
          ctx.lineTo(hr[k][0] * sx, ch - hr[k][1] * sy);
        }
        ctx.closePath();
      }
      ctx.fill("evenodd");
    }
  }

  function uploadImageOrCanvasTexture(tex, src) {
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, src);
  }

  const offAlb = document.createElement("canvas");
  const offMat = document.createElement("canvas");

  function updateBoardTextures(board, gpu) {
    const enh = VISUAL_MASK_ENHANCE[state.soldermask] || VISUAL_MASK_ENHANCE.black;
    const preset = SOLDERMASK_PRESETS[state.soldermask] || enh;
    const fin = FINISH_PRESETS[state.finish] || FINISH_PRESETS.ENIG;
    const silkIsBlack = (enh.silk_default || preset.silk_default) === "black";

    const bw = board.width_mm;
    const bh = board.height_mm;
    const maxDim = 1024;
    let cw, ch;
    if (bw >= bh) {
      cw = maxDim;
      ch = Math.max(128, Math.round((bh / bw) * maxDim));
    } else {
      ch = maxDim;
      cw = Math.max(128, Math.round((bw / bh) * maxDim));
    }
    offAlb.width = offMat.width = cw;
    offAlb.height = offMat.height = ch;
    gpu.texSize = [cw, ch];

    const cA = offAlb.getContext("2d");
    const cM = offMat.getContext("2d");

    const bRgbArr = enh.base_rgb || preset.base_rgb;
    const cRgbArr = enh.copper_rgb || preset.copper_rgb;
    const baseRgb = `rgb(${bRgbArr[0]},${bRgbArr[1]},${bRgbArr[2]})`;
    const copRgb = `rgb(${cRgbArr[0]},${cRgbArr[1]},${cRgbArr[2]})`;
    const goldRgb = state.finish === "ENIG" ? "rgb(230,188,78)" : "rgb(160,160,160)";
    const silkRgb = silkIsBlack ? "rgb(0,0,0)" : "rgb(255,255,255)";
    const bareRgb = "rgb(174,174,103)";

    const roughBase = Math.round(Math.min(0.68, Math.max(0.16, 1.0 - (preset.gloss || 0.50) * 0.80)) * 255);
    const roughCop = Math.max(34, roughBase - 26);
    const roughGold = state.finish === "ENIG" ? 38 : 54;
    const ccBase = Number(enh.clearcoat !== undefined ? enh.clearcoat : (preset.gloss || 0.55));
    const ccCop = Math.min(0.95, ccBase + 0.12);

    const layers = board.layers || {};

    function renderFace(side, texAlb, texMat) {
      cA.fillStyle = baseRgb;
      cA.fillRect(0, 0, cw, ch);
      cM.clearRect(0, 0, cw, ch);
      cM.fillStyle = `rgba(8,${roughBase},56,${ccBase.toFixed(2)})`;
      cM.fillRect(0, 0, cw, ch);

      drawPolyList(cA, layers[side + "_copper"], bw, bh, cw, ch, copRgb);
      drawPolyList(cM, layers[side + "_copper"], bw, bh, cw, ch, `rgba(42,${roughCop},128,${ccCop.toFixed(2)})`);

      drawPolyList(cA, layers[side + "_bare"], bw, bh, cw, ch, bareRgb);
      drawPolyList(cM, layers[side + "_bare"], bw, bh, cw, ch, "rgba(5,144,30,0.12)");

      drawPolyList(cA, layers[side + "_gold"], bw, bh, cw, ch, goldRgb);
      drawPolyList(cM, layers[side + "_gold"], bw, bh, cw, ch, `rgba(246,${roughGold},206,0.35)`);

      drawPolyList(cA, layers[side + "_silk"], bw, bh, cw, ch, silkRgb);
      drawPolyList(cM, layers[side + "_silk"], bw, bh, cw, ch, "rgba(6,152,242,0.18)");

      uploadImageOrCanvasTexture(texAlb, offAlb);
      uploadImageOrCanvasTexture(texMat, offMat);
    }

    renderFace("top", gpu.texFrontAlbedo, gpu.texFrontMat);
    renderFace("bottom", gpu.texBackAlbedo, gpu.texBackMat);
  }

  function loadLcedaNativeTexture(board, gpu) {
    const uri = LCEDA_NATIVE_TEXTURES && LCEDA_NATIVE_TEXTURES[board.id];
    if (!uri) return;
    const tex = gl.createTexture();
    gpu.texLcedaFront = tex;
    const img = new Image();
    img.onload = function () {
      uploadImageOrCanvasTexture(tex, img);
      gpu.hasLcedaReady = true;
    };
    img.src = uri;
  }

  const boardObjs = BOARD_IR.boards.map((b, idx) => {
    const gpu = buildBoardBuffers(b, PREBAKED_MESHES[idx]);
    updateBoardTextures(b, gpu);
    loadLcedaNativeTexture(b, gpu);
    return { board: b, gpu: gpu };
  });

  // Floor quad buffer
  const floorR = 260.0;
  const floorBuf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, floorBuf);
  gl.bufferData(
    gl.ARRAY_BUFFER,
    new Float32Array([
      -floorR, 0, -floorR,
       floorR, 0, -floorR,
       floorR, 0,  floorR,
      -floorR, 0, -floorR,
       floorR, 0,  floorR,
      -floorR, 0,  floorR,
    ]),
    gl.STATIC_DRAW
  );

  // ---- Animation Pose Solver (Flat 2D -> Upright Exploded 3D -> Assembled 3D) ----
  function smoothstep(edge0, edge1, x) {
    const t = Math.max(0, Math.min(1, (x - edge0) / (edge1 - edge0)));
    return t * t * (3 - 2 * t);
  }
  function lerp(a, b, t) { return a + (b - a) * t; }

  function computeBoardPose(board, idx, progress) {
    const t3d = board.transform_3d || {};
    const bw = board.width_mm;
    const bh = board.height_mm;

    if (!isMulti3D) {
      const rise = smoothstep(0.0, 1.0, progress);
      const pos = [0, lerp(thickness * 0.5, bh * 0.52, rise), 0];
      const rot = [lerp(-90.0, -8.0, rise), 0, 0];
      return { pos, rot };
    }

    const asmPos = t3d.pos_mm || [0, bh * 0.5, 0];
    const asmRot = t3d.rot_deg || [0, 0, 0];
    const expVec = t3d.explode_vec_mm || [0, idx * 24.0, 0];
    const expPos = [asmPos[0] + expVec[0], asmPos[1] + expVec[1], asmPos[2] + expVec[2]];

    const flatPos = t3d.flat_pos_mm || [(idx === 0 ? -bw * 0.62 : bw * 0.62), thickness * 0.5, 0];
    const flatRot = t3d.flat_rot_deg || [-90, 0, 0];

    if (progress <= 0.5) {
      const u = smoothstep(0.0, 0.5, progress);
      const liftArc = Math.sin(u * Math.PI) * 8.0;
      const pos = [
        lerp(flatPos[0], expPos[0], u),
        lerp(flatPos[1], expPos[1], u) + liftArc,
        lerp(flatPos[2], expPos[2], u),
      ];
      const rot = [
        lerp(flatRot[0], asmRot[0], u),
        lerp(flatRot[1], asmRot[1], u),
        lerp(flatRot[2], asmRot[2], u),
      ];
      return { pos, rot };
    } else {
      const u = smoothstep(0.56, 1.0, progress);
      const pos = [
        lerp(expPos[0], asmPos[0], u),
        lerp(expPos[1], asmPos[1], u),
        lerp(expPos[2], asmPos[2], u),
      ];
      return { pos, rot: asmRot };
    }
  }

  let sceneCenterY = 28.0;
  let sceneRadius = 45.0;
  (function computeSceneBounds() {
    let minY = 1e9, maxY = -1e9, maxR = 20.0;
    for (let i = 0; i < BOARD_IR.boards.length; i++) {
      const b = BOARD_IR.boards[i];
      const pose = computeBoardPose(b, i, 1.0);
      const halfSpan = Math.hypot(b.width_mm, b.height_mm) * 0.5;
      minY = Math.min(minY, pose.pos[1] - halfSpan * 0.7);
      maxY = Math.max(maxY, pose.pos[1] + halfSpan * 0.7);
      maxR = Math.max(maxR, Math.hypot(pose.pos[0], pose.pos[2]) + halfSpan);
    }
    sceneCenterY = Math.max(12.0, (Math.max(0, minY) + maxY) * 0.5);
    sceneRadius = Math.max(30.0, maxR);
    state.distance = sceneRadius * (isMulti3D ? 2.60 : 2.25);
  })();

  // ---- Populate UI Dashboard & Controls ----
  document.getElementById("projTitle").textContent = BOARD_IR.project_name || "PCB Craft Studio";
  const modeLabels = {
    standee_base: "v2.0 3D 榫卯立牌 + 底座 (Standee + Base)",
    cross_3d: "v2.0 3D 十字插接立体模型 (Cross-Slot 3D)",
    easel: "v2.0 3D 15°斜立画框 / 手机支架 (Easel Kickstand)",
    diorama: "v2.0 3D 多层景深立体舞台 (2.5D Diorama Stage)",
    finger_box: "v2.0 3D 折纸指接灯笼笔筒盒 (Origami Finger-Joint Box)",
  };
  const modeText = modeLabels[assemblyMode] || "v1.0 2D 沉金工艺艺术板 (Art PCB)";
  document.getElementById("projSub").textContent = `${modeText} · ${thickness}mm FR4 · ${BOARD_IR.boards.length} 板`;

  const authBadge = document.getElementById("authBadge");
  const texSourceSection = document.getElementById("texSourceSection");
  const texSourceLabel = document.getElementById("texSourceLabel");
  const btnTexLceda = document.getElementById("btnTexLceda");
  const btnTexSim = document.getElementById("btnTexSim");

  function syncTexSourceUI() {
    if (!hasLcedaNative) {
      authBadge.style.display = "none";
      texSourceSection.style.display = "none";
      return;
    }
    authBadge.style.display = "block";
    texSourceSection.style.display = "block";
    const isAuth = state.texSource === "lceda";
    btnTexLceda.classList.toggle("active-ok", isAuth);
    btnTexSim.classList.toggle("active", !isAuth);
    texSourceLabel.textContent = isAuth ? "真·在线打板平台 2D" : "8色阻焊模拟";
    authBadge.classList.toggle("sim", !isAuth);
    authBadge.textContent = isAuth
      ? "✅ 贴图来源：专业版 EDA Pro 官方真 2D 渲染"
      : "🎨 贴图来源：8色阻焊打样模拟（点右侧切回真·在线打板平台）";
  }

  btnTexLceda.addEventListener("click", () => {
    state.texSource = "lceda";
    syncTexSourceUI();
  });
  btnTexSim.addEventListener("click", () => {
    state.texSource = "sim";
    syncTexSourceUI();
  });
  syncTexSourceUI();

  const dfmList = document.getElementById("dfmList");

  function renderDFM() {
    const finObj = FINISH_PRESETS[state.finish] || FINISH_PRESETS.ENIG;
    const limit = finObj.free_gold_limit_pct;
    dfmList.innerHTML = "";
    BOARD_IR.boards.forEach((b) => {
      const m = b.metrics || {};
      const totalGold = Number(m.total_gold_pct || 0);
      const sizeOk = b.width_mm <= 100.0 && b.height_mm <= 100.0;
      const goldOk = totalGold <= limit;
      const allOk = sizeOk && goldOk;
      const barPct = Math.min(100, (totalGold / Math.max(limit, 20.0)) * 100);
      const el = document.createElement("div");
      el.className = "dfm-board";
      el.innerHTML = `
        <div class="dfm-row">
          <span class="dfm-name">${b.name || b.id}</span>
          <span class="badge ${allOk ? "badge-ok" : "badge-warn"}">${allOk ? "免费打样 PASS" : "超限 CHECK"}</span>
        </div>
        <div class="dfm-meta">
          <span>尺寸 ${b.width_mm} × ${b.height_mm} mm</span>
          <span>双面露铜 ${totalGold.toFixed(1)}% / ${limit}%</span>
        </div>
        <div class="gold-bar-wrap"><div class="gold-bar-fill" style="width:${barPct.toFixed(1)}%"></div></div>
      `;
      dfmList.appendChild(el);
    });
  }
  renderDFM();

  const swatchGrid = document.getElementById("swatchGrid");
  const maskNameLabel = document.getElementById("maskNameLabel");
  const swatchBtns = {};
  const UI_SWATCH_KEYS = ["green", "blue", "red", "yellow", "white", "black", "purple", "copper"];
  UI_SWATCH_KEYS.forEach((key) => {
    const enh = VISUAL_MASK_ENHANCE[key];
    if (!enh) return;
    const rgb = enh.swatch_rgb || enh.base_rgb;
    const btn = document.createElement("button");
    btn.className = "swatch" + (key === state.soldermask ? " active" : "");
    btn.title = enh.label;
    btn.style.background = `rgb(${rgb[0]},${rgb[1]},${rgb[2]})`;
    btn.addEventListener("click", () => {
      state.soldermask = key;
      if (hasLcedaNative) {
        state.texSource = "sim";
        syncTexSourceUI();
      }
      Object.keys(swatchBtns).forEach((k) => swatchBtns[k].classList.toggle("active", k === key));
      maskNameLabel.textContent = enh.label.split(" ")[0];
      boardObjs.forEach((o) => updateBoardTextures(o.board, o.gpu));
    });
    swatchGrid.appendChild(btn);
    swatchBtns[key] = btn;
  });
  maskNameLabel.textContent = (VISUAL_MASK_ENHANCE[state.soldermask] || VISUAL_MASK_ENHANCE.black).label.split(" ")[0];

  const btnENIG = document.getElementById("btnENIG");
  const btnHASL = document.getElementById("btnHASL");
  const finishLabel = document.getElementById("finishLabel");
  function syncFinishUI() {
    btnENIG.classList.toggle("active", state.finish === "ENIG");
    btnHASL.classList.toggle("active", state.finish === "HASL");
    finishLabel.textContent = state.finish === "ENIG" ? "沉金" : "喷锡";
    renderDFM();
  }
  btnENIG.addEventListener("click", () => {
    state.finish = "ENIG";
    if (hasLcedaNative) {
      state.texSource = "sim";
      syncTexSourceUI();
    }
    syncFinishUI();
    boardObjs.forEach((o) => updateBoardTextures(o.board, o.gpu));
  });
  btnHASL.addEventListener("click", () => {
    state.finish = "HASL";
    if (hasLcedaNative) {
      state.texSource = "sim";
      syncTexSourceUI();
    }
    syncFinishUI();
    boardObjs.forEach((o) => updateBoardTextures(o.board, o.gpu));
  });
  syncFinishUI();

  document.getElementById("btnReset").addEventListener("click", () => {
    state.yaw = isMulti3D ? 0.54 : 0.34;
    state.pitch = isMulti3D ? 0.34 : 0.22;
    state.distance = sceneRadius * (isMulti3D ? 2.60 : 2.25);
    state.panX = 0;
    state.panY = 0;
    state.flipped = false;
  });
  document.getElementById("btnFlip").addEventListener("click", () => {
    state.flipped = !state.flipped;
    state.yaw += Math.PI;
  });
  const btnSpin = document.getElementById("btnSpin");
  btnSpin.addEventListener("click", () => {
    state.autoSpin = !state.autoSpin;
    btnSpin.classList.toggle("active", state.autoSpin);
  });

  document.getElementById("btnSnapshot").addEventListener("click", () => {
    drawFrame(performance.now());
    const link = document.createElement("a");
    link.download = (BOARD_IR.project_name || "pcb_craft") + "_3d_snapshot.png";
    link.href = canvas.toDataURL("image/png");
    link.click();
  });

  const animSlider = document.getElementById("animSlider");
  const animPctLabel = document.getElementById("animPctLabel");
  const btnPlayAnim = document.getElementById("btnPlayAnim");
  const animModeLabel = document.getElementById("animModeLabel");
  animModeLabel.textContent = isMulti3D ? "3D 立起拼装" : "2D→3D 立起预览";

  function setAnimProgress(p01) {
    state.animProgress = Math.max(0, Math.min(1, p01));
    const pct = Math.round(state.animProgress * 100);
    animSlider.value = String(pct);
    animPctLabel.textContent = pct + "%";
  }

  animSlider.addEventListener("input", () => {
    state.playing = false;
    btnPlayAnim.textContent = "▶ 播放立起动画";
    setAnimProgress(Number(animSlider.value) / 100.0);
  });

  btnPlayAnim.addEventListener("click", () => {
    if (state.playing) {
      state.playing = false;
      btnPlayAnim.textContent = "▶ 播放立起动画";
    } else {
      if (state.animProgress >= 0.99) setAnimProgress(0.0);
      state.playing = true;
      btnPlayAnim.textContent = "⏸ 暂停动画";
    }
  });

  document.getElementById("btnPoseFlat").addEventListener("click", () => {
    state.playing = false;
    btnPlayAnim.textContent = "▶ 播放立起动画";
    setAnimProgress(0.0);
  });
  document.getElementById("btnPoseExplode").addEventListener("click", () => {
    state.playing = false;
    btnPlayAnim.textContent = "▶ 播放立起动画";
    setAnimProgress(0.5);
  });
  document.getElementById("btnPoseAssembled").addEventListener("click", () => {
    state.playing = false;
    btnPlayAnim.textContent = "▶ 播放立起动画";
    setAnimProgress(1.0);
  });

  // ---- Mouse & Touch Orbit Controls ----
  let dragging = false;
  let dragMode = "orbit";
  let lastX = 0, lastY = 0;

  canvas.addEventListener("contextmenu", (e) => e.preventDefault());
  canvas.addEventListener("pointerdown", (e) => {
    dragging = true;
    dragMode = e.button === 2 ? "pan" : "orbit";
    lastX = e.clientX;
    lastY = e.clientY;
    canvas.setPointerCapture(e.pointerId);
  });
  canvas.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    const dx = e.clientX - lastX;
    const dy = e.clientY - lastY;
    lastX = e.clientX;
    lastY = e.clientY;
    if (dragMode === "orbit") {
      state.yaw -= dx * 0.0085;
      state.pitch = Math.max(-1.42, Math.min(1.48, state.pitch + dy * 0.0085));
    } else {
      const panScale = state.distance * 0.0014;
      state.panX -= dx * panScale;
      state.panY += dy * panScale;
    }
  });
  canvas.addEventListener("pointerup", () => { dragging = false; });
  canvas.addEventListener("pointercancel", () => { dragging = false; });
  canvas.addEventListener("wheel", (e) => {
    e.preventDefault();
    const factor = e.deltaY > 0 ? 1.09 : 0.91;
    state.distance = Math.max(24.0, Math.min(620.0, state.distance * factor));
  }, { passive: false });

  // ---- Render Loop ----
  function resizeCanvas() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.floor(window.innerWidth * dpr);
    const h = Math.floor(window.innerHeight * dpr);
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
    gl.viewport(0, 0, canvas.width, canvas.height);
  }

  function drawFrame(now) {
    resizeCanvas();
    const dt = Math.min(0.05, Math.max(0.0, (now - state.lastTime) * 0.001));
    state.lastTime = now;

    if (state.autoSpin) {
      state.yaw += dt * 0.58;
    }
    if (state.playing) {
      const speed = isMulti3D ? 0.28 : 0.42;
      const nextP = state.animProgress + dt * speed;
      if (nextP >= 1.0) {
        setAnimProgress(1.0);
        state.playing = false;
        btnPlayAnim.textContent = "▶ 重播立起动画";
      } else {
        setAnimProgress(nextP);
      }
    }

    gl.clearColor(0.0, 0.0, 0.0, 0.0);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.enable(gl.DEPTH_TEST);
    gl.depthFunc(gl.LEQUAL);

    const aspect = canvas.width / Math.max(1, canvas.height);
    const proj = mat4Perspective((36 * Math.PI) / 180, aspect, 1.0, 1800.0);

    const target = [state.panX, sceneCenterY + state.panY, 0.0];
    const cp = Math.cos(state.pitch);
    const eye = [
      target[0] + state.distance * cp * Math.sin(state.yaw),
      target[1] + state.distance * Math.sin(state.pitch),
      target[2] + state.distance * cp * Math.cos(state.yaw),
    ];
    const view = mat4LookAt(eye, target, [0, 1, 0]);

    // 1. Studio tabletop floor at Y = 0
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
    gl.depthMask(false);
    gl.useProgram(floorProg);
    gl.uniformMatrix4fv(gl.getUniformLocation(floorProg, "uProj"), false, proj);
    gl.uniformMatrix4fv(gl.getUniformLocation(floorProg, "uView"), false, view);
    gl.uniform1f(gl.getUniformLocation(floorProg, "uRadius"), sceneRadius);
    gl.bindBuffer(gl.ARRAY_BUFFER, floorBuf);
    const fPosLoc = gl.getAttribLocation(floorProg, "aPos");
    gl.enableVertexAttribArray(fPosLoc);
    gl.vertexAttribPointer(fPosLoc, 3, gl.FLOAT, false, 0, 0);
    gl.drawArrays(gl.TRIANGLES, 0, 6);
    gl.depthMask(true);
    gl.disable(gl.BLEND);

    // 2. Extruded 3D PCB boards
    gl.useProgram(pcbProg);
    gl.uniformMatrix4fv(gl.getUniformLocation(pcbProg, "uProj"), false, proj);
    gl.uniformMatrix4fv(gl.getUniformLocation(pcbProg, "uView"), false, view);
    gl.uniform3fv(gl.getUniformLocation(pcbProg, "uCamPos"), new Float32Array(eye));
    gl.uniform1f(gl.getUniformLocation(pcbProg, "uIsEnig"), state.finish === "ENIG" ? 1.0 : 0.0);
    gl.uniform1f(gl.getUniformLocation(pcbProg, "uHalfThick"), thickness * 0.5);

    const uModelLoc = gl.getUniformLocation(pcbProg, "uModel");
    const uTexStepLoc = gl.getUniformLocation(pcbProg, "uTexStep");
    const uLcedaFrontLoc = gl.getUniformLocation(pcbProg, "uLcedaFrontMode");
    const uLcedaBackLoc = gl.getUniformLocation(pcbProg, "uLcedaBackMode");
    gl.uniform1i(gl.getUniformLocation(pcbProg, "uAlbedoFront"), 0);
    gl.uniform1i(gl.getUniformLocation(pcbProg, "uMatFront"), 1);
    gl.uniform1i(gl.getUniformLocation(pcbProg, "uAlbedoBack"), 2);
    gl.uniform1i(gl.getUniformLocation(pcbProg, "uMatBack"), 3);

    const aPos = gl.getAttribLocation(pcbProg, "aPos");
    const aNorm = gl.getAttribLocation(pcbProg, "aNormal");
    const aUV = gl.getAttribLocation(pcbProg, "aUV");
    const aFace = gl.getAttribLocation(pcbProg, "aFaceId");
    const stride = 9 * 4;

    for (let i = 0; i < boardObjs.length; i++) {
      const obj = boardObjs[i];
      const pose = computeBoardPose(obj.board, i, state.animProgress);
      const model = mat4FromTRS(pose.pos, pose.rot);
      const useLceda = state.texSource === "lceda" && obj.gpu.hasLcedaReady && obj.gpu.texLcedaFront;
      const useLcedaBack = useLceda && isCross3D;

      gl.uniformMatrix4fv(uModelLoc, false, model);
      gl.uniform2f(uTexStepLoc, 1.5 / obj.gpu.texSize[0], 1.5 / obj.gpu.texSize[1]);
      gl.uniform1f(uLcedaFrontLoc, useLceda ? 1.0 : 0.0);
      gl.uniform1f(uLcedaBackLoc, useLcedaBack ? 1.0 : 0.0);

      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, useLceda ? obj.gpu.texLcedaFront : obj.gpu.texFrontAlbedo);
      gl.activeTexture(gl.TEXTURE1);
      gl.bindTexture(gl.TEXTURE_2D, obj.gpu.texFrontMat);
      gl.activeTexture(gl.TEXTURE2);
      gl.bindTexture(gl.TEXTURE_2D, useLcedaBack ? obj.gpu.texLcedaFront : obj.gpu.texBackAlbedo);
      gl.activeTexture(gl.TEXTURE3);
      gl.bindTexture(gl.TEXTURE_2D, obj.gpu.texBackMat);

      gl.bindBuffer(gl.ARRAY_BUFFER, obj.gpu.vbo);
      gl.enableVertexAttribArray(aPos);
      gl.vertexAttribPointer(aPos, 3, gl.FLOAT, false, stride, 0);
      gl.enableVertexAttribArray(aNorm);
      gl.vertexAttribPointer(aNorm, 3, gl.FLOAT, false, stride, 3 * 4);
      gl.enableVertexAttribArray(aUV);
      gl.vertexAttribPointer(aUV, 2, gl.FLOAT, false, stride, 6 * 4);
      gl.enableVertexAttribArray(aFace);
      gl.vertexAttribPointer(aFace, 1, gl.FLOAT, false, stride, 8 * 4);

      gl.drawArrays(gl.TRIANGLES, 0, obj.gpu.vertCount);
    }
  }

  function tick(now) {
    drawFrame(now);
    requestAnimationFrame(tick);
  }
  requestAnimationFrame(tick);
})();
</script>
</body>
</html>
"""


def generate_html(
    ir: dict[str, Any],
    out_html: str | Path,
    lceda_textures: dict[str, dict[str, Any]] | None = None,
) -> Path:
    """Compile a canonical board_ir dict into a 100% offline 3D WebGL HTML file."""
    meshes = [build_board_triangulation(b) for b in ir["boards"]]
    title = str(ir.get("project_name", "PCB Craft Studio")).replace("<", "&lt;").replace(">", "&gt;")
    lceda_uri_map = {bid: info["data_uri"] for bid, info in (lceda_textures or {}).items()}

    html = (
        HTML_TEMPLATE
        .replace("__PAGE_TITLE__", title)
        .replace("__BOARD_IR_JSON__", json.dumps(ir, ensure_ascii=False, separators=(",", ":")))
        .replace("__MESHES_JSON__", json.dumps(meshes, ensure_ascii=False, separators=(",", ":")))
        .replace("__SOLDERMASK_JSON__", json.dumps(SOLDERMASK_PRESETS, ensure_ascii=False, separators=(",", ":")))
        .replace("__VISUAL_ENHANCE_JSON__", json.dumps(VISUAL_MASK_ENHANCE, ensure_ascii=False, separators=(",", ":")))
        .replace("__FINISH_JSON__", json.dumps(FINISH_PRESETS, ensure_ascii=False, separators=(",", ":")))
        .replace("__LCEDA_TEXTURES_JSON__", json.dumps(lceda_uri_map, ensure_ascii=False, separators=(",", ":")))
    )
    out_path = Path(out_html)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    return out_path


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="PCB Craft Studio — Offline 3D WebGL Renderer & PNG Exporter")
    parser.add_argument("board_ir", type=str, help="Path to canonical board_ir.json")
    parser.add_argument("--out-html", type=str, required=True, help="Output path for self-contained preview_3d.html")
    parser.add_argument("--out-png-dir", type=str, default=None, help="Optional directory for preview_front/back/iso.png")
    parser.add_argument(
        "--lceda-preview-dir",
        type=str,
        default=None,
        help="Optional directory containing EasyEDA Pro native `lceda_2d_<id>.png` captures (auto-detects `<ir_dir>/lceda_native` too)",
    )
    args = parser.parse_args()

    ir = load_board_ir(args.board_ir)
    lceda_textures = collect_lceda_textures(ir, lceda_preview_dir=args.lceda_preview_dir, ir_path=args.board_ir)
    html_path = generate_html(ir, args.out_html, lceda_textures=lceda_textures)
    mode_tag = f"EasyEDA-Native ({len(lceda_textures)}/{len(ir['boards'])} boards)" if lceda_textures else "Procedural-Sim"
    print(f"[PCB Craft 3D Renderer] Wrote offline 3D WebGL viewer ({mode_tag}) -> {html_path} ({html_path.stat().st_size / 1024:.1f} KB)")

    if args.out_png_dir:
        png_dir = Path(args.out_png_dir)
        f_path = render_static_front_back(ir, "top", png_dir / "preview_front.png", lceda_textures=lceda_textures)
        b_path = render_static_front_back(ir, "bottom", png_dir / "preview_back.png", lceda_textures=None)
        iso_path = render_static_iso_3d(ir, png_dir / "preview_iso.png", lceda_textures=lceda_textures)
        print(f"  Static PNGs:")
        print(f"    Front: {f_path}")
        print(f"    Back:  {b_path}")
        print(f"    3D Iso:{iso_path}")


if __name__ == "__main__":
    main()
