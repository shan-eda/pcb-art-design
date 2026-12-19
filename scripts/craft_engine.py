"""
PCB Craft Studio — Clean-Room 2D Art-PCB Geometry & Craft Layer Engine (v1.0)

Supports two seamless entry paths into the canonical `board_ir.json`:
  1. Declarative JSON Recipe (`--recipe craft_recipe.json`):
     AI authors high-level geometric/semantic craft shapes (or references an image).
  2. Direct Image Conversion (`--image art.png`):
     Perceptual Lab quantization into 4 physical PCB craft layers (Soldermask Base,
     Masked Copper, Exposed ENIG Gold / HASL, Silkscreen), with automatic ENIG
     exposure budget control (<= 18% default to stay safely inside JLCPCB's 20%
     free ENIG threshold).

All geometry is computed in exact millimeters (mm) with Shapely, enforcing:
- Board edge copper/gold clearance (>= 0.35 mm)
- Hole clearance (>= 0.35 mm, except intentional gold hole rings)
- Silkscreen keep-out around exposed gold (>= 0.15 mm)
- Double-sided ENIG area accounting (`(top_gold + bottom_gold) / board_area * 100%`)
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image
from shapely.affinity import rotate as shp_rotate, scale as shp_scale, translate as shp_translate
from shapely.geometry import LineString, MultiPolygon, Point, Polygon
from shapely.ops import nearest_points, unary_union

from schema import (
    FINISH_PRESETS,
    LAYER_KEYS,
    SCHEMA_VERSION,
    SOLDERMASK_PRESETS,
    save_board_ir,
)


# ---------------------------------------------------------------------------
# Geometry Helpers
# ---------------------------------------------------------------------------

def _round_ring(coords, decimals: int = 2) -> list[list[float]]:
    pts = [[round(float(x), decimals), round(float(y), decimals)] for x, y in coords]
    if len(pts) >= 2 and pts[0] == pts[-1]:
        pts = pts[:-1]
    return pts


def geom_to_poly_dicts(geom, min_area_mm2: float = 0.08, simplify_tol: float = 0.04) -> list[dict[str, Any]]:
    """Convert any Shapely geometry into clean JSON polygon objects {outer, holes}."""
    if geom is None or geom.is_empty:
        return []
    cleaned = geom.buffer(0)
    if cleaned.is_empty:
        return []

    polys: list[Polygon] = []
    if isinstance(cleaned, Polygon):
        polys = [cleaned]
    elif isinstance(cleaned, MultiPolygon):
        polys = list(cleaned.geoms)
    elif hasattr(cleaned, "geoms"):
        for g in cleaned.geoms:
            if isinstance(g, Polygon):
                polys.append(g)
            elif isinstance(g, MultiPolygon):
                polys.extend(list(g.geoms))

    out: list[dict[str, Any]] = []
    for p in polys:
        if p.area < min_area_mm2:
            continue
        sp = p.simplify(simplify_tol, preserve_topology=True)
        if sp.is_empty or not isinstance(sp, Polygon):
            sp = p
        outer = _round_ring(sp.exterior.coords)
        if len(outer) < 3:
            continue
        holes = []
        for interior in sp.interiors:
            if Polygon(interior).area < min_area_mm2 * 0.5:
                continue
            h_ring = _round_ring(interior.coords)
            if len(h_ring) >= 3:
                holes.append(h_ring)
        out.append({"outer": outer, "holes": holes})
    return out


def poly_dicts_area(poly_dicts: list[dict[str, Any]]) -> float:
    total = 0.0
    for d in poly_dicts:
        try:
            p = Polygon(d["outer"], d.get("holes", []))
            if not p.is_valid:
                p = p.buffer(0)
            total += p.area
        except Exception:
            pass
    return total


# ---------------------------------------------------------------------------
# Procedural Vector Shape Evaluator (for AI Declarative JSON Recipes)
# ---------------------------------------------------------------------------

def eval_shape(spec: dict[str, Any]):
    """Recursively evaluate a declarative JSON shape spec into a Shapely geometry."""
    stype = spec["type"]

    if stype == "circle":
        return Point(spec["cx"], spec["cy"]).buffer(spec["radius"], resolution=32)

    if stype == "ring":
        outer = Point(spec["cx"], spec["cy"]).buffer(spec["r_outer"], resolution=36)
        inner = Point(spec["cx"], spec["cy"]).buffer(spec["r_inner"], resolution=36)
        return outer.difference(inner)

    if stype == "rect":
        x, y, w, h = spec["x"], spec["y"], spec["w"], spec["h"]
        p = Polygon([(x, y), (x + w, y), (x + w, y + h), (x, y + h)])
        if spec.get("rot_deg"):
            p = shp_rotate(p, spec["rot_deg"], origin=(x + w / 2, y + h / 2))
        return p

    if stype == "rounded_rect":
        x, y, w, h = spec["x"], spec["y"], spec["w"], spec["h"]
        r = min(spec.get("radius", 2.0), w * 0.45, h * 0.45)
        inner = Polygon([(x + r, y + r), (x + w - r, y + r), (x + w - r, y + h - r), (x + r, y + h - r)])
        p = inner.buffer(r, resolution=16)
        if spec.get("rot_deg"):
            p = shp_rotate(p, spec["rot_deg"], origin=(x + w / 2, y + h / 2))
        return p

    if stype == "polygon":
        return Polygon(spec["points"]).buffer(0)

    if stype == "regular_polygon":
        cx, cy = spec["cx"], spec["cy"]
        rad = spec["radius"]
        sides = int(spec["sides"])
        rot = float(spec.get("rot_deg", 0.0))
        pts = [
            (
                cx + rad * math.cos(math.radians(rot + i * 360.0 / sides)),
                cy + rad * math.sin(math.radians(rot + i * 360.0 / sides)),
            )
            for i in range(sides)
        ]
        return Polygon(pts)

    if stype == "star":
        cx, cy = spec["cx"], spec["cy"]
        r_out, r_in = spec["r_outer"], spec["r_inner"]
        n = int(spec["points"])
        rot = float(spec.get("rot_deg", 90.0))
        pts = []
        for i in range(n * 2):
            ang = math.radians(rot + i * 180.0 / n)
            r = r_out if i % 2 == 0 else r_in
            pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
        return Polygon(pts)

    if stype == "radial_spokes":
        cx, cy = spec["cx"], spec["cy"]
        r0, r1 = spec["r_inner"], spec["r_outer"]
        count = int(spec["count"])
        w = float(spec["width_mm"])
        rot = float(spec.get("rot_deg", 0.0))
        parts = []
        for i in range(count):
            ang = math.radians(rot + i * 360.0 / count)
            line = LineString([
                (cx + r0 * math.cos(ang), cy + r0 * math.sin(ang)),
                (cx + r1 * math.cos(ang), cy + r1 * math.sin(ang)),
            ])
            parts.append(line.buffer(w / 2.0, cap_style=2))
        return unary_union(parts)

    if stype == "radial_ticks":
        cx, cy = spec["cx"], spec["cy"]
        r0, r1 = spec["r_inner"], spec["r_outer"]
        count = int(spec["count"])
        w_base = float(spec["width_mm"])
        major_every = int(spec.get("major_every", 0))
        w_major = float(spec.get("major_width_mm", w_base * 1.6))
        rot = float(spec.get("rot_deg", 0.0))
        parts = []
        for i in range(count):
            ang = math.radians(rot + i * 360.0 / count)
            is_major = major_every > 0 and (i % major_every == 0)
            ri = r0 if is_major else (r0 + (r1 - r0) * 0.30)
            w = w_major if is_major else w_base
            line = LineString([
                (cx + ri * math.cos(ang), cy + ri * math.sin(ang)),
                (cx + r1 * math.cos(ang), cy + r1 * math.sin(ang)),
            ])
            parts.append(line.buffer(w / 2.0, cap_style=2))
        return unary_union(parts)

    if stype == "orbit_dots":
        cx, cy = spec["cx"], spec["cy"]
        orbit_r = float(spec["orbit_r"])
        dot_r = float(spec["dot_r"])
        count = int(spec["count"])
        rot = float(spec.get("rot_deg", 0.0))
        parts = []
        for i in range(count):
            ang = math.radians(rot + i * 360.0 / count)
            parts.append(Point(cx + orbit_r * math.cos(ang), cy + orbit_r * math.sin(ang)).buffer(dot_r, resolution=16))
        return unary_union(parts)

    if stype == "arc":
        cx, cy = spec["cx"], spec["cy"]
        rad = float(spec["radius"])
        a0, a1 = float(spec["start_deg"]), float(spec["end_deg"])
        w = float(spec["width_mm"])
        steps = max(8, int(abs(a1 - a0) / 4))
        pts = [
            (
                cx + rad * math.cos(math.radians(a0 + (a1 - a0) * t / steps)),
                cy + rad * math.sin(math.radians(a0 + (a1 - a0) * t / steps)),
            )
            for t in range(steps + 1)
        ]
        return LineString(pts).buffer(w / 2.0, cap_style=1)

    if stype == "union":
        g = unary_union([eval_shape(s) for s in spec["shapes"]])
        fillet = float(spec.get("fillet_mm", 0.0))
        if fillet > 0:
            g = g.buffer(fillet, resolution=16).buffer(-fillet, resolution=16)
        return g

    if stype == "difference":
        base = eval_shape(spec["base"])
        sub = unary_union([eval_shape(s) for s in spec["subtract"]])
        return base.difference(sub)

    if stype == "intersect":
        geoms = [eval_shape(s) for s in spec["shapes"]]
        res = geoms[0]
        for g in geoms[1:]:
            res = res.intersection(g)
        return res

    raise ValueError(f"Unsupported shape type: {stype!r}")


# ---------------------------------------------------------------------------
# DFM Clearance + Automatic ENIG Gold Exposure Budget Solver
# ---------------------------------------------------------------------------

def _extract_polygons(geom) -> list[Polygon]:
    """Extract all valid, non-empty Polygon parts from any Shapely geometry."""
    if geom is None or geom.is_empty:
        return []
    cleaned = geom.buffer(0)
    if cleaned.is_empty:
        return []
    polys: list[Polygon] = []
    if isinstance(cleaned, Polygon):
        if cleaned.area > 1e-6:
            polys.append(cleaned)
    elif isinstance(cleaned, MultiPolygon):
        for g in cleaned.geoms:
            if g.area > 1e-6:
                polys.append(g)
    elif hasattr(cleaned, "geoms"):
        for g in cleaned.geoms:
            polys.extend(_extract_polygons(g))
    return polys


def enforce_dfm_and_gold_budget(
    outline_poly: Polygon,
    holes_spec: list[dict[str, Any]],
    layer_geoms: dict[str, Any],
    target_gold_pct: float = 18.0,
    edge_clearance_mm: float = 0.35,
    silk_clearance_mm: float = 0.16,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Apply manufacturing clearances and automatically constrain double-sided
    exposed ENIG gold area within `target_gold_pct` if exceeded.
    """
    board_area = outline_poly.area
    safe_copper_zone = outline_poly.buffer(-edge_clearance_mm)
    safe_silk_zone = outline_poly.buffer(-0.25)

    hole_keepout = None
    gold_rings = []
    if holes_spec:
        h_geoms = []
        for h in holes_spec:
            r_hole = float(h["diameter_mm"]) / 2.0
            h_geoms.append(Point(h["cx"], h["cy"]).buffer(r_hole + 0.30, resolution=24))
            ring_w = float(h.get("gold_ring_mm", 0.0))
            if ring_w > 0:
                outer_r = r_hole + 0.25 + ring_w
                inner_r = r_hole + 0.25
                ring = Point(h["cx"], h["cy"]).buffer(outer_r, resolution=28).difference(
                    Point(h["cx"], h["cy"]).buffer(inner_r, resolution=28)
                )
                gold_rings.append(ring.intersection(outline_poly.buffer(-0.25)))
        hole_keepout = unary_union(h_geoms)

    cleaned: dict[str, Any] = {}
    for k in LAYER_KEYS:
        g = layer_geoms.get(k)
        if g is None or g.is_empty:
            cleaned[k] = Polygon()
            continue
        g = g.buffer(0)
        zone = safe_silk_zone if "silk" in k else safe_copper_zone
        g = g.intersection(zone)
        if hole_keepout is not None and not hole_keepout.is_empty:
            g = g.difference(hole_keepout)
        cleaned[k] = g.buffer(0)

    # Add intentional gold hole rings (protected from hole keepout)
    ring_union = Polygon()
    if gold_rings:
        ring_union = unary_union(gold_rings).buffer(0)
        cleaned["top_gold"] = unary_union([cleaned["top_gold"], ring_union]).buffer(0)
        cleaned["bottom_gold"] = unary_union([cleaned["bottom_gold"], ring_union]).buffer(0)

    # Copper and gold should not conflict with bare FR4 windows before budget accounting
    for side in ("top", "bottom"):
        bare = cleaned[f"{side}_bare"]
        if not bare.is_empty:
            cleaned[f"{side}_copper"] = cleaned[f"{side}_copper"].difference(bare).buffer(0)
            cleaned[f"{side}_gold"] = cleaned[f"{side}_gold"].difference(bare).buffer(0)

    def _gold_pct() -> float:
        return (cleaned["top_gold"].area + cleaned["bottom_gold"].area) / max(board_area, 1e-6) * 100.0

    def _is_hole_ring(poly: Polygon) -> bool:
        if ring_union.is_empty or poly.area <= 1e-9:
            return False
        return poly.intersection(ring_union).area / poly.area > 0.5

    def _mean_radial_dist(poly: Polygon, cx_b: float, cy_b: float) -> float:
        coords = list(poly.exterior.coords)
        if not coords:
            return math.hypot(poly.centroid.x - cx_b, poly.centroid.y - cy_b)
        return sum(math.hypot(x - cx_b, y - cy_b) for x, y in coords) / len(coords)

    # Aesthetic-First ENIG exposure budget solver (top + bottom <= target_gold_pct)
    # Rule 0: If already within target_gold_pct, DO NOT touch any gold shape!
    budget_adjusted = False
    original_gold_pct = _gold_pct()
    if original_gold_pct > target_gold_pct and target_gold_pct > 0:
        budget_adjusted = True
        minx_b, miny_b, maxx_b, maxy_b = outline_poly.bounds
        bw_b = max(maxx_b - minx_b, 1.0)
        bh_b = max(maxy_b - miny_b, 1.0)
        cx_b, cy_b = outline_poly.centroid.x, outline_poly.centroid.y
        board_half_diag = max(0.5 * math.hypot(bw_b, bh_b), 1.0)

        # Stage A: Preserve front hero gold first — trim/demote bottom_gold -> bottom_copper.
        # A1: First smoothly inset only large solid back fills (>= 40 mm2, non-ring)
        #     with round joins so crisp back outlines remain intact when a small trim suffices.
        if _gold_pct() > target_gold_pct and not cleaned["bottom_gold"].is_empty:
            bot_polys = _extract_polygons(cleaned["bottom_gold"])
            large_bot_idx = [i for i, p in enumerate(bot_polys) if (not _is_hole_ring(p)) and p.area >= 40.0]
            if large_bot_idx:
                new_bot = list(bot_polys)
                carved_cores: list[Polygon] = []
                for i in sorted(large_bot_idx, key=lambda idx: -bot_polys[idx].area):
                    if _gold_pct() <= target_gold_pct:
                        break
                    p = new_bot[i]
                    raw_core = p.buffer(-1.2, resolution=20, join_style=1)
                    if not raw_core.is_empty:
                        core = raw_core.buffer(-0.20, resolution=16, join_style=1).buffer(0.20, resolution=16, join_style=1).intersection(raw_core).buffer(0)
                        if not core.is_empty and core.area > 1.0:
                            new_bot[i] = p.difference(core).buffer(0)
                            carved_cores.append(core)
                            cleaned["bottom_gold"] = unary_union([g for g in new_bot if not g.is_empty]).buffer(0)
                if carved_cores:
                    moved = unary_union(carved_cores).intersection(safe_copper_zone)
                    cleaned["bottom_copper"] = unary_union([cleaned["bottom_copper"], moved]).buffer(0)

        # A2: If still over budget, progressively demote bottom_gold polygons to bottom_copper
        #     (non-ring largest polygons first, hole rings / small accents last).
        if _gold_pct() > target_gold_pct and not cleaned["bottom_gold"].is_empty:
            bot_polys = _extract_polygons(cleaned["bottom_gold"])
            bot_polys.sort(key=lambda p: (1 if _is_hole_ring(p) else 0, -p.area))
            demoted_bot: list[Polygon] = []
            for idx, p in enumerate(bot_polys):
                if _gold_pct() <= target_gold_pct:
                    break
                demoted_bot.append(p)
                rem = bot_polys[idx + 1 :]
                cleaned["bottom_gold"] = unary_union(rem).buffer(0) if rem else Polygon()
            if demoted_bot:
                moved = unary_union(demoted_bot).intersection(safe_copper_zone)
                cleaned["bottom_copper"] = unary_union([cleaned["bottom_copper"], moved]).buffer(0)

        # Stage B: Aesthetic-first top_gold selection (NEVER hollow small/medium focal shapes < 40 mm2!).
        # B1: Demote tiny non-ring speckle noise (< 0.8 mm2) to top_copper first.
        if _gold_pct() > target_gold_pct and not cleaned["top_gold"].is_empty:
            top_polys = _extract_polygons(cleaned["top_gold"])
            tiny = [p for p in top_polys if (not _is_hole_ring(p)) and p.area < 0.8]
            keep = [p for p in top_polys if not ((not _is_hole_ring(p)) and p.area < 0.8)]
            if tiny and keep:
                tiny.sort(key=lambda p: p.area)
                demoted_tiny: list[Polygon] = []
                for idx, p in enumerate(tiny):
                    if _gold_pct() <= target_gold_pct:
                        break
                    demoted_tiny.append(p)
                    rem = keep + tiny[idx + 1 :]
                    cleaned["top_gold"] = unary_union(rem).buffer(0)
                if demoted_tiny:
                    moved = unary_union(demoted_tiny).intersection(safe_copper_zone)
                    cleaned["top_copper"] = unary_union([cleaned["top_copper"], moved]).buffer(0)

        # B2: Selectively demote lowest-saliency / peripheral / oversized background top_gold polygons
        #     to top_copper while keeping all focal ornaments, stars, toppers & centerpieces 100% SOLID!
        #     If a single giant connected gold web alone exceeds 85% of target_gold_pct, skip demoting
        #     tiny focal ornaments (< 25 mm2) in B2 and let Stage C smoothly inset the giant web first!
        if _gold_pct() > target_gold_pct and not cleaned["top_gold"].is_empty:
            top_polys = _extract_polygons(cleaned["top_gold"])
            max_single_pct = max((p.area for p in top_polys), default=0.0) / max(board_area, 1e-6) * 100.0
            has_dominant_web = max_single_pct > target_gold_pct * 0.85
            if len(top_polys) > 1:
                def _saliency_score(p: Polygon) -> float:
                    # Higher score = more precious focal ornament (keep solid 24K gold!)
                    if _is_hole_ring(p):
                        return 2.4
                    rel_area = p.area / max(board_area, 1e-6)
                    radial_norm = _mean_radial_dist(p, cx_b, cy_b) / board_half_diag
                    score = 1.6 - 1.15 * radial_norm
                    # Compact focal ornaments & stars (< 40 mm2) get strong protection
                    if 1.2 <= p.area < 40.0:
                        score += 0.55
                    # Upper-center topper emblem (e.g. tree star topper) gets strong protection
                    if abs(p.centroid.x - cx_b) < 0.18 * bw_b and p.centroid.y > cy_b + 0.15 * bh_b and p.area >= 3.0:
                        score += 0.70
                    # Penalize massive flat background-like gold blobs (> 10% of entire board)
                    if rel_area > 0.10:
                        score -= 1.25 * (rel_area - 0.10) * 10.0
                    # Small edge-hugging perimeter rings get lower saliency than central emblems
                    edge_dist = p.distance(outline_poly.exterior)
                    if edge_dist < 2.2 and p.area >= 40.0:
                        score -= 0.65
                    return score

                scored = sorted(top_polys, key=_saliency_score, reverse=True)
                hero_poly = scored[0]
                demote_order = list(reversed(scored[1:]))
                kept_top: list[Polygon] = [hero_poly]
                demoted_top: list[Polygon] = []
                for idx, p in enumerate(demote_order):
                    if _gold_pct() <= target_gold_pct:
                        kept_top.extend(demote_order[idx:])
                        break
                    p_pct = p.area / max(board_area, 1e-6) * 100.0
                    # Never wipe out a dominant connected web that collapses gold < 45% of target,
                    # and don't sacrifice small focal ornaments (< 25 mm2) when a dominant web must be trimmed in Stage C.
                    if (_gold_pct() - p_pct < target_gold_pct * 0.45) or (has_dominant_web and p.area < 25.0):
                        kept_top.append(p)
                        continue
                    demoted_top.append(p)
                    rem = kept_top + demote_order[idx + 1 :]
                    cleaned["top_gold"] = unary_union(rem).buffer(0)
                if demoted_top:
                    moved = unary_union(demoted_top).intersection(safe_copper_zone)
                    cleaned["top_copper"] = unary_union([cleaned["top_copper"], moved]).buffer(0)

        # Stage C: Last-resort smooth concentric inset ONLY for giant solid gold polygons (>= 40 mm2),
        # using round joins (join_style=1) + smooth opening so curves stay silky with zero jagged spikes!
        if _gold_pct() > target_gold_pct and not cleaned["top_gold"].is_empty:
            top_polys = _extract_polygons(cleaned["top_gold"])
            large_indices = [i for i, p in enumerate(top_polys) if p.area >= 40.0]
            if large_indices:
                init_top_polys = list(top_polys)
                init_top_copper = cleaned["top_copper"]
                for frame_w in (2.4, 1.8, 1.4, 1.0, 0.75, 0.55, 0.40):
                    cur_polys = list(init_top_polys)
                    carved_cores: list[Polygon] = []
                    for i in sorted(large_indices, key=lambda idx: -init_top_polys[idx].area):
                        p = init_top_polys[i]
                        raw_core = p.buffer(-frame_w, resolution=24, join_style=1)
                        if raw_core.is_empty:
                            continue
                        smooth_r = min(0.22, frame_w * 0.35)
                        core = (
                            raw_core.buffer(-smooth_r, resolution=16, join_style=1)
                            .buffer(smooth_r, resolution=16, join_style=1)
                            .intersection(raw_core)
                            .buffer(0)
                        )
                        if not core.is_empty and core.area > 0.5:
                            cur_polys[i] = p.difference(core).buffer(0)
                            carved_cores.append(core)
                    if carved_cores:
                        cleaned["top_gold"] = unary_union([g for g in cur_polys if not g.is_empty]).buffer(0)
                        moved = unary_union(carved_cores).intersection(safe_copper_zone)
                        cleaned["top_copper"] = unary_union([init_top_copper, moved]).buffer(0)
                    if _gold_pct() <= target_gold_pct:
                        break

        # Stage D: Extreme safety fallback if a single dense/thin top_gold shape still exceeds
        # target_gold_pct (smooth round-join erosion, then centered radial window) so
        # total_gold_pct <= target_gold_pct is guaranteed while keeping top_gold non-empty.
        if _gold_pct() > target_gold_pct and not cleaned["top_gold"].is_empty:
            base_top = cleaned["top_gold"]
            best_top = base_top
            for erode_d in (0.05, 0.10, 0.16, 0.24, 0.35, 0.50, 0.70):
                eroded = base_top.buffer(-erode_d, resolution=20, join_style=1).buffer(0)
                max_poly_area = max((p.area for p in _extract_polygons(eroded)), default=0.0)
                if eroded.is_empty or max_poly_area < 0.15:
                    break
                best_top = eroded
                if (best_top.area + cleaned["bottom_gold"].area) / max(board_area, 1e-6) * 100.0 <= target_gold_pct:
                    break
            if best_top is not base_top:
                removed = base_top.difference(best_top).intersection(safe_copper_zone)
                cleaned["top_gold"] = best_top
                cleaned["top_copper"] = unary_union([cleaned["top_copper"], removed]).buffer(0)

        if _gold_pct() > target_gold_pct and not cleaned["top_gold"].is_empty:
            base_top = cleaned["top_gold"]
            target_area = max(0.15, (target_gold_pct / 100.0) * board_area - cleaned["bottom_gold"].area)
            anchor = base_top.representative_point()
            minx_t, miny_t, maxx_t, maxy_t = base_top.bounds
            r_hi = math.hypot(maxx_t - minx_t, maxy_t - miny_t) + 1.0
            r_lo = 0.0
            best_clip = None
            for _ in range(22):
                r_mid = 0.5 * (r_lo + r_hi)
                clipped = base_top.intersection(anchor.buffer(r_mid, resolution=32)).buffer(0)
                if clipped.area <= target_area:
                    max_poly_area = max((p.area for p in _extract_polygons(clipped)), default=0.0)
                    if not clipped.is_empty and max_poly_area >= 0.12:
                        best_clip = clipped
                    r_lo = r_mid
                else:
                    r_hi = r_mid
            if best_clip is not None and not best_clip.is_empty:
                removed = base_top.difference(best_clip).intersection(safe_copper_zone)
                cleaned["top_gold"] = best_clip
                cleaned["top_copper"] = unary_union([cleaned["top_copper"], removed]).buffer(0)

    # Silkscreen keep-out around exposed gold (never print white ink over shiny gold!)
    for side in ("top", "bottom"):
        g = cleaned[f"{side}_gold"]
        s = cleaned[f"{side}_silk"]
        if not g.is_empty and not s.is_empty:
            cleaned[f"{side}_silk"] = s.difference(g.buffer(silk_clearance_mm)).buffer(0)

    # JLCPCB CAM hardening: carve 0.18 mm nominal clearance in *_bare around *_silk so
    # silkscreen strokes ALWAYS sit on solid soldermask with >= 0.12 mm margin from GTS/GBS
    # openings even after polygon simplification/rounding (prevents factory CAM clipping).
    for side in ("top", "bottom"):
        bare = cleaned[f"{side}_bare"]
        s = cleaned[f"{side}_silk"]
        if not bare.is_empty and not s.is_empty:
            cleaned[f"{side}_bare"] = bare.difference(s.buffer(0.18)).buffer(0)

    # Copper under soldermask should not conflict with bare FR4 windows
    for side in ("top", "bottom"):
        bare = cleaned[f"{side}_bare"]
        if not bare.is_empty:
            cleaned[f"{side}_copper"] = cleaned[f"{side}_copper"].difference(bare).buffer(0)
            cleaned[f"{side}_gold"] = cleaned[f"{side}_gold"].difference(bare).buffer(0)

    # Classic PCB-art optical trick: add a backside masked copper backing pad under large
    # top_bare windows (> 50 mm2, when bottom_bare is empty) to warm translucent FR4 into
    # a richer golden-toast brown with zero extra ENIG gold exposure.
    if (
        (not cleaned["top_bare"].is_empty)
        and cleaned["top_bare"].area > 50.0
        and cleaned["bottom_bare"].is_empty
    ):
        backing = cleaned["top_bare"].buffer(-0.2, resolution=16, join_style=1).intersection(safe_copper_zone)
        if hole_keepout is not None and not hole_keepout.is_empty:
            backing = backing.difference(hole_keepout)
        backing = backing.buffer(0)
        if not backing.is_empty:
            cleaned["bottom_copper"] = unary_union([cleaned["bottom_copper"], backing]).buffer(0)

    top_gold_area = cleaned["top_gold"].area
    bot_gold_area = cleaned["bottom_gold"].area
    top_gold_pct = top_gold_area / max(board_area, 1e-6) * 100.0
    bot_gold_pct = bot_gold_area / max(board_area, 1e-6) * 100.0
    total_gold_pct = top_gold_pct + bot_gold_pct

    stats = {
        "board_area_mm2": round(board_area, 2),
        "top_gold_area_mm2": round(top_gold_area, 2),
        "bottom_gold_area_mm2": round(bot_gold_area, 2),
        "top_gold_pct": round(top_gold_pct, 2),
        "bottom_gold_pct": round(bot_gold_pct, 2),
        "total_gold_pct": round(total_gold_pct, 2),
        "original_gold_pct": round(original_gold_pct, 2),
        "budget_auto_trimmed": budget_adjusted,
        "target_gold_pct": round(target_gold_pct, 2),
    }
    return cleaned, stats


# ---------------------------------------------------------------------------
# Image-to-Craft Pipeline (Perceptual Lab K-Means + Smooth Enamel Vectorizer)
# ---------------------------------------------------------------------------

_PALETTE_KEY_MAP = {
    "mask": "mask",
    "mask_dark": "mask",
    "soldermask": "mask",
    "copper": "copper",
    "copper_light": "copper",
    "masked_copper": "copper",
    "gold": "gold",
    "enig": "gold",
    "silk": "silk",
    "silkscreen": "silk",
    "bare": "bare",
    "bare_fr4": "bare",
    "fr4": "bare",
}


def _rgb_to_lab(rgb_u8: np.ndarray) -> np.ndarray:
    """Convert uint8 RGB image/array (..., 3) to standard float32 CIE Lab (L in 0..100, a/b in -127..127)."""
    arr = np.asarray(rgb_u8, dtype=np.float32) / 255.0
    orig_shape = arr.shape
    flat = arr.reshape(-1, 1, 3)
    lab = cv2.cvtColor(flat, cv2.COLOR_RGB2LAB)
    return lab.reshape(orig_shape)


def _parse_rgb_swatch(val: Any) -> list[int]:
    """Parse '#RRGGBB' hex string or [R, G, B] list into [R, G, B] ints."""
    if isinstance(val, str):
        s = val.strip().lstrip("#")
        if len(s) == 6:
            return [int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)]
        raise ValueError(f"Invalid hex color swatch: {val!r}")
    if isinstance(val, (list, tuple)) and len(val) == 3:
        return [int(max(0, min(255, round(float(c))))) for c in val]
    raise ValueError(f"Unsupported color swatch format: {val!r}")


def _load_palette_json(palette_path: str | Path) -> dict[str, list[list[int]]]:
    """Load an optional craft palette JSON mapping layer names to one or more RGB/hex swatches."""
    raw = json.loads(Path(palette_path).read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "palette" in raw and isinstance(raw["palette"], dict):
        raw = raw["palette"]
    if not isinstance(raw, dict):
        raise ValueError(f"Palette JSON must be an object: {palette_path}")

    swatches: dict[str, list[list[int]]] = {k: [] for k in ("mask", "copper", "gold", "silk", "bare")}
    for k, v in raw.items():
        lk = _PALETTE_KEY_MAP.get(str(k).strip().lower())
        if lk is None or v is None:
            continue
        if isinstance(v, str) or (isinstance(v, list) and len(v) == 3 and all(isinstance(x, (int, float)) for x in v)):
            swatches[lk].append(_parse_rgb_swatch(v))
        elif isinstance(v, list):
            for item in v:
                swatches[lk].append(_parse_rgb_swatch(item))
        else:
            raise ValueError(f"Invalid swatch value for key {k!r}: {v!r}")
    if not any(swatches.values()):
        raise ValueError(f"Palette JSON contains no recognized craft layers: {palette_path}")
    return swatches


def _chaikin_smooth_ring(
    coords: list[tuple[float, float]],
    iterations: int = 2,
    sharp_angle_deg: float = 100.0,
) -> list[tuple[float, float]]:
    """Corner-preserving Chaikin smoothing: keeps genuine sharp tips crisp while smoothing pixel staircases."""
    pts = list(coords)
    if len(pts) >= 2 and pts[0] == pts[-1]:
        pts = pts[:-1]
    if len(pts) < 4 or iterations <= 0:
        return pts

    cos_thresh = math.cos(math.radians(sharp_angle_deg))
    for _ in range(iterations):
        n = len(pts)
        if n < 4 or n > 2400:
            break
        nxt: list[tuple[float, float]] = []
        for i in range(n):
            p_prev = pts[(i - 1) % n]
            p_curr = pts[i]
            p_next = pts[(i + 1) % n]
            v1x, v1y = p_prev[0] - p_curr[0], p_prev[1] - p_curr[1]
            v2x, v2y = p_next[0] - p_curr[0], p_next[1] - p_curr[1]
            l1 = math.hypot(v1x, v1y)
            l2 = math.hypot(v2x, v2y)
            if l1 < 1e-6 or l2 < 1e-6:
                continue
            cos_ang = (v1x * v2x + v1y * v2y) / (l1 * l2)
            # Keep true geometric corners (long edges + sharp angle); smooth pixel steps & arcs
            if cos_ang > cos_thresh and l1 > 0.28 and l2 > 0.28:
                nxt.append(p_curr)
            else:
                nxt.append((0.75 * p_curr[0] + 0.25 * p_prev[0], 0.75 * p_curr[1] + 0.25 * p_prev[1]))
                nxt.append((0.75 * p_curr[0] + 0.25 * p_next[0], 0.75 * p_curr[1] + 0.25 * p_next[1]))
        if len(nxt) < 3:
            break
        pts = nxt
    return pts


def _smooth_polygon(
    poly: Polygon,
    iterations: int = 2,
    sharp_angle_deg: float = 100.0,
    pre_simplify_mm: float = 0.06,
    post_simplify_mm: float = 0.035,
) -> Polygon:
    """Apply gentle Douglas-Peucker + corner-preserving Chaikin smoothing to a Shapely Polygon."""
    if poly.is_empty:
        return poly
    base = poly.simplify(pre_simplify_mm, preserve_topology=True) if pre_simplify_mm > 0 else poly
    if base.is_empty or not isinstance(base, Polygon):
        base = poly
    ext = _chaikin_smooth_ring(list(base.exterior.coords), iterations=iterations, sharp_angle_deg=sharp_angle_deg)
    if len(ext) < 3:
        return poly
    holes = []
    for ring in base.interiors:
        h_pts = _chaikin_smooth_ring(list(ring.coords), iterations=iterations, sharp_angle_deg=sharp_angle_deg)
        if len(h_pts) >= 3:
            holes.append(h_pts)
    try:
        out = Polygon(ext, holes).buffer(0)
        if out.is_empty:
            return poly
        if post_simplify_mm > 0:
            sp = out.simplify(post_simplify_mm, preserve_topology=True).buffer(0)
            if not sp.is_empty:
                out = sp
        return out
    except Exception:
        return poly


def _mask_to_shapely(
    mask_u8: np.ndarray,
    scale_mm_per_px: float,
    img_h: int,
    min_px_area: float = 12.0,
    min_area_mm2: float = 0.05,
    smooth_iters: int = 2,
    pre_simplify_mm: float = 0.06,
):
    """Vectorize a binary uint8 mask (255 = foreground) into silky-smooth valid Shapely geometry (Y-up mm)."""
    contours, hierarchy = cv2.findContours(mask_u8, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if not contours or hierarchy is None:
        return Polygon()

    hier = hierarchy[0]
    polys = []
    for i, cnt in enumerate(contours):
        if hier[i][3] != -1:
            continue  # child hole, handled under its parent
        if cv2.contourArea(cnt) < min_px_area:
            continue
        ext = [(float(pt[0][0]) * scale_mm_per_px, float(img_h - pt[0][1]) * scale_mm_per_px) for pt in cnt]
        if len(ext) < 3:
            continue
        holes = []
        child = hier[i][2]
        while child != -1:
            c_cnt = contours[child]
            if cv2.contourArea(c_cnt) >= min_px_area * 0.5 and len(c_cnt) >= 3:
                holes.append([(float(pt[0][0]) * scale_mm_per_px, float(img_h - pt[0][1]) * scale_mm_per_px) for pt in c_cnt])
            child = hier[child][0]
        try:
            p = Polygon(ext, holes).buffer(0)
            if p.is_empty or p.area <= min_area_mm2:
                continue
            if smooth_iters > 0:
                if isinstance(p, Polygon):
                    p = _smooth_polygon(p, iterations=smooth_iters, pre_simplify_mm=pre_simplify_mm)
                else:
                    p = unary_union([
                        _smooth_polygon(sp, iterations=smooth_iters, pre_simplify_mm=pre_simplify_mm)
                        for sp in _extract_polygons(p)
                    ]).buffer(0)
            if not p.is_empty and p.area > min_area_mm2:
                polys.append(p)
        except Exception:
            pass
    return unary_union(polys).buffer(0) if polys else Polygon()


def _drop_tiny_components(mask_u8: np.ndarray, min_px: int = 5) -> np.ndarray:
    """Remove isolated speckle components smaller than `min_px` pixels without eroding thin lines."""
    if min_px <= 1:
        return mask_u8
    n_labels, labels, stats, _ = cv2.connectedComponentsWithStats((mask_u8 > 127).astype(np.uint8), connectivity=8)
    if n_labels <= 1:
        return mask_u8
    keep = np.zeros(n_labels, dtype=np.uint8)
    for lbl in range(1, n_labels):
        if stats[lbl, cv2.CC_STAT_AREA] >= min_px:
            keep[lbl] = 255
    return keep[labels]


def _quantize_image_to_craft_masks(
    rgb_smooth: np.ndarray,
    inside: np.ndarray,
    soldermask: str,
    finish: str,
    palette_json: str | Path | None = None,
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    """
    Perceptual CIE Lab palette matcher:
    - If `palette_json` is supplied, matches pixels in CIE Lab to explicit RGB/hex swatches.
    - Otherwise runs deterministic CIE Lab K-Means++ clustering and matches cluster centroids
      against physical PCB craft materials (mask_dark, copper_light, gold, silk, optional bare_fr4).
    """
    h, w, _ = rgb_smooth.shape
    lab_img = _rgb_to_lab(rgb_smooth)
    fg_lab = lab_img[inside]
    n_fg = int(len(fg_lab))
    if n_fg == 0:
        empty = {k: np.zeros((h, w), dtype=np.uint8) for k in ("mask", "copper", "gold", "silk", "bare")}
        return empty, {"mode": "empty", "layer_area_pct": {}, "matched_clusters": []}

    layer_names = ("mask", "copper", "gold", "silk", "bare")
    masks = {k: np.zeros((h, w), dtype=np.uint8) for k in layer_names}
    matched_clusters: list[dict[str, Any]] = []

    if palette_json is not None:
        swatches = _load_palette_json(palette_json)
        swatch_layers: list[str] = []
        swatch_rgbs: list[list[int]] = []
        for lname in layer_names:
            for rgb in swatches[lname]:
                swatch_layers.append(lname)
                swatch_rgbs.append(rgb)
        swatch_lab = _rgb_to_lab(np.array(swatch_rgbs, dtype=np.uint8))  # (M, 3)

        # Compute CIE Lab Euclidean distance from every foreground pixel to every palette swatch
        diff = fg_lab[:, None, :] - swatch_lab[None, :, :]
        dists = np.linalg.norm(diff, axis=2)
        nearest_idx = np.argmin(dists, axis=1)

        fg_ys, fg_xs = np.where(inside)
        for sw_i, (lname, rgb) in enumerate(zip(swatch_layers, swatch_rgbs)):
            sel = nearest_idx == sw_i
            cnt = int(np.count_nonzero(sel))
            if cnt > 0:
                masks[lname][fg_ys[sel], fg_xs[sel]] = 255
                matched_clusters.append({
                    "layer": lname,
                    "rgb": rgb,
                    "pct": round(cnt / n_fg * 100.0, 2),
                })
        mode_tag = "explicit_palette"
        kmeans_k = 0
    else:
        # Deterministic CIE Lab K-Means++ clustering on foreground pixels
        rng = np.random.default_rng(42)
        sample_n = min(50000, n_fg)
        sample_idx = rng.choice(n_fg, size=sample_n, replace=False) if n_fg > sample_n else np.arange(n_fg)
        sample_lab = fg_lab[sample_idx].astype(np.float32)

        kmeans_k = min(12, max(4, int(np.sqrt(sample_n / 60))))
        criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 35, 0.15)
        cv2.setRNGSeed(42)
        _, _, centers = cv2.kmeans(sample_lab, kmeans_k, None, criteria, 3, cv2.KMEANS_PP_CENTERS)

        # Assign every foreground pixel to its nearest Lab cluster centroid
        dists_c = np.linalg.norm(fg_lab[:, None, :] - centers[None, :, :], axis=2)
        pix_cluster = np.argmin(dists_c, axis=1)
        cluster_counts = np.bincount(pix_cluster, minlength=kmeans_k)

        # Craft reference swatches in CIE Lab
        sm_preset = SOLDERMASK_PRESETS[soldermask]
        silk_is_white = sm_preset["silk_default"] == "white"
        mask_ref_lab = _rgb_to_lab(np.array(sm_preset["base_rgb"], dtype=np.uint8))
        copper_ref_lab = _rgb_to_lab(np.array(sm_preset["copper_rgb"], dtype=np.uint8))
        gold_refs_lab = _rgb_to_lab(np.array(
            [[238, 189, 68], [218, 168, 52], [242, 208, 108]] if finish == "ENIG"
            else [[210, 216, 222], [186, 194, 202]],
            dtype=np.uint8,
        ))
        bare_refs_lab = _rgb_to_lab(np.array(
            [[198, 154, 90], [164, 118, 64], [132, 88, 44]],
            dtype=np.uint8,
        ))

        cluster_layer: dict[int, str] = {}
        remaining_ids: list[int] = []
        cluster_meta: dict[int, dict[str, Any]] = {}

        for cid in range(kmeans_k):
            cnt = int(cluster_counts[cid])
            if cnt == 0:
                continue
            lab_c = centers[cid]
            rgb_f = cv2.cvtColor(lab_c.reshape(1, 1, 3).astype(np.float32), cv2.COLOR_LAB2RGB).reshape(3) * 255.0
            rgb_u8 = np.clip(np.round(rgb_f), 0, 255).astype(np.uint8)
            hsv_c = cv2.cvtColor(rgb_u8.reshape(1, 1, 3), cv2.COLOR_RGB2HSV).reshape(3)
            h_deg = float(hsv_c[0]) * 2.0
            s_val = float(hsv_c[1]) / 255.0
            L_val, a_val, b_val = float(lab_c[0]), float(lab_c[1]), float(lab_c[2])
            chroma = math.hypot(a_val, b_val)

            d_mask = float(np.linalg.norm(lab_c - mask_ref_lab))
            d_copper = float(np.linalg.norm(lab_c - copper_ref_lab))
            d_gold = float(np.min(np.linalg.norm(gold_refs_lab - lab_c[None, :], axis=1)))
            d_bare = float(np.min(np.linalg.norm(bare_refs_lab - lab_c[None, :], axis=1)))

            cluster_meta[cid] = {
                "rgb": rgb_u8.tolist(),
                "L": L_val,
                "a": a_val,
                "b": b_val,
                "C": chroma,
                "H": h_deg,
                "S": s_val,
                "cnt": cnt,
                "d_mask": d_mask,
                "d_copper": d_copper,
                "d_gold": d_gold,
                "d_bare": d_bare,
            }

            # 1. Silkscreen: bright neutral white (or dark neutral black on white soldermask)
            if silk_is_white and L_val >= 80.0 and chroma <= 20.0:
                cluster_layer[cid] = "silk"
                continue
            if (not silk_is_white) and L_val <= 22.0 and chroma <= 16.0:
                cluster_layer[cid] = "silk"
                continue

            # 2. Bare FR4 warm tan / wood substrate (e.g. wooden tree trunk / pot)
            if (
                soldermask not in ("red", "pink")
                and 16.0 <= h_deg <= 41.0
                and 32.0 <= L_val <= 74.0
                and a_val >= 4.0
                and 18.0 <= b_val <= 46.0
                and d_bare <= 22.0
                and d_bare < d_gold
                and d_bare < min(d_mask, d_copper)
            ):
                cluster_layer[cid] = "bare"
                continue

            # 3. Exposed ENIG 24K Gold (or HASL bright warm/metallic accents)
            if finish == "ENIG":
                is_warm_gold = (
                    (34.0 <= h_deg <= 64.0 and L_val >= 58.0 and b_val >= 40.0 and chroma >= 40.0)
                    or (d_gold <= 22.0 and L_val >= 56.0 and b_val >= 32.0 and d_gold < d_bare)
                )
                if is_warm_gold:
                    cluster_layer[cid] = "gold"
                    continue
            else:
                if d_gold <= 18.0 and chroma <= 18.0 and 60.0 <= L_val < 86.0:
                    cluster_layer[cid] = "gold"
                    continue

            remaining_ids.append(cid)

        # Fallback if artwork has no warm yellow tones: promote brightest chromatic non-silk cluster to gold
        gold_px = sum(cluster_meta[c]["cnt"] for c, lyr in cluster_layer.items() if lyr == "gold")
        if gold_px < n_fg * 0.015 and remaining_ids:
            # Pick brightest cluster among remaining with meaningful contrast
            rem_sorted = sorted(remaining_ids, key=lambda c: cluster_meta[c]["L"], reverse=True)
            if len(rem_sorted) >= 2:
                best_g = rem_sorted[0]
                cluster_layer[best_g] = "gold"
                remaining_ids.remove(best_g)

        # 4. Split remaining tonal clusters into dark soldermask (`mask`) vs brighter masked copper (`copper`)
        if remaining_ids:
            if len(remaining_ids) == 1:
                cid = remaining_ids[0]
                cluster_layer[cid] = "mask" if cluster_meta[cid]["d_mask"] <= cluster_meta[cid]["d_copper"] else "copper"
            else:
                # Find dominant dark & bright L* anchors (weighted by cluster presence >= 2% if available)
                major_rem = [c for c in remaining_ids if cluster_meta[c]["cnt"] >= n_fg * 0.02] or remaining_ids
                l_vals = [cluster_meta[c]["L"] for c in major_rem]
                l_min, l_max = min(l_vals), max(l_vals)
                l_split = 0.5 * (l_min + l_max)
                copper_is_brighter = float(copper_ref_lab[0]) >= float(mask_ref_lab[0])

                for cid in remaining_ids:
                    meta = cluster_meta[cid]
                    if l_max - l_min >= 8.0:
                        is_copper = (meta["L"] >= l_split) if copper_is_brighter else (meta["L"] <= l_split)
                    else:
                        is_copper = meta["d_copper"] < meta["d_mask"]
                    cluster_layer[cid] = "copper" if is_copper else "mask"

        fg_ys, fg_xs = np.where(inside)
        for cid, meta in sorted(cluster_meta.items(), key=lambda kv: -kv[1]["cnt"]):
            lname = cluster_layer[cid]
            sel = pix_cluster == cid
            masks[lname][fg_ys[sel], fg_xs[sel]] = 255
            matched_clusters.append({
                "layer": lname,
                "rgb": meta["rgb"],
                "pct": round(meta["cnt"] / n_fg * 100.0, 2),
            })
        mode_tag = "auto_lab_kmeans"

    layer_pct = {
        "mask_dark": round(float(np.count_nonzero(masks["mask"])) / n_fg * 100.0, 2),
        "copper_light": round(float(np.count_nonzero(masks["copper"])) / n_fg * 100.0, 2),
        "gold": round(float(np.count_nonzero(masks["gold"])) / n_fg * 100.0, 2),
        "silk": round(float(np.count_nonzero(masks["silk"])) / n_fg * 100.0, 2),
        "bare_fr4": round(float(np.count_nonzero(masks["bare"])) / n_fg * 100.0, 2),
    }
    palette_report = {
        "mode": mode_tag,
        "kmeans_k": kmeans_k,
        "layer_area_pct": layer_pct,
        "matched_clusters": matched_clusters,
    }
    return masks, palette_report


def _extract_watercolor_lineart_and_calligraphy(
    rgb_work: np.ndarray,
    inside: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Extract two detail masks from shaded/watercolor illustrations:
      1. `dark_valleys`: fine dark ink outlines, petal creases, bow folds & wing veins
         via multi-scale morphological black-hat (carved into `mask_dark`).
      2. `bright_strokes`: crisp light calligraphy/ink strokes on dark cards
         via morphological white top-hat (rescued into `silk`).
    """
    gray = cv2.cvtColor(rgb_work, cv2.COLOR_RGB2GRAY)
    lab = _rgb_to_lab(rgb_work)
    chroma = np.hypot(lab[:, :, 1], lab[:, :, 2])

    # 1. Multi-scale Black-Hat for dark petal creases, bow folds, leaf & wing veins
    k7 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    k13 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (13, 13))
    bh7 = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, k7)
    bh13 = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, k13)

    # Only carve genuine darker creases/lines (protect pure bright highlights >= 218 & skip subtle paper grain)
    dark_valleys = (
        inside
        & (gray < 216)
        & (((bh7 >= 25) & (gray < 208)) | ((bh13 >= 35) & (gray < 192)))
    ).astype(np.uint8) * 255
    # Avoid carving the outermost 3px silhouette rim
    k_rim = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    fg_u8 = (inside.astype(np.uint8)) * 255
    dark_valleys = cv2.bitwise_and(dark_valleys, cv2.erode(fg_u8, k_rim))
    dark_valleys = _drop_tiny_components(dark_valleys, min_px=14)

    # 2. Morphological White Top-Hat to rescue fine white calligraphy strokes on dark cards
    k11 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    opened = cv2.morphologyEx(gray, cv2.MORPH_OPEN, k11)
    tophat = cv2.subtract(gray, opened)
    bright_strokes = (
        inside
        & (opened < 95)
        & (tophat >= 40)
        & (gray >= 92)
        & (chroma <= 24.0)
    ).astype(np.uint8) * 255
    bright_strokes = _drop_tiny_components(bright_strokes, min_px=3)

    return dark_valleys, bright_strokes


def build_from_image(
    image_path: str | Path,
    project_name: str,
    width_mm: float = 65.0,
    soldermask: str = "matte_black",
    finish: str = "ENIG",
    target_gold_pct: float = 18.0,
    add_hole: bool = False,
    hole_diameter_mm: float = 2.5,
    hole_pos: str = "top",
    back_mode: str = "mirror_outline",
    palette_json: str | Path | None = None,
    preserve_lineart: bool = False,
    max_height_mm: float | None = None,
) -> dict[str, Any]:
    """Convert a raster artwork (PNG/JPG) into a high-craft canonical board_ir dict."""
    im = Image.open(image_path).convert("RGBA")
    arr = np.array(im)

    # 1. Extract foreground silhouette mask (border flood-fill prevents punching interior white snow/stars)
    alpha = arr[:, :, 3]
    if np.min(alpha) < 240:
        fg = (alpha > 128).astype(np.uint8) * 255
    else:
        rgb_raw = arr[:, :, :3]
        border_px = np.concatenate(
            [rgb_raw[0, :], rgb_raw[-1, :], rgb_raw[:, 0], rgb_raw[:, -1]],
            axis=0,
        )
        bg_rgb = np.median(border_px, axis=0).astype(np.uint8)
        bg_lab = _rgb_to_lab(bg_rgb)
        img_lab = _rgb_to_lab(rgb_raw)
        delta_e = np.linalg.norm(img_lab - bg_lab[None, None, :], axis=2)
        rgb_dist = np.linalg.norm(rgb_raw.astype(np.float32) - bg_rgb.astype(np.float32), axis=2)
        bg_cand = ((delta_e < 8.5) & (rgb_dist < 16.0)).astype(np.uint8)
        n_cc, cc_labels = cv2.connectedComponents(bg_cand, connectivity=4)
        border_labels = np.unique(
            np.concatenate([cc_labels[0, :], cc_labels[-1, :], cc_labels[:, 0], cc_labels[:, -1]])
        )
        border_labels = border_labels[border_labels > 0]
        true_bg = np.isin(cc_labels, border_labels)
        fg = (~true_bg).astype(np.uint8) * 255

    # Drop isolated background border specks BEFORE tight cropping so full work_w focuses on the artwork
    fg = _drop_tiny_components(fg, min_px=25)

    # Crop tightly around foreground with generous padding for smooth outline bezel
    ys, xs = np.where(fg > 0)
    if len(xs) == 0:
        raise ValueError(f"Image has no visible foreground pixels: {image_path}")
    pad = 24
    x0, x1 = max(0, int(xs.min()) - pad), min(arr.shape[1], int(xs.max()) + pad)
    y0, y1 = max(0, int(ys.min()) - pad), min(arr.shape[0], int(ys.max()) + pad)
    arr = arr[y0:y1, x0:x1]
    fg = fg[y0:y1, x0:x1]

    # 2. High-res working canvas (~960px wide) + edge-preserving smoothing before quantization
    h_raw, w_raw = fg.shape
    work_w = 960
    work_h = max(64, int(round(h_raw * work_w / w_raw)))
    interp_img = cv2.INTER_AREA if w_raw >= work_w else cv2.INTER_CUBIC
    arr = cv2.resize(arr, (work_w, work_h), interpolation=interp_img)
    fg = cv2.resize(fg, (work_w, work_h), interpolation=cv2.INTER_NEAREST)

    # Clean tiny stray speckles in foreground mask while preserving hanging baubles
    fg = _drop_tiny_components(fg, min_px=25)
    k_close_fg = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, k_close_fg)
    # Fill interior holes so all interior artwork pixels (e.g. white snow) stay inside foreground
    fg_contours, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    fg_filled = np.zeros_like(fg)
    cv2.drawContours(fg_filled, fg_contours, -1, 255, thickness=cv2.FILLED)
    fg = fg_filled

    # Bilateral edge-preserving filter + light 3x3 median removes anti-aliased noise while keeping crisp enamel edges
    rgb_work = arr[:, :, :3]
    bgr = cv2.cvtColor(rgb_work, cv2.COLOR_RGB2BGR)
    if preserve_lineart:
        # Lighter smoothing on watercolor/hand-painted art so fine calligraphy & thin gold trim stay sharp
        bgr_smooth = cv2.bilateralFilter(bgr, d=5, sigmaColor=22, sigmaSpace=22)
    else:
        bgr_smooth = cv2.bilateralFilter(bgr, d=7, sigmaColor=28, sigmaSpace=28)
        bgr_smooth = cv2.medianBlur(bgr_smooth, 3)
    rgb_smooth = cv2.cvtColor(bgr_smooth, cv2.COLOR_BGR2RGB)

    inside = fg > 128

    # 3. Smart Perceptual Palette Matching (CIE Lab K-Means or explicit --palette-json)
    craft_masks, palette_report = _quantize_image_to_craft_masks(
        rgb_smooth=rgb_smooth,
        inside=inside,
        soldermask=soldermask,
        finish=finish,
        palette_json=palette_json,
    )

    # 3b. Optional Watercolor / Hand-Painted Line-Art & Calligraphy Preservation Pass
    bright_strokes = np.zeros_like(fg)
    if preserve_lineart:
        dark_valleys, bright_strokes = _extract_watercolor_lineart_and_calligraphy(rgb_work, inside)
        # Protect delicate gold features (stamens, paperclip, card frame) from valley carving,
        # while carving crisp dark soldermask creases into copper, silk & bare petal/leaf regions!
        carve = cv2.bitwise_and(dark_valleys, cv2.bitwise_not(craft_masks["gold"]))
        for k_carve in ("copper", "silk", "bare"):
            craft_masks[k_carve] = cv2.bitwise_and(craft_masks[k_carve], cv2.bitwise_not(carve))
        craft_masks["mask"] = cv2.bitwise_or(craft_masks["mask"], carve)

        # Rescue crisp white calligraphy strokes on dark cards directly into silkscreen!
        if np.count_nonzero(bright_strokes) > 0:
            craft_masks["silk"] = cv2.bitwise_or(craft_masks["silk"], bright_strokes)
            for k_clr in ("mask", "copper", "bare"):
                craft_masks[k_clr] = cv2.bitwise_and(craft_masks[k_clr], cv2.bitwise_not(bright_strokes))
        palette_report["preserve_lineart"] = True

    # 4. Mask cleanup (gentle elliptical smoothing for smooth curves; preserve delicate silkscreen details!)
    k3_ell = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))

    def _clean_layer_mask(m: np.ndarray, delicate: bool = False, min_px: int = 8) -> np.ndarray:
        if np.count_nonzero(m) == 0:
            return m
        if delicate:
            # Keep fine snowflake arms, calligraphy strokes, pearl dots & thin gold trim intact
            return _drop_tiny_components(m, min_px=min_px)
        out = cv2.morphologyEx(m, cv2.MORPH_OPEN, k3_ell)
        out = cv2.morphologyEx(out, cv2.MORPH_CLOSE, k3_ell)
        out = cv2.GaussianBlur(out, (3, 3), 0)
        out = (out > 127).astype(np.uint8) * 255
        return _drop_tiny_components(out, min_px=min_px)

    if preserve_lineart:
        # Smooth watercolor paper-grain noise on copper/bare while keeping delicate gold trim & calligraphy razor-sharp!
        copper_mask = _clean_layer_mask(craft_masks["copper"], delicate=False, min_px=16)
        bare_mask = _clean_layer_mask(craft_masks["bare"], delicate=False, min_px=16)
        gold_mask = _clean_layer_mask(craft_masks["gold"], delicate=True, min_px=6)
        # Clean watercolor grain from non-calligraphy silk, then re-union untouched fine calligraphy strokes!
        silk_body = _clean_layer_mask(craft_masks["silk"], delicate=False, min_px=14)
        silk_mask = cv2.bitwise_or(silk_body, bright_strokes)
    else:
        copper_mask = _clean_layer_mask(craft_masks["copper"], delicate=False, min_px=8)
        gold_mask = _clean_layer_mask(craft_masks["gold"], delicate=False, min_px=8)
        bare_mask = _clean_layer_mask(craft_masks["bare"], delicate=False, min_px=8)
        silk_mask = _clean_layer_mask(craft_masks["silk"], delicate=True, min_px=5)
    # On white soldermask (black silkscreen), strip any 1-3px dark-background anti-aliasing fringe
    # along the outermost foreground contour so white sticker borders stay spotless!
    if SOLDERMASK_PRESETS[soldermask]["silk_default"] == "black" and np.count_nonzero(silk_mask) > 0:
        k_rim = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
        inner_fg = cv2.erode(fg, k_rim)
        silk_mask = cv2.bitwise_and(silk_mask, inner_fg)
        silk_mask = _drop_tiny_components(silk_mask, min_px=5)

    # 5. Build sleek connected PCB outline (bridging nearby hanging baubles within <= 3.0 mm)
    fg_xs = np.where(fg > 0)[1]
    fg_span_px = max(1.0, float(fg_xs.max() - fg_xs.min()))
    scale_mm = float(width_mm) / fg_span_px

    raw_outline = _mask_to_shapely(
        fg, scale_mm, work_h, min_px_area=30.0, min_area_mm2=0.25, smooth_iters=2, pre_simplify_mm=0.07
    )
    outline_parts = _extract_polygons(raw_outline)
    if not outline_parts:
        raise ValueError(f"Failed to extract valid board outline from image: {image_path}")
    outline_parts.sort(key=lambda p: -p.area)
    main_outline = Polygon(outline_parts[0].exterior)

    # Bridge any nearby decorative islands (e.g. hanging baubles within <= 3.0 mm of main outline)
    for island in outline_parts[1:]:
        island_ext = Polygon(island.exterior)
        gap = main_outline.distance(island_ext)
        if gap <= 3.0:
            p1, p2 = nearest_points(main_outline, island_ext)
            bridge = LineString([p1, p2]).buffer(0.95, resolution=16, cap_style=1)
            main_outline = unary_union([main_outline, island_ext, bridge]).buffer(0)

    if isinstance(main_outline, MultiPolygon):
        main_outline = max(main_outline.geoms, key=lambda p: p.area)
    # Smooth CNC-friendly enamel bezel (+0.45 mm net margin so perimeter gold/copper trims stay inside 0.35 mm DFM edge clearance)
    outline_poly = (
        Polygon(main_outline.exterior)
        .buffer(1.05, resolution=16, join_style=1)
        .buffer(-0.60, resolution=16, join_style=1)
    )
    if isinstance(outline_poly, MultiPolygon):
        outline_poly = max(outline_poly.geoms, key=lambda p: p.area)
    outline_poly = Polygon(outline_poly.exterior).simplify(0.10, preserve_topology=True).buffer(0)

    # Rescale gently so final outline width matches requested width_mm (and respects free-tier height cap <= 99.2mm when width_mm <= 100)
    minx, miny, maxx, maxy = outline_poly.bounds
    cur_w = max(maxx - minx, 1e-6)
    cur_h = max(maxy - miny, 1e-6)
    fit_scale = float(width_mm) / cur_w
    eff_max_h = max_height_mm if max_height_mm is not None else (99.2 if width_mm <= 100.0 else None)
    if eff_max_h is not None and cur_h * fit_scale > eff_max_h:
        fit_scale = float(eff_max_h) / cur_h
    dx_pre, dy_pre = -minx, -miny

    def _fit_geom(g):
        if g is None or g.is_empty:
            return Polygon()
        g = shp_translate(g, xoff=dx_pre, yoff=dy_pre)
        if abs(fit_scale - 1.0) > 1e-3:
            g = shp_scale(g, xfact=fit_scale, yfact=fit_scale, origin=(0.0, 0.0))
        return g.buffer(0)

    outline_poly = _fit_geom(outline_poly)
    if isinstance(outline_poly, MultiPolygon):
        outline_poly = max(outline_poly.geoms, key=lambda p: p.area)
    outline_poly = Polygon(outline_poly.exterior)
    bw = round(outline_poly.bounds[2] - outline_poly.bounds[0], 2)
    bh = round(outline_poly.bounds[3] - outline_poly.bounds[1], 2)

    def _vec(mask_u8, delicate: bool = False):
        if preserve_lineart:
            g = _mask_to_shapely(
                mask_u8,
                scale_mm,
                work_h,
                min_px_area=3.0 if delicate else 6.0,
                min_area_mm2=0.018 if delicate else 0.035,
                smooth_iters=1,
                pre_simplify_mm=0.025 if delicate else 0.04,
            )
        else:
            g = _mask_to_shapely(
                mask_u8,
                scale_mm,
                work_h,
                min_px_area=5.0 if delicate else 10.0,
                min_area_mm2=0.03 if delicate else 0.05,
                smooth_iters=1 if delicate else 2,
                pre_simplify_mm=0.04 if delicate else 0.06,
            )
        return _fit_geom(g)

    top_copper = _vec(copper_mask, delicate=False)
    top_gold = _vec(gold_mask, delicate=preserve_lineart)
    top_bare = _vec(bare_mask, delicate=False)
    top_silk = _vec(silk_mask, delicate=True)

    # Optional keychain hanging ear / jewelry bail (default OFF unless --hole is requested).
    # Protrudes cleanly from the top contour so the hole NEVER punches through the artwork face!
    holes_spec = []
    if add_hole:
        r_hole = hole_diameter_mm / 2.0
        bail_r = r_hole + 2.25
        if hole_pos == "top-left":
            x_frac = 0.28
        elif hole_pos == "top-right":
            x_frac = 0.72
        else:
            x_frac = 0.50
        minx_o, miny_o, maxx_o, maxy_o = outline_poly.bounds
        bw_o = maxx_o - minx_o
        bh_o = maxy_o - miny_o

        if bh_o + bail_r * 1.45 > 99.4:
            shrink = (99.4 - bail_r * 1.45) / max(bh_o, 1e-3)
            outline_poly = shp_scale(outline_poly, xfact=shrink, yfact=shrink, origin=(0.0, 0.0))
            top_copper = shp_scale(top_copper, xfact=shrink, yfact=shrink, origin=(0.0, 0.0))
            top_gold = shp_scale(top_gold, xfact=shrink, yfact=shrink, origin=(0.0, 0.0))
            top_bare = shp_scale(top_bare, xfact=shrink, yfact=shrink, origin=(0.0, 0.0))
            top_silk = shp_scale(top_silk, xfact=shrink, yfact=shrink, origin=(0.0, 0.0))
            minx_o, miny_o, maxx_o, maxy_o = outline_poly.bounds
            bw_o = maxx_o - minx_o
            bh_o = maxy_o - miny_o

        if hole_pos == "top":
            top_band = outline_poly.intersection(
                Polygon([(minx_o, maxy_o - 9.0), (maxx_o, maxy_o - 9.0), (maxx_o, maxy_o + 1.0), (minx_o, maxy_o + 1.0)])
            )
            cx_h = float(top_band.centroid.x) if not top_band.is_empty else (minx_o + bw_o * 0.5)
        else:
            cx_h = minx_o + bw_o * x_frac

        strip = outline_poly.intersection(
            Polygon([(cx_h - 2.2, miny_o - 1.0), (cx_h + 2.2, miny_o - 1.0), (cx_h + 2.2, maxy_o + 1.0), (cx_h - 2.2, maxy_o + 1.0)])
        )
        local_top_y = float(strip.bounds[3]) if not strip.is_empty else maxy_o
        cy_h = min(local_top_y + r_hole + 0.55, 99.4 - bail_r)

        bail = Point(cx_h, cy_h).buffer(bail_r, resolution=32)
        stem = Polygon([
            (cx_h - bail_r * 0.82, max(miny_o + 1.0, local_top_y - 3.0)),
            (cx_h + bail_r * 0.82, max(miny_o + 1.0, local_top_y - 3.0)),
            (cx_h + bail_r * 0.82, cy_h),
            (cx_h - bail_r * 0.82, cy_h),
        ])
        outline_poly = (
            unary_union([outline_poly, bail, stem])
            .buffer(1.1, resolution=16, join_style=1)
            .buffer(-1.1, resolution=16, join_style=1)
        )
        if isinstance(outline_poly, MultiPolygon):
            outline_poly = max(outline_poly.geoms, key=lambda p: p.area)
        outline_poly = Polygon(outline_poly.exterior).simplify(0.08, preserve_topology=True).buffer(0)
        bw = round(outline_poly.bounds[2] - outline_poly.bounds[0], 2)
        bh = round(outline_poly.bounds[3] - outline_poly.bounds[1], 2)
        holes_spec.append({
            "cx": round(cx_h, 2),
            "cy": round(cy_h, 2),
            "diameter_mm": round(hole_diameter_mm, 2),
            "plated": False,
            "gold_ring_mm": 0.85,
        })

    # Back-side generation
    if back_mode == "full_mirror":
        bot_copper, bot_gold, bot_silk, bot_bare = top_copper, top_gold, top_silk, top_bare
    elif back_mode == "none":
        bot_copper, bot_gold, bot_silk, bot_bare = Polygon(), Polygon(), Polygon(), Polygon()
    else:
        # Clean decorative back border (light gold footprint so free ENIG budget stays ample!)
        bot_copper = outline_poly.buffer(-2.0, resolution=16, join_style=1).difference(
            outline_poly.buffer(-4.5, resolution=16, join_style=1)
        )
        bot_gold = outline_poly.buffer(-5.2, resolution=16, join_style=1).difference(
            outline_poly.buffer(-6.0, resolution=16, join_style=1)
        )
        bot_silk = Polygon()
        bot_bare = Polygon()

    return _assemble_single_board_ir(
        project_name=project_name,
        board_id="main",
        board_name=project_name,
        outline_poly=outline_poly,
        holes_spec=holes_spec,
        layer_geoms={
            "top_copper": top_copper,
            "top_gold": top_gold,
            "top_silk": top_silk,
            "top_bare": top_bare,
            "bottom_copper": bot_copper,
            "bottom_gold": bot_gold,
            "bottom_silk": bot_silk,
            "bottom_bare": bot_bare,
        },
        thickness_mm=1.6,
        soldermask=soldermask,
        finish=finish,
        silkscreen=SOLDERMASK_PRESETS[soldermask]["silk_default"],
        target_gold_pct=target_gold_pct,
        source_meta={
            "type": "image",
            "source_image": str(image_path),
            **({"palette_json": str(palette_json)} if palette_json else {}),
            **({"preserve_lineart": True} if preserve_lineart else {}),
        },
        palette_report=palette_report,
        fine_detail=preserve_lineart,
    )


# ---------------------------------------------------------------------------
# Declarative JSON Recipe Builder
# ---------------------------------------------------------------------------

def build_from_recipe(recipe_path: str | Path) -> dict[str, Any]:
    """Compile an AI-authored declarative craft_recipe.json into canonical board_ir.json."""
    rec = json.loads(Path(recipe_path).read_text(encoding="utf-8"))
    mode = rec.get("mode", "vector_json")
    mfg = rec.get("manufacturing", {})
    soldermask = mfg.get("soldermask", "matte_black")
    finish = mfg.get("finish", "ENIG")
    silk = mfg.get("silkscreen", SOLDERMASK_PRESETS[soldermask]["silk_default"])
    thickness_mm = float(mfg.get("thickness_mm", 1.6))
    target_gold_pct = float(mfg.get("target_gold_pct", 18.0))

    if mode == "image":
        src = Path(rec["source_image"])
        if not src.is_absolute():
            src = (Path(recipe_path).parent / src).resolve()
        pal_path = rec.get("palette_json")
        if pal_path is not None:
            pal_p = Path(pal_path)
            if not pal_p.is_absolute():
                pal_p = (Path(recipe_path).parent / pal_p).resolve()
            pal_path = pal_p
        return build_from_image(
            image_path=src,
            project_name=rec.get("project_name", src.stem),
            width_mm=float(rec.get("width_mm", 65.0)),
            soldermask=soldermask,
            finish=finish,
            target_gold_pct=target_gold_pct,
            add_hole=bool(rec.get("add_hole", True)),
            hole_diameter_mm=float(rec.get("hole_diameter_mm", 3.0)),
            back_mode=rec.get("back_mode", "mirror_outline"),
            palette_json=pal_path,
            preserve_lineart=bool(rec.get("preserve_lineart", False)),
            max_height_mm=rec.get("max_height_mm"),
        )

    b_spec = rec["board"]
    outline_geom = eval_shape(b_spec["outline_shape"]).buffer(0)
    if isinstance(outline_geom, MultiPolygon):
        outline_geom = max(outline_geom.geoms, key=lambda p: p.area)
    outline_poly = Polygon(outline_geom.exterior)

    # Normalize so bottom-left of outline is at (0, 0)
    minx, miny, maxx, maxy = outline_poly.bounds
    dx, dy = -minx, -miny
    outline_poly = shp_translate(outline_poly, xoff=dx, yoff=dy)

    holes_spec = []
    for h in b_spec.get("holes", []):
        nh = dict(h)
        nh["cx"] = round(float(h["cx"]) + dx, 2)
        nh["cy"] = round(float(h["cy"]) + dy, 2)
        holes_spec.append(nh)

    layer_geoms: dict[str, Any] = {}
    layers_cfg = b_spec.get("layers", {})
    for k in LAYER_KEYS:
        shapes = layers_cfg.get(k, [])
        if shapes:
            g = unary_union([eval_shape(s) for s in shapes])
            layer_geoms[k] = shp_translate(g, xoff=dx, yoff=dy)
        else:
            layer_geoms[k] = Polygon()

    return _assemble_single_board_ir(
        project_name=rec.get("project_name", "Untitled_ArtPCB"),
        board_id=b_spec.get("id", "main"),
        board_name=b_spec.get("name", rec.get("project_name", "主牌")),
        outline_poly=outline_poly,
        holes_spec=holes_spec,
        layer_geoms=layer_geoms,
        thickness_mm=thickness_mm,
        soldermask=soldermask,
        finish=finish,
        silkscreen=silk,
        target_gold_pct=target_gold_pct,
        source_meta={"type": "vector_json", "recipe": str(recipe_path)},
    )


def _assemble_single_board_ir(
    *,
    project_name: str,
    board_id: str,
    board_name: str,
    outline_poly: Polygon,
    holes_spec: list[dict[str, Any]],
    layer_geoms: dict[str, Any],
    thickness_mm: float,
    soldermask: str,
    finish: str,
    silkscreen: str,
    target_gold_pct: float,
    source_meta: dict[str, Any],
    palette_report: dict[str, Any] | None = None,
    fine_detail: bool = False,
) -> dict[str, Any]:
    cleaned, stats = enforce_dfm_and_gold_budget(
        outline_poly=outline_poly,
        holes_spec=holes_spec,
        layer_geoms=layer_geoms,
        target_gold_pct=target_gold_pct,
    )

    minx, miny, maxx, maxy = outline_poly.bounds
    bw = round(maxx - minx, 2)
    bh = round(maxy - miny, 2)

    layers_json = {
        k: geom_to_poly_dicts(
            cleaned[k],
            min_area_mm2=(0.02 if "silk" in k else (0.04 if "gold" in k else 0.06)) if fine_detail else (0.04 if "silk" in k else 0.08),
            simplify_tol=(0.02 if "silk" in k else 0.03) if fine_detail else (0.03 if "silk" in k else 0.04),
        )
        for k in LAYER_KEYS
    }
    poly_counts = {k: len(v) for k, v in layers_json.items()}
    free_limit = FINISH_PRESETS[finish]["free_gold_limit_pct"]

    metrics_obj: dict[str, Any] = {
        **stats,
        "polygon_counts": poly_counts,
        "free_size_ok": bw <= 100.0 and bh <= 100.0,
        "free_gold_ok": stats["total_gold_pct"] <= free_limit,
    }
    if palette_report is not None:
        metrics_obj["palette_report"] = palette_report

    board_obj = {
        "id": board_id,
        "name": board_name,
        "width_mm": bw,
        "height_mm": bh,
        "transform_3d": {
            "pos_mm": [0.0, 0.0, 0.0],
            "rot_deg": [0.0, 0.0, 0.0],
            "explode_vec_mm": [0.0, 0.0, 0.0],
        },
        "outline": _round_ring(outline_poly.simplify(0.06, preserve_topology=True).exterior.coords),
        "cutouts": [],  # Reserved for v2.0 3D mortise-and-tenon slots & dogbone cutouts
        "holes": [
            {
                "cx": round(float(h["cx"]), 2),
                "cy": round(float(h["cy"]), 2),
                "diameter_mm": round(float(h["diameter_mm"]), 2),
                "plated": bool(h.get("plated", False)),
            }
            for h in holes_spec
        ],
        "layers": layers_json,
        "metrics": metrics_obj,
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "project_name": project_name,
        "source": source_meta,
        "manufacturing": {
            "thickness_mm": round(thickness_mm, 2),
            "finish": finish,
            "soldermask": soldermask,
            "silkscreen": silkscreen,
            "free_gold_limit_pct": free_limit,
        },
        "assembly": {
            "mode": "single_2d",
            "hint_next_version": "v2.0 supports multi-board 3D interlocking (standee+base / cross-slot)",
        },
        "boards": [board_obj],
    }


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="PCB Craft Studio — 2D Art PCB Engine (v1.0)")
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--recipe", type=str, help="Path to declarative craft_recipe.json")
    src_group.add_argument("--image", type=str, help="Path to source PNG/JPG artwork")

    parser.add_argument("--out", type=str, required=True, help="Output path for canonical board_ir.json")
    parser.add_argument("--name", type=str, default=None, help="Project name (for --image mode)")
    parser.add_argument("--width-mm", type=float, default=65.0, help="Target board width in mm (for --image mode)")
    parser.add_argument("--soldermask", choices=list(SOLDERMASK_PRESETS.keys()), default="matte_black")
    parser.add_argument("--finish", choices=list(FINISH_PRESETS.keys()), default="ENIG")
    parser.add_argument("--target-gold-pct", type=float, default=18.0, help="Max double-sided exposed gold %% budget")
    hole_group = parser.add_mutually_exclusive_group()
    hole_group.add_argument("--no-hole", action="store_true", help="Disable hanging ear/hole in --image mode (default)")
    hole_group.add_argument("--hole", action="store_true", help="Add keychain hanging ear + NPTH hole + gold ring in --image mode")
    parser.add_argument("--hole-diameter-mm", type=float, default=2.5, help="Hanging hole diameter in mm when --hole is set (default 2.5)")
    parser.add_argument("--hole-pos", choices=["top", "top-left", "top-right"], default="top", help="Hanging ear position when --hole is set (default top)")
    parser.add_argument("--back-mode", choices=["mirror_outline", "full_mirror", "none"], default="mirror_outline")
    parser.add_argument("--palette-json", type=str, default=None, help="Optional JSON mapping craft layers to RGB/hex swatches")
    parser.add_argument("--preserve-lineart", action="store_true", help="Carve dark watercolor/ink crease valleys into soldermask & rescue fine calligraphy")
    parser.add_argument("--max-height-mm", type=float, default=None, help="Optional max board height in mm (defaults to 99.2 when width<=100)")
    args = parser.parse_args()

    if args.recipe:
        ir = build_from_recipe(args.recipe)
    else:
        p = Path(args.image)
        ir = build_from_image(
            image_path=p,
            project_name=args.name or p.stem,
            width_mm=args.width_mm,
            soldermask=args.soldermask,
            finish=args.finish,
            target_gold_pct=args.target_gold_pct,
            add_hole=bool(args.hole),
            hole_diameter_mm=args.hole_diameter_mm,
            hole_pos=args.hole_pos,
            back_mode=args.back_mode,
            palette_json=args.palette_json,
            preserve_lineart=args.preserve_lineart,
            max_height_mm=args.max_height_mm,
        )

    out_path = save_board_ir(ir, args.out)
    b = ir["boards"][0]
    m = b["metrics"]
    print(f"[PCB Craft Engine] Built canonical IR -> {out_path}")
    print(f"  Board size:  {b['width_mm']} x {b['height_mm']} mm (<=100mm free: {'YES' if m['free_size_ok'] else 'NO'})")
    print(f"  ENIG Gold:   Top {m['top_gold_pct']}% + Bottom {m['bottom_gold_pct']}% = {m['total_gold_pct']}% (<=20% free: {'YES' if m['free_gold_ok'] else 'NO'})")
    if m["budget_auto_trimmed"]:
        print(f"  Auto-Budget: Trimmed exposed gold from {m['original_gold_pct']}% -> {m['total_gold_pct']}%")
    if "palette_report" in m:
        pr = m["palette_report"]
        print(f"  Palette ({pr['mode']}): {pr['layer_area_pct']}")
    print(f"  Polygons:    {m['polygon_counts']}")


if __name__ == "__main__":
    main()
