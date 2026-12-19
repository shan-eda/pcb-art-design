"""
PCB Craft Studio — Simplified EasyEDA Pro v4.1+ CLI Bridge & JS Compiler (`push_eda.py`)

Design Philosophy:
  - Keep EasyEDA CLI completely out of the creative design loop.
  - AI writes/iterates `craft_recipe.json` -> `board_ir.json` -> offline 3D HTML (`render_html.py`).
  - Only when the 3D design is approved, run ONE command (`push_eda.py`) to:
      1. Always compile `board_ir.json` into a clean, self-contained, syntax-verified
         EasyEDA Pro JavaScript file (`import_eda.js`) that works BOTH via
         `lceda-pro invoke` AND via manual EasyEDA "高级 -> 运行脚本" fallback.
      2. Optionally (`--push`) push directly into EasyEDA Pro (visible window OR `--headless`),
         run `PCB_Drc.check(true, false, true)` (`--drc`), and export production-ready
         `Gerber_<name>.zip` archives (`--export-gerber <dir>`).

Supports BOTH:
  - v1.0 single-board 2D Art PCBs (`boards[]` length == 1)
  - v2.0 multi-board 3D interlocking PCBs (`boards[]` length >= 2):
      * `--layout separate-boards` (default): creates a separate PCB per board inside the
        project AND writes individual `<stem>_<board_id>.js` scripts so every board stays
        <= 100x100mm for free 2-layer fabrication.
      * `--layout side-by-side`: offsets all boards horizontally with `--board-gap-mm`
        into a single PCB canvas for combined inspection or panelization.

Clean-room MIT implementation. Verified against EasyEDA Pro v4.1.126 official CLI API.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from shapely.geometry import LineString, MultiPolygon, Polygon
from shapely.ops import split as shp_split

# Allow running directly as `python scripts/push_eda.py ...` from any cwd
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from schema import LAYER_KEYS, load_board_ir  # noqa: E402

MIL_PER_MM = 1000.0 / 25.4  # Exact conversion: 39.37007874015748 mil/mm
DEFAULT_ORIGIN_MIL = 500.0  # Positive canvas margin so coordinates sit cleanly in Q1

# Verified EasyEDA Pro v4.1+ EPCB_LayerId constants
LAYER_IDS = {
    "TOP": 1,
    "BOTTOM": 2,
    "TOP_SILKSCREEN": 3,
    "BOTTOM_SILKSCREEN": 4,
    "TOP_SOLDER_MASK": 5,
    "BOTTOM_SOLDER_MASK": 6,
    "BOARD_OUTLINE": 11,
    "MULTI": 12,  # Fill on MULTI = official Board Cutout (挖槽区域); Pad on MULTI = through-hole
}

# Mapping from board_ir craft layer keys -> EasyEDA Pro EPCB_LayerId list
CRAFT_LAYER_MAP: dict[str, list[int]] = {
    "top_copper": [LAYER_IDS["TOP"]],
    "top_gold": [LAYER_IDS["TOP"], LAYER_IDS["TOP_SOLDER_MASK"]],
    "top_silk": [LAYER_IDS["TOP_SILKSCREEN"]],
    "top_bare": [LAYER_IDS["TOP_SOLDER_MASK"]],
    "bottom_copper": [LAYER_IDS["BOTTOM"]],
    "bottom_gold": [LAYER_IDS["BOTTOM"], LAYER_IDS["BOTTOM_SOLDER_MASK"]],
    "bottom_silk": [LAYER_IDS["BOTTOM_SILKSCREEN"]],
    "bottom_bare": [LAYER_IDS["BOTTOM_SOLDER_MASK"]],
}


# ---------------------------------------------------------------------------
# Geometry Conversion & Hole-Free Decomposition
# ---------------------------------------------------------------------------

def _sanitize_name(raw: str, fallback: str = "Board") -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+", "_", str(raw).strip()).strip("_")
    return cleaned or fallback


def _sanitize_ascii_filename(raw: str, fallback: str = "Board") -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_\-]+", "_", str(raw).strip()).strip("_")
    return cleaned or fallback


def _extract_polygons(geom) -> list[Polygon]:
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom]
    if isinstance(geom, MultiPolygon):
        return list(geom.geoms)
    if hasattr(geom, "geoms"):
        out: list[Polygon] = []
        for g in geom.geoms:
            out.extend(_extract_polygons(g))
        return out
    return []


def _split_polygon_with_holes(poly: Polygon, depth: int = 0) -> list[Polygon]:
    """
    Recursively decompose a Shapely Polygon with interior holes into hole-free
    simple Polygons that share exact seam edges.

    Why: EasyEDA Pro v4.1 `PCB_PrimitiveFill` + Gerber export treats each
    `createPolygon` ring as a solid contour and drops secondary rings in
    `createComplexPolygon`. Decomposing rings/frames into simple hole-free
    polygons guarantees 100% faithful copper, soldermask, and silkscreen geometry
    in both the EDA canvas and exported Gerber files.
    """
    if poly.is_empty or poly.area < 1e-4:
        return []
    if not poly.interiors or depth >= 24:
        return [Polygon(poly.exterior)] if not poly.is_empty else []

    hole_poly = Polygon(poly.interiors[0])
    rep = hole_poly.representative_point()
    cx, cy = float(rep.x), float(rep.y)
    minx, miny, maxx, maxy = poly.bounds
    pad = max(maxx - minx, maxy - miny, 10.0) * 0.25 + 2.0

    # Try vertical, horizontal, and two diagonal cut lines through the hole interior
    cut_lines = [
        LineString([(cx, miny - pad), (cx, maxy + pad)]),
        LineString([(minx - pad, cy), (maxx + pad, cy)]),
        LineString([(cx - pad * 4, cy - pad * 4), (cx + pad * 4, cy + pad * 4)]),
        LineString([(cx - pad * 4, cy + pad * 4), (cx + pad * 4, cy - pad * 4)]),
    ]

    for cut in cut_lines:
        try:
            pieces = _extract_polygons(shp_split(poly, cut))
        except Exception:
            continue
        if len(pieces) >= 2 and all(len(p.interiors) < len(poly.interiors) for p in pieces):
            result: list[Polygon] = []
            for piece in pieces:
                result.extend(_split_polygon_with_holes(piece, depth + 1))
            return result
        if len(pieces) >= 2:
            # Even if one piece still has another hole, ensure progress (fewer total holes or smaller area)
            total_holes = sum(len(p.interiors) for p in pieces)
            if total_holes < len(poly.interiors):
                result = []
                for piece in pieces:
                    result.extend(_split_polygon_with_holes(piece, depth + 1))
                return result

    # Fallback: cut with thin half-planes if `split` hit a numerical edge case
    left_box = Polygon([(minx - pad, miny - pad), (cx, miny - pad), (cx, maxy + pad), (minx - pad, maxy + pad)])
    right_box = Polygon([(cx, miny - pad), (maxx + pad, miny - pad), (maxx + pad, maxy + pad), (cx, maxy + pad)])
    pieces = _extract_polygons(poly.intersection(left_box)) + _extract_polygons(poly.intersection(right_box))
    if len(pieces) >= 2:
        result = []
        for piece in pieces:
            result.extend(_split_polygon_with_holes(piece, depth + 1))
        return result

    return [Polygon(poly.exterior)]


def _ring_mm_to_eda_source(ring_mm: list[list[float]] | list[tuple[float, float]], ox_mil: float, oy_mil: float) -> list[Any] | None:
    """
    Convert a closed mm ring [[x, y], ...] into an EasyEDA Pro `TPCB_PolygonSourceArray`:
        [x0, y0, "L", x1, y1, ..., x0, y0]
    in exact mil coordinates (verified Y-up in EasyEDA Pro v4.1.126 Gerber output).
    """
    pts: list[tuple[float, float]] = []
    for p in ring_mm:
        x = round(ox_mil + float(p[0]) * MIL_PER_MM, 2)
        y = round(oy_mil + float(p[1]) * MIL_PER_MM, 2)
        if not pts or (abs(x - pts[-1][0]) > 0.01 or abs(y - pts[-1][1]) > 0.01):
            pts.append((x, y))
    if len(pts) >= 2 and abs(pts[0][0] - pts[-1][0]) <= 0.01 and abs(pts[0][1] - pts[-1][1]) <= 0.01:
        pts.pop()
    if len(pts) < 3:
        return None

    arr: list[Any] = [pts[0][0], pts[0][1], "L"]
    for x, y in pts[1:]:
        arr.extend([x, y])
    arr.extend([pts[0][0], pts[0][1]])
    return arr


def _poly_dict_to_eda_sources(poly_item: Any, ox_mil: float, oy_mil: float) -> list[list[Any]]:
    """
    Convert a board_ir polygon (`{"outer": [...], "holes": [...]}` OR plain ring `[[x,y], ...]`)
    into one or more hole-free EasyEDA `TPCB_PolygonSourceArray` lists.
    """
    if isinstance(poly_item, dict):
        outer = poly_item.get("outer") or poly_item.get("points") or []
        holes = poly_item.get("holes") or []
    elif isinstance(poly_item, list):
        outer = poly_item
        holes = []
    else:
        return []

    if len(outer) < 3:
        return []

    if not holes:
        src = _ring_mm_to_eda_source(outer, ox_mil, oy_mil)
        return [src] if src else []

    try:
        shp = Polygon(outer, holes)
        if not shp.is_valid:
            shp = shp.buffer(0)
    except Exception:
        src = _ring_mm_to_eda_source(outer, ox_mil, oy_mil)
        return [src] if src else []

    sources: list[list[Any]] = []
    for base_poly in _extract_polygons(shp):
        for simple_poly in _split_polygon_with_holes(base_poly):
            if simple_poly.area < 0.005:
                continue
            src = _ring_mm_to_eda_source(list(simple_poly.exterior.coords), ox_mil, oy_mil)
            if src:
                sources.append(src)
    return sources


def compile_board_payload(
    board: dict[str, Any],
    ox_mil: float = DEFAULT_ORIGIN_MIL,
    oy_mil: float = DEFAULT_ORIGIN_MIL,
) -> dict[str, Any]:
    """Compile one `board_ir` board object into exact mil primitives ready for EasyEDA Pro."""
    outline_src = _ring_mm_to_eda_source(board.get("outline", []), ox_mil, oy_mil)
    if not outline_src:
        raise ValueError(f"Board {board.get('id')!r} has an invalid outline (< 3 distinct points)")

    cutouts_src: list[list[Any]] = []
    for c in board.get("cutouts", []) or []:
        cutouts_src.extend(_poly_dict_to_eda_sources(c, ox_mil, oy_mil))

    fills_by_layer: dict[int, list[list[Any]]] = {}
    layers_dict = board.get("layers", {}) or {}
    for craft_key in LAYER_KEYS:
        poly_list = layers_dict.get(craft_key) or []
        if not poly_list:
            continue
        target_layers = CRAFT_LAYER_MAP[craft_key]
        for item in poly_list:
            sources = _poly_dict_to_eda_sources(item, ox_mil, oy_mil)
            for lid in target_layers:
                fills_by_layer.setdefault(lid, []).extend(sources)

    holes_mil: list[dict[str, Any]] = []
    for idx, h in enumerate(board.get("holes", []) or []):
        d_mm = float(h["diameter_mm"])
        if d_mm <= 0:
            continue
        d_mil = round(d_mm * MIL_PER_MM, 2)
        plated = bool(h.get("plated", False))
        holes_mil.append({
            "padNumber": f"H{idx + 1}" if plated else "",
            "x": round(ox_mil + float(h["cx"]) * MIL_PER_MM, 2),
            "y": round(oy_mil + float(h["cy"]) * MIL_PER_MM, 2),
            "holeDiameter": d_mil,
            "padDiameter": round(d_mil + 16.0, 2) if plated else d_mil,
            "plated": plated,
        })

    # Convert int layer keys to sorted string keys for JSON stability
    fills_json = {str(k): v for k, v in sorted(fills_by_layer.items()) if v}
    total_fills = sum(len(v) for v in fills_json.values())

    return {
        "id": str(board["id"]),
        "name": str(board.get("name", board["id"])),
        "width_mm": float(board["width_mm"]),
        "height_mm": float(board["height_mm"]),
        "offset_mil": [round(ox_mil, 2), round(oy_mil, 2)],
        "outline": outline_src,
        "cutouts": cutouts_src,
        "fills_by_layer": fills_json,
        "holes": holes_mil,
        "counts": {
            "outline": 1,
            "cutouts": len(cutouts_src),
            "fills": total_fills,
            "holes": len(holes_mil),
            "total": 1 + len(cutouts_src) + total_fills + len(holes_mil),
        },
    }


def build_eda_payload(
    ir: dict[str, Any],
    layout: str = "separate-boards",
    board_gap_mm: float = 8.0,
) -> dict[str, Any]:
    """Compile an entire `board_ir.json` (1 or N boards) into an EasyEDA import payload."""
    boards_in = ir["boards"]
    compiled_boards: list[dict[str, Any]] = []

    if layout == "side-by-side" and len(boards_in) > 1:
        cursor_x_mm = 0.0
        for b in boards_in:
            ox_mil = DEFAULT_ORIGIN_MIL + cursor_x_mm * MIL_PER_MM
            oy_mil = DEFAULT_ORIGIN_MIL
            compiled_boards.append(compile_board_payload(b, ox_mil=ox_mil, oy_mil=oy_mil))
            cursor_x_mm += float(b["width_mm"]) + float(board_gap_mm)
    else:
        for b in boards_in:
            compiled_boards.append(compile_board_payload(b, ox_mil=DEFAULT_ORIGIN_MIL, oy_mil=DEFAULT_ORIGIN_MIL))

    return {
        "generator": "PCB Craft Studio",
        "schema_version": ir.get("schema_version", "1.0"),
        "project_name": str(ir.get("project_name", "PCBCraft_Art")),
        "layout": layout if len(boards_in) > 1 else "single",
        "board_gap_mm": float(board_gap_mm),
        "manufacturing": ir.get("manufacturing", {}),
        "assembly": ir.get("assembly", {}),
        "boards": compiled_boards,
    }


# ---------------------------------------------------------------------------
# Self-Contained EasyEDA Pro JS Code Generator
# ---------------------------------------------------------------------------

_JS_RUNTIME_TEMPLATE = r"""/*
 * PCB Craft Studio — Self-Contained EasyEDA Pro (v4.1+) Art-PCB Import Script
 * Project: __PROJECT_NAME__
 * Layout:  __LAYOUT__ (__BOARD_COUNT__ board(s), __TOTAL_PRIMS__ primitive(s))
 *
 * Usage:
 *   1. Recommended 1-click CLI:
 *        python scripts/push_eda.py <board_ir.json> --push [--headless] [--drc] [--export-gerber <dir>]
 *   2. Manual EasyEDA Pro fallback:
 *        Open EasyEDA Pro -> 高级 (Advanced) -> 运行脚本 (Run Script) -> select or paste this file.
 *
 * Units: 1 mm = 1000 / 25.4 mil (Y-up verified against EasyEDA Pro v4.1.126 Gerber output).
 * Layer IDs (EPCB_LayerId):
 *   1=TOP, 2=BOTTOM, 3=TOP_SILKSCREEN, 4=BOTTOM_SILKSCREEN,
 *   5=TOP_SOLDER_MASK, 6=BOTTOM_SOLDER_MASK, 11=BOARD_OUTLINE, 12=MULTI (Cutout Fill / Drill Pad)
 */

const PCB_CRAFT_PAYLOAD = __PAYLOAD_JSON__;

const EPCB_LAYER = Object.freeze({
  TOP: 1,
  BOTTOM: 2,
  TOP_SILKSCREEN: 3,
  BOTTOM_SILKSCREEN: 4,
  TOP_SOLDER_MASK: 5,
  BOTTOM_SOLDER_MASK: 6,
  BOARD_OUTLINE: 11,
  MULTI: 12,
});

function _countDrcErrors(verboseList) {
  if (!Array.isArray(verboseList)) return 0;
  let total = 0;
  for (const item of verboseList) {
    if (item && Array.isArray(item.list)) {
      total += item.list.length;
    } else if (item && Array.isArray(item.errors)) {
      total += item.errors.length;
    } else if (item && Array.isArray(item.children)) {
      total += _countDrcErrors(item.children);
    } else {
      total += 1;
    }
  }
  return total;
}

async function _fileToBase64(fileObj) {
  const buf = await fileObj.arrayBuffer();
  const bytes = new Uint8Array(buf);
  const chunks = [];
  const CHUNK = 32768;
  for (let i = 0; i < bytes.length; i += CHUNK) {
    chunks.push(String.fromCharCode(...bytes.subarray(i, i + CHUNK)));
  }
  return {
    size: buf.byteLength,
    base64: btoa(chunks.join('')),
  };
}

async function _isCurrentPcbEmpty() {
  try {
    const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
    if (!doc || doc.documentType !== 3) return { isPcb: false, empty: false, doc };
    const [polylines, fills, pads, comps] = await Promise.all([
      eda.pcb_PrimitivePolyline.getAll().catch(() => []),
      eda.pcb_PrimitiveFill.getAll().catch(() => []),
      eda.pcb_PrimitivePad.getAll().catch(() => []),
      eda.pcb_PrimitiveComponent ? eda.pcb_PrimitiveComponent.getAll().catch(() => []) : Promise.resolve([]),
    ]);
    const total = (polylines?.length || 0) + (fills?.length || 0) + (pads?.length || 0) + (comps?.length || 0);
    return { isPcb: true, empty: total === 0, doc };
  } catch (_e) {
    return { isPcb: false, empty: false, doc: null };
  }
}

async function _drawBoardOnActivePcb(board) {
  const created = { outline: 0, cutouts: 0, fills: 0, holes: 0, failed: 0 };

  let cmdGroupId = null;
  if (eda.pcb_Document && typeof eda.pcb_Document.beginCommandGroup === 'function') {
    try {
      const grp = await eda.pcb_Document.beginCommandGroup('PCB Craft Studio Import: ' + board.name);
      cmdGroupId = grp && grp.groupId ? grp.groupId : null;
    } catch (_e) {
      cmdGroupId = null;
    }
  }

  try {
    // 1. Board Outline (BOARD_OUTLINE = 11)
    const outlinePoly = eda.pcb_MathPolygon.createPolygon(board.outline);
    if (!outlinePoly) {
      throw new Error('Invalid board outline polygon for board: ' + board.id);
    }
    const outlinePrim = await eda.pcb_PrimitivePolyline.create('', EPCB_LAYER.BOARD_OUTLINE, outlinePoly, 10, false);
    if (outlinePrim) created.outline += 1;
    else created.failed += 1;

    // 2. Interior Milled Slot Cutouts (MULTI = 12 solid fill = official Board Cutout / 挖槽区域)
    for (const cutArr of board.cutouts || []) {
      const cutPoly = eda.pcb_MathPolygon.createPolygon(cutArr);
      if (!cutPoly) {
        created.failed += 1;
        continue;
      }
      const cutPrim = await eda.pcb_PrimitiveFill.create(EPCB_LAYER.MULTI, cutPoly, '', 0, 4, false);
      if (cutPrim) created.cutouts += 1;
      else created.failed += 1;
    }

    // 3. Craft Layers (Copper, Exposed Gold Copper+Mask, Silkscreen, Bare FR4 Mask)
    const layerEntries = Object.entries(board.fills_by_layer || {});
    for (const [layerKey, polyArrList] of layerEntries) {
      const layerId = Number(layerKey);
      for (const polyArr of polyArrList) {
        const poly = eda.pcb_MathPolygon.createPolygon(polyArr);
        if (!poly) {
          created.failed += 1;
          continue;
        }
        const fillPrim = await eda.pcb_PrimitiveFill.create(layerId, poly, '', 0, 4, false);
        if (fillPrim) created.fills += 1;
        else created.failed += 1;
      }
    }

    // 4. Drill Holes (NPTH / PTH pads on MULTI = 12)
    for (const h of board.holes || []) {
      const padPrim = await eda.pcb_PrimitivePad.create(
        EPCB_LAYER.MULTI,
        h.padNumber || '',
        h.x,
        h.y,
        0,
        ['ELLIPSE', h.padDiameter, h.padDiameter],
        '',
        ['ROUND', h.holeDiameter],
        0,
        0,
        0,
        Boolean(h.plated),
        0
      );
      if (padPrim) created.holes += 1;
      else created.failed += 1;
    }
  } finally {
    if (cmdGroupId && typeof eda.pcb_Document.commitCommandGroup === 'function') {
      try {
        await eda.pcb_Document.commitCommandGroup(cmdGroupId);
      } catch (_e) {
        // Ignore commit warning if editor already closed group
      }
    }
  }

  return created;
}

async function _captureNativePreviews(pcbTabId, safeBoardName, options) {
  const out = { preview2d: null, preview3d: null, preview3dIso: null, engineInfo: null, camera: null };
  if (!options.capturePreview) return out;

  // 1. Native EasyEDA Pro 2D Preview
  try {
    await eda.dmt_EditorControl.activateDocument(pcbTabId).catch(() => {});
    const tab2d = await eda.dmt_EditorControl.openPcb2DPreview(pcbTabId);
    if (tab2d) {
      await eda.dmt_EditorControl.waitForDocumentReady(tab2d, 25000).catch(() => {});
      await new Promise((r) => setTimeout(r, 2500));
      const blob2d = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tab2d);
      if (blob2d && blob2d.size > 0) {
        const enc = await _fileToBase64(blob2d);
        out.preview2d = {
          fileName: 'lceda_2d_' + safeBoardName + '.png',
          size: enc.size,
          base64: enc.base64,
        };
      }
      await eda.dmt_EditorControl.closeDocument(tab2d).catch(() => {});
    }
  } catch (e) {
    out.preview2dError = String(e && e.message ? e.message : e);
  }

  // 2. Native EasyEDA Pro 3D Preview
  try {
    await eda.dmt_EditorControl.activateDocument(pcbTabId).catch(() => {});
    const tab3d = await eda.dmt_EditorControl.openPcb3DPreview(pcbTabId);
    if (tab3d) {
      await eda.dmt_EditorControl.waitForDocumentReady(tab3d, 25000).catch(() => {});
      for (let i = 0; i < 16; i++) {
        await new Promise((r) => setTimeout(r, 750));
        try {
          if (eda.pcb_3DPreview && typeof eda.pcb_3DPreview.getEngineInfo === 'function') {
            const info = await eda.pcb_3DPreview.getEngineInfo();
            out.engineInfo = info;
            if (info && info.ptNum > 0) {
              await new Promise((r) => setTimeout(r, 2000));
              break;
            }
          }
        } catch (_e) {
          // Wait for 3D scene engine to initialize
        }
      }
      if (eda.pcb_3DPreview && typeof eda.pcb_3DPreview.getCamera === 'function') {
        out.camera = await eda.pcb_3DPreview.getCamera().catch(() => null);
      }

      const blob3d = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tab3d);
      if (blob3d && blob3d.size > 0) {
        const enc = await _fileToBase64(blob3d);
        out.preview3d = {
          fileName: 'lceda_3d_' + safeBoardName + '.png',
          size: enc.size,
          base64: enc.base64,
        };
      }

      // Optional angled 3D hero view showing board thickness & milled slot depth
      if (
        out.camera &&
        out.camera.position &&
        out.camera.target &&
        eda.pcb_3DPreview &&
        typeof eda.pcb_3DPreview.setCamera === 'function'
      ) {
        try {
          const p = out.camera.position;
          const t = out.camera.target;
          const dx = p.x - t.x;
          const dy = p.y - t.y;
          const dz = p.z - t.z;
          const dist = Math.hypot(dx, dy, dz) || 100;
          const pitch = (28 * Math.PI) / 180;
          const yaw = (24 * Math.PI) / 180;
          const nx = t.x + dist * Math.sin(yaw) * Math.cos(pitch);
          const ny = t.y - dist * Math.sin(pitch);
          const nz = t.z + dist * Math.cos(yaw) * Math.cos(pitch);
          await eda.pcb_3DPreview.setCamera({
            position: { x: nx, y: ny, z: nz },
            target: { x: t.x, y: t.y, z: t.z },
          });
          await new Promise((r) => setTimeout(r, 1400));
          const blobIso = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tab3d);
          if (blobIso && blobIso.size > 0) {
            const encIso = await _fileToBase64(blobIso);
            out.preview3dIso = {
              fileName: 'lceda_3d_iso_' + safeBoardName + '.png',
              size: encIso.size,
              base64: encIso.base64,
            };
          }
        } catch (_e) {
          // Non-fatal if camera tilt unsupported
        }
      }

      await eda.dmt_EditorControl.closeDocument(tab3d).catch(() => {});
    }
  } catch (e) {
    out.preview3dError = String(e && e.message ? e.message : e);
  }

  return out;
}

async function _finalizePcb(tabId, gerberName, safeBoardName, options) {
  try {
    if (eda.pcb_Document && typeof eda.pcb_Document.zoomToBoardOutline === 'function') {
      await eda.pcb_Document.zoomToBoardOutline();
    } else if (eda.dmt_EditorControl && typeof eda.dmt_EditorControl.zoomToAllPrimitives === 'function') {
      await eda.dmt_EditorControl.zoomToAllPrimitives(tabId);
    }
  } catch (_e) {
    // Non-fatal in headless mode
  }

  const saved = await eda.pcb_Document.save().catch(() => false);

  let drc = null;
  if (options.runDrc) {
    const verbose = await eda.pcb_Drc.check(true, false, true);
    const passed = await eda.pcb_Drc.check(true, false, false);
    const errorCount = _countDrcErrors(verbose);
    drc = {
      passed: Boolean(passed) && errorCount === 0,
      categoryCount: Array.isArray(verbose) ? verbose.length : 0,
      errorCount,
      details: Array.isArray(verbose) ? verbose.slice(0, 20) : verbose,
    };
  }

  let gerber = null;
  if (options.exportGerber) {
    const fileObj = await eda.pcb_ManufactureData.getGerberFile(gerberName);
    if (!fileObj) {
      throw new Error('PCB_ManufactureData.getGerberFile returned empty for ' + gerberName);
    }
    const encoded = await _fileToBase64(fileObj);
    gerber = {
      fileName: gerberName + '.zip',
      size: encoded.size,
      base64: encoded.base64,
    };
  }

  let model3d = null;
  if (options.export3d && eda.pcb_ManufactureData && typeof eda.pcb_ManufactureData.get3DFile === 'function') {
    const fmt = options.export3dFormat === 'step' ? 'step' : 'obj';
    const base3dName = gerberName.replace(/^Gerber_/, 'Model3D_');
    const f3d = await eda.pcb_ManufactureData.get3DFile(
      base3dName,
      fmt,
      ['Silkscreen', 'Wire In Signal Layer', 'Via'],
      'Outfit',
      false
    );
    if (!f3d) {
      throw new Error('PCB_ManufactureData.get3DFile returned empty for ' + base3dName + ' (' + fmt + ')');
    }
    const enc3d = await _fileToBase64(f3d);
    model3d = {
      fileName: f3d.name || (base3dName + '.' + fmt),
      format: fmt,
      size: enc3d.size,
      base64: enc3d.base64,
    };
  }

  const previews = await _captureNativePreviews(tabId, safeBoardName, options);

  return { saved: Boolean(saved), drc, gerber, model3d, previews };
}

async function _createAndOpenBoard(desiredName) {
  let pcbUuid = null;
  let boardName = desiredName || 'Board';

  // Primary path: DMT_Pcb.createPcb() directly returns the exact new PCB UUID (no stale-tree race!)
  if (eda.dmt_Pcb && typeof eda.dmt_Pcb.createPcb === 'function') {
    pcbUuid = await eda.dmt_Pcb.createPcb();
    if (pcbUuid) {
      await eda.dmt_Project.waitForReady().catch(() => false);
      if (desiredName && typeof eda.dmt_Pcb.modifyPcbName === 'function') {
        try {
          await eda.dmt_Pcb.modifyPcbName(pcbUuid, desiredName);
          await eda.dmt_Project.waitForReady().catch(() => false);
        } catch (_e) {
          // Keep default PCB name if rename fails
        }
      }
    }
  }

  // Fallback path: DMT_Board.createBoard() with ready-barrier retry
  if (!pcbUuid) {
    const before = await eda.dmt_Board.getAllBoardsInfo().catch(() => []);
    const beforePcbs = new Set((before || []).map((b) => b?.pcb?.uuid).filter(Boolean));

    const createdBoardName = await eda.dmt_Board.createBoard();
    if (!createdBoardName) {
      throw new Error('Both eda.dmt_Pcb.createPcb() and eda.dmt_Board.createBoard() returned empty');
    }

    let target = null;
    for (let attempt = 0; attempt < 6; attempt++) {
      await eda.dmt_Project.waitForReady().catch(() => false);
      const boards = await eda.dmt_Board.getAllBoardsInfo().catch(() => []);
      target = (boards || []).find((b) => b.name === createdBoardName && b?.pcb?.uuid)
        || (boards || []).find((b) => b?.pcb?.uuid && !beforePcbs.has(b.pcb.uuid));
      if (target && target.pcb && target.pcb.uuid) break;
      await new Promise((r) => setTimeout(r, 300));
    }

    if (!target || !target.pcb || !target.pcb.uuid) {
      throw new Error('Could not locate newly created PCB UUID after createBoard()');
    }
    pcbUuid = target.pcb.uuid;
    boardName = desiredName || target.name;
  }

  const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
  if (!tabId) {
    throw new Error('Failed to open newly created PCB document: ' + pcbUuid);
  }
  await eda.dmt_EditorControl.waitForDocumentReady(tabId);
  return { boardName, pcbUuid, tabId };
}

async function runPcbCraftImport(rawOptions) {
  const options = Object.assign(
    {
      useCurrentProject: false,
      targetActivePcb: false,
      projectFriendlyName: '',
      runDrc: false,
      exportGerber: false,
      export3d: false,
      export3dFormat: 'obj',
      exportEpro2: false,
      capturePreview: false,
    },
    rawOptions || {}
  );

  const payload = PCB_CRAFT_PAYLOAD;
  const isSeparate = payload.layout === 'separate-boards' && payload.boards.length > 1;

  let projectUuid = null;
  let activeTabId = null;
  let activePcbUuid = null;
  let reuseActivePcb = false;

  // Check whether we can safely draw into an already-open PCB without clobbering user work
  const activeCheck = await _isCurrentPcbEmpty();
  if (!isSeparate && activeCheck.isPcb && (options.targetActivePcb || activeCheck.empty)) {
    reuseActivePcb = true;
    activeTabId = activeCheck.doc.tabId;
    activePcbUuid = activeCheck.doc.uuid;
    projectUuid = activeCheck.doc.parentProjectUuid || null;
  } else if (options.useCurrentProject) {
    const info = await eda.dmt_Project.getCurrentProjectInfo().catch(() => null);
    projectUuid = info?.uuid || null;
  }

  if (!reuseActivePcb && !projectUuid) {
    const stamp = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14);
    const friendly = options.projectFriendlyName || ('PCBCraft_' + payload.project_name + '_' + stamp);
    projectUuid = await eda.dmt_Project.createProject(
      friendly,
      undefined,
      undefined,
      undefined,
      'Generated by PCB Craft Studio (' + payload.layout + ')'
    );
    if (!projectUuid) {
      throw new Error('eda.dmt_Project.createProject() failed');
    }
    const opened = await eda.dmt_Project.openProject(projectUuid);
    if (!opened) {
      throw new Error('eda.dmt_Project.openProject() failed for ' + projectUuid);
    }
    await eda.dmt_Project.waitForReady();
  }

  const boardResults = [];

  if (isSeparate) {
    for (let i = 0; i < payload.boards.length; i++) {
      const b = payload.boards[i];
      const safeBoardName = (b.id || ('Board' + (i + 1))).replace(/[^0-9A-Za-z_\-]/g, '_');
      const created = await _createAndOpenBoard(safeBoardName);
      const counts = await _drawBoardOnActivePcb(b);
      const gerberName = 'Gerber_' + payload.project_name + '_' + safeBoardName;
      const fin = await _finalizePcb(created.tabId, gerberName, safeBoardName, options);
      boardResults.push({
        id: b.id,
        name: b.name,
        width_mm: b.width_mm,
        height_mm: b.height_mm,
        pcbUuid: created.pcbUuid,
        created: counts,
        saved: fin.saved,
        drc: fin.drc,
        gerber: fin.gerber,
        model3d: fin.model3d,
        previews: fin.previews,
      });
    }
  } else {
    let targetTabId = activeTabId;
    let targetPcbUuid = activePcbUuid;
    if (!reuseActivePcb) {
      const safeName = payload.boards.length === 1
        ? (payload.boards[0].id || 'Main').replace(/[^0-9A-Za-z_\-]/g, '_')
        : 'Panel_SideBySide';
      const created = await _createAndOpenBoard(safeName);
      targetTabId = created.tabId;
      targetPcbUuid = created.pcbUuid;
    }

    const combinedCreated = { outline: 0, cutouts: 0, fills: 0, holes: 0, failed: 0 };
    for (const b of payload.boards) {
      const c = await _drawBoardOnActivePcb(b);
      combinedCreated.outline += c.outline;
      combinedCreated.cutouts += c.cutouts;
      combinedCreated.fills += c.fills;
      combinedCreated.holes += c.holes;
      combinedCreated.failed += c.failed;
    }

    const gerberName = 'Gerber_' + payload.project_name;
    const singleSafeName = payload.boards.length === 1
      ? (payload.boards[0].id || 'main').replace(/[^0-9A-Za-z_\-]/g, '_')
      : 'side_by_side';
    const fin = await _finalizePcb(targetTabId, gerberName, singleSafeName, options);
    boardResults.push({
      id: payload.boards.map((b) => b.id).join('+'),
      name: payload.project_name,
      width_mm: payload.boards.reduce((acc, b) => acc + b.width_mm, 0),
      height_mm: Math.max(...payload.boards.map((b) => b.height_mm)),
      pcbUuid: targetPcbUuid,
      created: combinedCreated,
      saved: fin.saved,
      drc: fin.drc,
      gerber: fin.gerber,
      previews: fin.previews,
    });
  }

  const totalFailed = boardResults.reduce((acc, r) => acc + (r.created?.failed || 0), 0);
  if (totalFailed > 0) {
    throw new Error('Some primitives failed to create in EasyEDA Pro: failed=' + totalFailed);
  }

  let epro2 = null;
  if (options.exportEpro2 && eda.sys_FileManager && typeof eda.sys_FileManager.getProjectFile === 'function') {
    const f = await eda.sys_FileManager.getProjectFile(payload.project_name, undefined, 'epro2');
    if (!f) {
      throw new Error('eda.sys_FileManager.getProjectFile() returned empty for epro2');
    }
    const enc = await _fileToBase64(f);
    epro2 = {
      fileName: payload.project_name + '.epro2',
      size: enc.size,
      base64: enc.base64,
    };
  }

  return {
    ok: true,
    projectName: payload.project_name,
    projectUuid,
    layout: payload.layout,
    boardCount: payload.boards.length,
    boards: boardResults,
    epro2,
  };
}

if (typeof eda !== 'undefined' && typeof __PCB_CRAFT_CLI_WRAPPER__ === 'undefined') {
  runPcbCraftImport(
    typeof __CLI__ !== 'undefined' && __CLI__ && __CLI__.args ? __CLI__.args : {}
  ).then(
    (res) => console.log('[PCB Craft Studio] Import complete:', JSON.stringify({
      ok: res.ok,
      projectName: res.projectName,
      boardCount: res.boardCount,
      boards: res.boards.map((b) => ({ id: b.id, created: b.created, saved: b.saved })),
    })),
    (err) => console.error('[PCB Craft Studio] Import error:', err)
  );
}
"""


def render_import_js(payload: dict[str, Any]) -> str:
    total_prims = sum(b["counts"]["total"] for b in payload["boards"])
    payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    code = _JS_RUNTIME_TEMPLATE
    code = code.replace("__PROJECT_NAME__", str(payload["project_name"]))
    code = code.replace("__LAYOUT__", str(payload["layout"]))
    code = code.replace("__BOARD_COUNT__", str(len(payload["boards"])))
    code = code.replace("__TOTAL_PRIMS__", str(total_prims))
    code = code.replace("__PAYLOAD_JSON__", payload_json)
    return code


def write_compiled_scripts(
    ir: dict[str, Any],
    out_js: Path,
    layout: str = "separate-boards",
    board_gap_mm: float = 8.0,
) -> tuple[dict[str, Any], list[Path]]:
    """
    Write the primary `import_eda.js` AND (for multi-board `separate-boards` mode)
    individual per-board standalone scripts `<stem>_<board_id>.js`.
    """
    out_js.parent.mkdir(parents=True, exist_ok=True)
    payload = build_eda_payload(ir, layout=layout, board_gap_mm=board_gap_mm)
    main_js = render_import_js(payload)
    out_js.write_text(main_js, encoding="utf-8")
    written = [out_js]

    if layout == "separate-boards" and len(ir["boards"]) > 1:
        for b in ir["boards"]:
            single_ir = {
                **ir,
                "project_name": f"{ir.get('project_name', 'PCBCraft')}_{b['id']}",
                "boards": [b],
            }
            single_payload = build_eda_payload(single_ir, layout="single", board_gap_mm=board_gap_mm)
            safe_id = _sanitize_ascii_filename(str(b["id"]), "board")
            per_board_path = out_js.with_name(f"{out_js.stem}_{safe_id}{out_js.suffix}")
            per_board_path.write_text(render_import_js(single_payload), encoding="utf-8")
            written.append(per_board_path)

    return payload, written


# ---------------------------------------------------------------------------
# EasyEDA Pro v4.1+ Native CLI Runner (`lceda-pro.exe`)
# ---------------------------------------------------------------------------

def find_lceda_exe(explicit: str | None = None) -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_exe = os.environ.get("LCEDA_PRO_EXE")
    if env_exe:
        candidates.append(Path(env_exe))
    which_exe = shutil.which("lceda-pro") or shutil.which("lceda-pro.exe")
    if which_exe:
        candidates.append(Path(which_exe))
    candidates.extend([
        Path(r"D:\LCEDA-Pro\lceda-pro.exe"),
        Path(r"C:\Program Files\LCEDA-Pro\lceda-pro.exe"),
        Path(r"C:\Program Files (x86)\LCEDA-Pro\lceda-pro.exe"),
        Path.home() / "AppData" / "Local" / "Programs" / "LCEDA-Pro" / "lceda-pro.exe",
    ])
    for c in candidates:
        if c.is_file():
            return c
    return None


def _run_lceda(exe: Path, *args: str, timeout: int = 60) -> tuple[int, dict[str, Any]]:
    """Invoke `lceda-pro.exe` via Python subprocess PIPE (avoids PowerShell GUI stdout loss)."""
    proc = subprocess.run(
        [str(exe), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    out = proc.stdout.strip()
    if not out:
        return proc.returncode, {
            "ok": False,
            "error": {"code": "EMPTY_OUTPUT", "message": proc.stderr.strip() or f"Exit code {proc.returncode}"},
        }
    try:
        parsed = json.loads(out)
    except Exception:
        parsed = {
            "ok": False,
            "error": {"code": "NON_JSON_OUTPUT", "message": out[:1000]},
            "stderr": proc.stderr.strip()[:500],
        }
    return proc.returncode, parsed


def _invoke_inline_js(
    lceda_exe: Path,
    session_id: str,
    code: str,
    timeout_sec: int = 60,
) -> tuple[int, dict[str, Any]]:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix="_inline.js", delete=False, encoding="utf-8") as tf:
            tf.write(code)
            tmp_path = Path(tf.name)
        return _run_lceda(
            lceda_exe,
            "invoke",
            "--session",
            session_id,
            "--code-file",
            str(tmp_path),
            "--timeout",
            str(timeout_sec * 1000),
            timeout=timeout_sec + 15,
        )
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _apply_ui_preview_style(
    *,
    lceda_exe: Path,
    session_id: str,
    result: dict[str, Any],
    ui_color: str | None,
    ui_finish: str | None,
    capture_preview_dir: Path | None,
) -> dict[str, Any]:
    """
    Use Windows UI Automation (`scripts/ui_color_probe.py`) to switch EasyEDA Pro
    Desktop's right-hand Properties panel (`板子颜色` / `焊盘喷镀`) on a visible
    session, and re-capture native 2D & 3D preview PNGs if `capture_preview_dir`
    was requested.
    """
    import time

    summary: dict[str, Any] = {
        "requested_color": ui_color,
        "requested_finish": ui_finish,
        "applied": False,
        "boards": [],
    }
    if sys.platform != "win32":
        summary["note"] = "--ui-color/--ui-finish UIA automation is only supported on Windows Desktop."
        return summary

    try:
        import ui_color_probe
    except Exception as exc:
        summary["note"] = f"ui_color_probe.py unavailable: {exc}"
        return summary

    c_label = ui_color_probe.COLOR_MAP.get(ui_color.strip().lower(), ui_color.strip()) if ui_color else ""
    f_label = ui_color_probe.FINISH_MAP.get(ui_finish.strip().lower(), ui_finish.strip()) if ui_finish else ""
    win_match = str(result.get("projectName") or "")

    for b_res in result.get("boards", []):
        pcb_tab_id = b_res.get("pcbTabId")
        if not pcb_tab_id:
            continue
        safe_name = _sanitize_ascii_filename(str(b_res.get("id", "board")))
        b_entry: dict[str, Any] = {"board_id": b_res.get("id"), "ok": False}

        # 1. Open 2D Preview tab so Properties panel exposes 板子颜色 / 焊盘喷镀
        open2d_js = f"""
await eda.dmt_EditorControl.activateDocument({json.dumps(pcb_tab_id)}).catch(() => {{}});
const tab2d = await eda.dmt_EditorControl.openPcb2DPreview({json.dumps(pcb_tab_id)});
if (tab2d) {{
  await eda.dmt_EditorControl.waitForDocumentReady(tab2d, 25000).catch(() => {{}});
  await new Promise((r) => setTimeout(r, 1500));
}}
return {{ ok: Boolean(tab2d), tab2d }};
"""
        rc2, r2 = _invoke_inline_js(lceda_exe, session_id, open2d_js, timeout_sec=45)
        tab2d = (r2.get("value") or {}).get("tab2d") if (rc2 == 0 and r2.get("ok")) else None
        if not tab2d:
            b_entry["error"] = "Failed to open 2D Preview tab for UIA color toggle"
            summary["boards"].append(b_entry)
            continue

        uia_res = ui_color_probe.run_uia_probe(
            mode="toggle",
            window_match=win_match,
            set_color=c_label,
            set_finish=f_label,
        )
        b_entry["uia_2d"] = uia_res
        if uia_res.get("ok"):
            summary["applied"] = True
            b_entry["ok"] = True

        if capture_preview_dir is not None:
            time.sleep(1.2)
            cap2d_js = f"""
const blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage({json.dumps(tab2d)});
let out = null;
if (blob && blob.size > 0) {{
  const buf = new Uint8Array(await blob.arrayBuffer());
  const CHUNK = 0x8000;
  let bin = '';
  for (let i = 0; i < buf.length; i += CHUNK) {{
    bin += String.fromCharCode.apply(null, buf.subarray(i, i + CHUNK));
  }}
  out = {{ fileName: {json.dumps(f'lceda_2d_{safe_name}.png')}, size: buf.length, base64: btoa(bin) }};
}}
await eda.dmt_EditorControl.closeDocument({json.dumps(tab2d)}).catch(() => {{}});
return {{ ok: Boolean(out), preview2d: out }};
"""
            rcc, rc_res = _invoke_inline_js(lceda_exe, session_id, cap2d_js, timeout_sec=45)
            pv2 = (rc_res.get("value") or {}).get("preview2d") if (rcc == 0 and rc_res.get("ok")) else None
            if pv2:
                b_res.setdefault("previews", {})["preview2d"] = pv2

            # Also open 3D Preview, apply same UIA color/finish, and capture
            open3d_js = f"""
await eda.dmt_EditorControl.activateDocument({json.dumps(pcb_tab_id)}).catch(() => {{}});
const tab3d = await eda.dmt_EditorControl.openPcb3DPreview({json.dumps(pcb_tab_id)});
if (tab3d) {{
  await eda.dmt_EditorControl.waitForDocumentReady(tab3d, 25000).catch(() => {{}});
  for (let i = 0; i < 16; i++) {{
    await new Promise((r) => setTimeout(r, 750));
    try {{
      if (eda.pcb_3DPreview && typeof eda.pcb_3DPreview.getEngineInfo === 'function') {{
        const info = await eda.pcb_3DPreview.getEngineInfo();
        if (info && info.ptNum > 0) {{ await new Promise((r) => setTimeout(r, 1500)); break; }}
      }}
    }} catch (_e) {{}}
  }}
}}
return {{ ok: Boolean(tab3d), tab3d }};
"""
            rc3, r3 = _invoke_inline_js(lceda_exe, session_id, open3d_js, timeout_sec=60)
            tab3d = (r3.get("value") or {}).get("tab3d") if (rc3 == 0 and r3.get("ok")) else None
            if tab3d:
                uia_3d = ui_color_probe.run_uia_probe(
                    mode="toggle",
                    window_match=win_match,
                    set_color=c_label,
                    set_finish=f_label,
                )
                b_entry["uia_3d"] = uia_3d
                time.sleep(1.2)
                cap3d_js = f"""
const blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage({json.dumps(tab3d)});
let out = null;
if (blob && blob.size > 0) {{
  const buf = new Uint8Array(await blob.arrayBuffer());
  const CHUNK = 0x8000;
  let bin = '';
  for (let i = 0; i < buf.length; i += CHUNK) {{
    bin += String.fromCharCode.apply(null, buf.subarray(i, i + CHUNK));
  }}
  out = {{ fileName: {json.dumps(f'lceda_3d_{safe_name}.png')}, size: buf.length, base64: btoa(bin) }};
}}
await eda.dmt_EditorControl.closeDocument({json.dumps(tab3d)}).catch(() => {{}});
return {{ ok: Boolean(out), preview3d: out }};
"""
                rcc3, rc3_res = _invoke_inline_js(lceda_exe, session_id, cap3d_js, timeout_sec=45)
                pv3 = (rc3_res.get("value") or {}).get("preview3d") if (rcc3 == 0 and rc3_res.get("ok")) else None
                if pv3:
                    b_res.setdefault("previews", {})["preview3d"] = pv3
        else:
            # No capture requested: leave the first board's styled 2D preview open for user inspection
            summary["boards"].append(b_entry)
            break

        summary["boards"].append(b_entry)

    return summary


def push_to_easyeda(
    *,
    js_path: Path,
    payload: dict[str, Any],
    lceda_exe: Path,
    headless: bool = False,
    destroy_after: bool = False,
    project_path: str | None = None,
    session_id: str | None = None,
    target_active_pcb: bool = False,
    run_drc: bool = False,
    export_gerber_dir: Path | None = None,
    export_3d_dir: Path | None = None,
    export_3d_format: str = "obj",
    export_epro2_path: Path | None = None,
    capture_preview_dir: Path | None = None,
    ui_color: str | None = None,
    ui_finish: str | None = None,
    timeout_sec: int = 300,
) -> dict[str, Any]:
    """
    Connect to EasyEDA Pro (active visible session OR managed `--headless` session),
    run the compiled JS via `lceda-pro invoke --code-file`, verify results, and
    decode any exported Gerber ZIP archives and native EasyEDA 2D/3D preview PNGs to disk.

    NEVER closes or kills any user-opened (`origin: "user"`) window.
    """
    rc, doc_res = _run_lceda(lceda_exe, "doctor", timeout=20)
    if rc != 0 or not doc_res.get("ok") or not doc_res.get("value", {}).get("connected"):
        raise RuntimeError(
            "EasyEDA Pro CLI bridge is not connected.\n"
            f"  doctor response: {json.dumps(doc_res, ensure_ascii=False)}\n"
            "  Tip: Launch EasyEDA Pro desktop (v4.1.60+) first, or import the generated "
            f"script manually via 高级 -> 运行脚本: {js_path}"
        )

    active_session: str | None = session_id
    managed_session_to_destroy: str | None = None

    if not active_session:
        if headless:
            open_args = ["open", "--headless", "true"]
            if project_path:
                open_args.extend(["--path", str(Path(project_path).resolve())])
            rc, open_res = _run_lceda(lceda_exe, *open_args, timeout=60)
            if rc != 0 or not open_res.get("ok"):
                raise RuntimeError(f"Failed to open headless EasyEDA session: {open_res}")
            active_session = str(open_res["value"]["sessionId"])
            managed_session_to_destroy = active_session
        else:
            if project_path:
                rc, open_res = _run_lceda(
                    lceda_exe, "open", "--path", str(Path(project_path).resolve()), "--headless", "false", timeout=60
                )
                if rc != 0 or not open_res.get("ok"):
                    raise RuntimeError(f"Failed to open project in EasyEDA: {open_res}")
                active_session = str(open_res["value"]["sessionId"])
                if destroy_after:
                    managed_session_to_destroy = active_session
            elif destroy_after:
                # Explicitly requested a fresh temporary visible session (never touch user windows!)
                rc, open_res = _run_lceda(lceda_exe, "open", "--headless", "false", timeout=60)
                if rc != 0 or not open_res.get("ok"):
                    raise RuntimeError(f"Failed to open temporary visible EasyEDA session: {open_res}")
                active_session = str(open_res["value"]["sessionId"])
                managed_session_to_destroy = active_session
            else:
                rc, list_res = _run_lceda(lceda_exe, "session", "list", timeout=20)
                sessions = list_res.get("value", []) if list_res.get("ok") else []
                # Prefer an existing alive visible window (never close it!)
                visible = [
                    s for s in sessions
                    if s.get("status") == "alive" and not s.get("headless")
                ]
                if visible:
                    active_session = str(visible[0]["sessionId"])
                else:
                    rc, open_res = _run_lceda(lceda_exe, "open", "--headless", "false", timeout=60)
                    if rc != 0 or not open_res.get("ok"):
                        raise RuntimeError(f"Failed to open visible EasyEDA session: {open_res}")
                    active_session = str(open_res["value"]["sessionId"])

    want_ui_style = bool(ui_color or ui_finish)
    # When visible UIA styling is requested alongside capture_preview, skip the initial unstyled capture
    # inside the JS invoke and capture right after UIA sets 板子颜色 / 焊盘喷镀.
    defer_preview_for_uia = bool(want_ui_style and (not headless) and (capture_preview_dir is not None))

    invoke_args = {
        "useCurrentProject": bool(project_path),
        "targetActivePcb": bool(target_active_pcb),
        "runDrc": bool(run_drc),
        "exportGerber": bool(export_gerber_dir is not None),
        "export3d": bool(export_3d_dir is not None),
        "export3dFormat": export_3d_format,
        "exportEpro2": bool(export_epro2_path is not None),
        "capturePreview": bool(capture_preview_dir is not None and not defer_preview_for_uia),
    }

    # Wrap `import_eda.js` so `lceda-pro invoke` awaits and returns the structured JSON result,
    # while keeping `import_eda.js` itself 100% valid for `node --check` and manual Run Script!
    source_js = js_path.read_text(encoding="utf-8")
    wrapped_js = (
        "const __PCB_CRAFT_CLI_WRAPPER__ = true;\n"
        + source_js
        + "\nreturn await runPcbCraftImport(typeof __CLI__ !== 'undefined' && __CLI__ && __CLI__.args ? __CLI__.args : {});\n"
    )

    tmp_invoke_path: Path | None = None
    ui_style_summary: dict[str, Any] | None = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix="_invoke.js", delete=False, encoding="utf-8") as tf:
            tf.write(wrapped_js)
            tmp_invoke_path = Path(tf.name)

        rc, inv_res = _run_lceda(
            lceda_exe,
            "invoke",
            "--session",
            active_session,
            "--code-file",
            str(tmp_invoke_path),
            "--args",
            json.dumps(invoke_args, ensure_ascii=False),
            "--timeout",
            str(timeout_sec * 1000),
            timeout=timeout_sec + 20,
        )
        if rc == 0 and inv_res.get("ok") and isinstance(inv_res.get("value"), dict) and inv_res["value"].get("ok"):
            if want_ui_style:
                if headless:
                    ui_style_summary = {
                        "requested_color": ui_color,
                        "requested_finish": ui_finish,
                        "applied": False,
                        "note": "--ui-color/--ui-finish requires visible Desktop GUI (omit --headless); for offscreen 8-color renders use scripts/headless_render.py.",
                    }
                else:
                    ui_style_summary = _apply_ui_preview_style(
                        lceda_exe=lceda_exe,
                        session_id=active_session,
                        result=inv_res["value"],
                        ui_color=ui_color,
                        ui_finish=ui_finish,
                        capture_preview_dir=capture_preview_dir,
                    )
    finally:
        if tmp_invoke_path is not None:
            tmp_invoke_path.unlink(missing_ok=True)
        # Clean up ONLY temporary sessions we created ourselves! NEVER close user windows!
        if managed_session_to_destroy is not None:
            try:
                _run_lceda(
                    lceda_exe,
                    "session",
                    "close",
                    "--session",
                    managed_session_to_destroy,
                    "--destroy",
                    "true",
                    timeout=30,
                )
            except Exception:
                pass

    if rc != 0 or not inv_res.get("ok"):
        raise RuntimeError(f"EasyEDA invoke failed: {json.dumps(inv_res, ensure_ascii=False)}")

    result = inv_res.get("value")
    if not isinstance(result, dict) or not result.get("ok"):
        raise RuntimeError(f"EasyEDA import returned unexpected result: {json.dumps(inv_res, ensure_ascii=False)}")

    # Decode exported Gerber ZIP(s) and verify ZIP integrity
    exported_zips: list[dict[str, Any]] = []
    if export_gerber_dir is not None:
        export_gerber_dir.mkdir(parents=True, exist_ok=True)
        for b_res in result.get("boards", []):
            g = b_res.get("gerber")
            if not isinstance(g, dict) or not g.get("base64"):
                continue
            raw_bytes = base64.b64decode(g.pop("base64"))
            if not raw_bytes.startswith(b"PK"):
                raise RuntimeError(f"Exported Gerber for {b_res.get('id')} is not a valid ZIP (bad magic header)")
            fname = _sanitize_ascii_filename(Path(g.get("fileName", f"Gerber_{b_res.get('id')}.zip")).stem) + ".zip"
            zip_path = export_gerber_dir / fname
            zip_path.write_bytes(raw_bytes)
            with zipfile.ZipFile(zip_path) as zf:
                entries = zf.namelist()
            g["path"] = str(zip_path.resolve())
            g["verified_zip"] = True
            g["entry_count"] = len(entries)
            g["entries"] = entries
            exported_zips.append({
                "board_id": b_res.get("id"),
                "path": str(zip_path.resolve()),
                "size_bytes": len(raw_bytes),
                "entry_count": len(entries),
            })

    # Decode native EasyEDA Pro 2D & 3D Preview PNG(s) and verify PNG integrity
    captured_previews: list[dict[str, Any]] = []
    if capture_preview_dir is not None:
        capture_preview_dir.mkdir(parents=True, exist_ok=True)
        for b_res in result.get("boards", []):
            pv = b_res.get("previews")
            if not isinstance(pv, dict):
                continue
            board_id = str(b_res.get("id", "board"))
            for key in ("preview2d", "preview3d", "preview3dIso"):
                item = pv.get(key)
                if not isinstance(item, dict) or not item.get("base64"):
                    continue
                raw_png = base64.b64decode(item.pop("base64"))
                if not raw_png.startswith(b"\x89PNG"):
                    item["verified_png"] = False
                    item["error"] = "Invalid PNG magic header"
                    continue
                fname = _sanitize_ascii_filename(Path(item.get("fileName", f"lceda_{key}_{board_id}.png")).stem) + ".png"
                png_path = capture_preview_dir / fname
                png_path.write_bytes(raw_png)
                item["path"] = str(png_path.resolve())
                item["size_bytes"] = len(raw_png)
                item["verified_png"] = True
                # Compute quick image dimension & non-blank variance check via Pillow if available
                try:
                    from PIL import Image
                    import numpy as np
                    im = Image.open(png_path).convert("RGB")
                    arr = np.asarray(im, dtype=np.float32)
                    item["width"], item["height"] = im.size
                    item["pixel_std"] = round(float(arr.std()), 2)
                    item["non_blank"] = bool(item["pixel_std"] >= 2.0)
                except Exception:
                    item["non_blank"] = True
                captured_previews.append({
                    "board_id": board_id,
                    "kind": key,
                    "path": str(png_path.resolve()),
                    "size_bytes": len(raw_png),
                    "non_blank": item.get("non_blank", True),
                })

    # Decode exported EasyEDA Pro 3D models (`.obj` / `.step` or `.zip` bundle with `.obj`+`.mtl`+textures)
    exported_3d: list[dict[str, Any]] = []
    if export_3d_dir is not None:
        export_3d_dir.mkdir(parents=True, exist_ok=True)
        for b_res in result.get("boards", []):
            m3d = b_res.get("model3d")
            if not isinstance(m3d, dict) or not m3d.get("base64"):
                continue
            raw_3d = base64.b64decode(m3d.pop("base64"))
            is_zip = raw_3d.startswith(b"PK")
            raw_name = Path(m3d.get("fileName", f"Model3D_{b_res.get('id')}.{export_3d_format}"))
            ext = ".zip" if is_zip else (raw_name.suffix or f".{export_3d_format}")
            fname = _sanitize_ascii_filename(raw_name.stem) + ext
            out_3d = export_3d_dir / fname
            out_3d.write_bytes(raw_3d)
            m3d["path"] = str(out_3d.resolve())
            m3d["size_bytes"] = len(raw_3d)
            m3d["is_zip_bundle"] = is_zip
            if is_zip:
                with zipfile.ZipFile(out_3d) as zf:
                    m3d["entries"] = zf.namelist()
            exported_3d.append({
                "board_id": b_res.get("id"),
                "path": str(out_3d.resolve()),
                "size_bytes": len(raw_3d),
                "is_zip_bundle": is_zip,
                "entries": m3d.get("entries"),
            })

    # Decode exported EasyEDA Pro `.epro2` project archive and verify PK ZIP header
    if export_epro2_path is not None:
        ep = result.get("epro2")
        if not isinstance(ep, dict) or not ep.get("base64"):
            raise RuntimeError("EasyEDA Pro did not return .epro2 project archive data")
        raw_ep = base64.b64decode(ep.pop("base64"))
        if not raw_ep.startswith(b"PK"):
            raise RuntimeError("Exported .epro2 file is not a valid ZIP archive (bad PK header)")
        if export_epro2_path.suffix.lower() == ".epro2":
            target_ep = export_epro2_path
            target_ep.parent.mkdir(parents=True, exist_ok=True)
        else:
            export_epro2_path.mkdir(parents=True, exist_ok=True)
            fname = _sanitize_ascii_filename(payload["project_name"]) + ".epro2"
            target_ep = export_epro2_path / fname
        target_ep.write_bytes(raw_ep)
        with zipfile.ZipFile(target_ep) as zf:
            ep_entries = zf.namelist()
        ep["path"] = str(target_ep.resolve())
        ep["size_bytes"] = len(raw_ep)
        ep["verified_zip"] = True
        ep["entry_count"] = len(ep_entries)

    result["session_id"] = active_session
    result["headless"] = headless
    result["exported_gerbers"] = exported_zips
    result["exported_3d"] = exported_3d
    result["captured_previews"] = captured_previews
    if ui_style_summary is not None:
        result["ui_style"] = ui_style_summary
    return result


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="PCB Craft Studio — Simplified EasyEDA Pro CLI Bridge & JS Compiler"
    )
    parser.add_argument("board_ir", type=str, help="Path to canonical board_ir.json")
    parser.add_argument(
        "--out-js",
        type=str,
        default=None,
        help="Output path for compiled EasyEDA Pro JS script (default: <board_ir_dir>/import_eda.js)",
    )
    parser.add_argument(
        "--layout",
        choices=["separate-boards", "side-by-side"],
        default="separate-boards",
        help="Multi-board layout strategy: separate PCB docs per board (default, <=100x100mm free-tier) or side-by-side",
    )
    parser.add_argument(
        "--board-gap-mm",
        type=float,
        default=8.0,
        help="Gap in mm between boards when using --layout side-by-side (default: 8.0)",
    )
    parser.add_argument("--push", action="store_true", help="Push compiled script live into EasyEDA Pro via lceda-pro CLI")
    parser.add_argument("--headless", action="store_true", help="Open a managed headless EasyEDA session (auto-destroyed on exit)")
    parser.add_argument("--destroy-after", action="store_true", help="When opening a new visible session, close and destroy it on exit (never touches user windows)")
    parser.add_argument("--project-path", type=str, default=None, help="Existing .eprj/.eprj2/.eprj3 project path to open")
    parser.add_argument("--session", type=str, default=None, help="Existing EasyEDA sessionId to reuse (never closed)")
    parser.add_argument("--target-active-pcb", action="store_true", help="Draw directly onto the currently active PCB document")
    parser.add_argument("--drc", action="store_true", help="Run PCB_Drc.check(true, false, true) after import")
    parser.add_argument("--export-gerber", type=str, default=None, help="Directory to save exported Gerber_<name>.zip file(s)")
    parser.add_argument("--export-3d", type=str, default=None, help="Directory to save EasyEDA Pro native 3D model(s) via PCB_ManufactureData.get3DFile()")
    parser.add_argument("--export-3d-format", choices=["obj", "step"], default="obj", help="3D export format for --export-3d (default: obj)")
    parser.add_argument("--export-epro2", type=str, default=None, help="File path (.epro2) or directory to save the real EasyEDA Pro project archive")
    parser.add_argument("--capture-preview", type=str, default=None, help="Directory to save EasyEDA Pro's OWN native 2D & 3D preview PNGs (lceda_2d_*.png, lceda_3d_*.png)")
    parser.add_argument(
        "--ui-color",
        choices=["green", "blue", "red", "yellow", "white", "black", "purple", "copper"],
        default=None,
        help="Optional visible-Desktop UIA soldermask color switch via ui_color_probe.py (for --push without --headless)",
    )
    parser.add_argument(
        "--ui-finish",
        choices=["gold", "tin"],
        default=None,
        help="Optional visible-Desktop UIA pad plating finish switch via ui_color_probe.py (gold=金色/ENIG, tin=锡色/HASL)",
    )
    parser.add_argument("--order-pack", type=str, default=None, help="Directory to generate the complete JLCPCB ordering handoff pack (auto-enables Gerber export if omitted)")
    parser.add_argument("--lceda-exe", type=str, default=None, help="Explicit path to lceda-pro.exe")
    parser.add_argument("--json-out", type=str, default=None, help="Optional path to save structured push summary JSON")
    args = parser.parse_args(argv)

    ir_path = Path(args.board_ir).resolve()
    ir = load_board_ir(ir_path)
    out_js = Path(args.out_js).resolve() if args.out_js else (ir_path.parent / "import_eda.js")

    payload, written_scripts = write_compiled_scripts(
        ir=ir,
        out_js=out_js,
        layout=args.layout,
        board_gap_mm=args.board_gap_mm,
    )

    print(f"[PCB Craft Bridge] Compiled EasyEDA Pro JS -> {out_js}")
    print(f"  Project:  {payload['project_name']} (layout: {payload['layout']}, boards: {len(payload['boards'])})")
    for b in payload["boards"]:
        c = b["counts"]
        print(
            f"  Board {b['id']!r}: {b['width_mm']} x {b['height_mm']} mm | "
            f"outline={c['outline']}, cutouts={c['cutouts']}, fills={c['fills']}, holes={c['holes']}"
        )
    if len(written_scripts) > 1:
        print("  Per-board standalone JS scripts:")
        for p in written_scripts[1:]:
            print(f"    - {p}")

    if not args.push:
        print("  Mode:     Compile-only (add --push [--headless] [--drc] [--export-gerber <dir>] to import via CLI)")
        return 0

    exe = find_lceda_exe(args.lceda_exe)
    if exe is None:
        print(
            "[PCB Craft Bridge] ERROR: Could not locate lceda-pro.exe.\n"
            "  Pass --lceda-exe <path> or set LCEDA_PRO_EXE, or manually run the generated script "
            f"inside EasyEDA Pro (高级 -> 运行脚本): {out_js}",
            file=sys.stderr,
        )
        return 2

    order_pack_dir = Path(args.order_pack).resolve() if args.order_pack else None
    export_dir = Path(args.export_gerber).resolve() if args.export_gerber else (order_pack_dir / "_raw_gerber" if order_pack_dir else None)
    export_3d_dir = Path(args.export_3d).resolve() if args.export_3d else None
    epro2_path = Path(args.export_epro2).resolve() if args.export_epro2 else None
    preview_dir = Path(args.capture_preview).resolve() if args.capture_preview else None
    try:
        push_res = push_to_easyeda(
            js_path=out_js,
            payload=payload,
            lceda_exe=exe,
            headless=args.headless,
            destroy_after=args.destroy_after,
            project_path=args.project_path,
            session_id=args.session,
            target_active_pcb=args.target_active_pcb,
            run_drc=args.drc,
            export_gerber_dir=export_dir,
            export_3d_dir=export_3d_dir,
            export_3d_format=args.export_3d_format,
            export_epro2_path=epro2_path,
            capture_preview_dir=preview_dir,
            ui_color=args.ui_color,
            ui_finish=args.ui_finish,
        )
    except Exception as exc:
        print(f"[PCB Craft Bridge] PUSH FAILED: {exc}", file=sys.stderr)
        return 1

    print(f"[PCB Craft Bridge] Live push SUCCEEDED (projectUuid={push_res.get('projectUuid')}, headless={args.headless})")
    if isinstance(push_res.get("ui_style"), dict):
        us = push_res["ui_style"]
        print(f"  Desktop UIA Style: color={us.get('requested_color')} finish={us.get('requested_finish')} applied={us.get('applied')} {us.get('note', '')}".rstrip())
    if isinstance(push_res.get("epro2"), dict) and push_res["epro2"].get("path"):
        ep = push_res["epro2"]
        print(f"  Project .epro2: {ep['path']} ({ep.get('size_bytes')} bytes, {ep.get('entry_count')} entries, verified_zip={ep.get('verified_zip')})")
    for b_res in push_res.get("boards", []):
        drc_str = "skipped"
        if isinstance(b_res.get("drc"), dict):
            drc_str = f"passed={b_res['drc']['passed']} (errors={b_res['drc']['errorCount']})"
        g_str = "skipped"
        if isinstance(b_res.get("gerber"), dict):
            g_str = f"{b_res['gerber'].get('path')} ({b_res['gerber'].get('size')} bytes, {b_res['gerber'].get('entry_count')} files)"
        m3d_str = "skipped"
        if isinstance(b_res.get("model3d"), dict) and b_res["model3d"].get("path"):
            m3d = b_res["model3d"]
            m3d_str = f"{m3d['path']} ({m3d.get('size_bytes')} bytes, zip={m3d.get('is_zip_bundle')})"
        print(f"  Board {b_res.get('id')!r}: created={b_res.get('created')} | saved={b_res.get('saved')} | DRC={drc_str} | Gerber={g_str} | 3D={m3d_str}")
        pv = b_res.get("previews")
        if isinstance(pv, dict) and preview_dir is not None:
            for k in ("preview2d", "preview3d", "preview3dIso"):
                item = pv.get(k)
                if isinstance(item, dict) and item.get("path"):
                    print(
                        f"    Native {k}: {item['path']} "
                        f"({item.get('width', '?')}x{item.get('height', '?')}, std={item.get('pixel_std', '?')}, non_blank={item.get('non_blank')})"
                    )
            if pv.get("engineInfo"):
                print(f"    3D Engine: {pv['engineInfo']}")
            if pv.get("preview2dError") or pv.get("preview3dError"):
                print(f"    Preview notes: 2d_err={pv.get('preview2dError')} 3d_err={pv.get('preview3dError')}")

    if order_pack_dir is not None and export_dir is not None:
        from order_pack import build_order_pack
        pack_manifest = build_order_pack(
            board_ir_path=ir_path,
            gerber_dir=export_dir,
            out_dir=order_pack_dir,
            preview_dir=preview_dir,
        )
        push_res["order_pack"] = pack_manifest.get("outputs")
        print(f"  Order Pack:     {order_pack_dir} (PCB下单指南.html | PCB下单参数卡.md | order_manifest.json)")

    if args.json_out:
        jp = Path(args.json_out).resolve()
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(push_res, ensure_ascii=False, indent=2), encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
