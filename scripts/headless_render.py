"""
PCB Craft Studio — Standalone Headless True-Color JLCPCB 2D/3D Renderer & Animation Exporter

Zero browser, zero EasyEDA Pro required.
Supports BOTH:
  - Canonical `board_ir.json` (1-board 2D art PCBs AND multi-board 3D `standee_base` / `cross_3d` assemblies)
  - Direct factory `Gerber_*.zip` archives (RS-274X `.GTL/.GBL/.GTS/.GBS/.GTO/.GBO/.GKO` + Excellon `.DRL`)

CLI:
    python scripts/headless_render.py <board_ir.json OR Gerber.zip> \
      --out-dir <dir> \
      [--soldermask red|green|blue|black|matte_black|white|purple|pink] \
      [--finish ENIG|HASL] \
      [--views 2d_top,2d_bottom,3d_iso] \
      [--color-matrix] \
      [--export-anim mp4|gif|both] \
      [--anim-fps 30] [--anim-sec 4.5] [--width 1280]
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from schema import load_board_ir


# ---------------------------------------------------------------------------
# Material Calibration Loader (`config/pcb_materials.json`)
# ---------------------------------------------------------------------------

DEFAULT_MATERIALS_PATH = Path(__file__).resolve().parent.parent / "config" / "pcb_materials.json"


def load_materials(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else DEFAULT_MATERIALS_PATH
    if not p.exists():
        raise FileNotFoundError(f"Material calibration file not found: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Unified Board Layer Stack Representation (for both IR & Gerber ZIP inputs)
# ---------------------------------------------------------------------------

@dataclass
class BoardLayerStack:
    board_id: str
    board_name: str
    width_mm: float
    height_mm: float
    thickness_mm: float
    transform_3d: dict[str, Any]
    alpha: np.ndarray            # (H, W) float32 [0..1]
    top_copper: np.ndarray       # (H, W) float32 [0..1] (masked copper under soldermask)
    top_gold: np.ndarray         # (H, W) float32 [0..1] (exposed copper + mask opening)
    top_silk: np.ndarray         # (H, W) float32 [0..1]
    top_bare: np.ndarray         # (H, W) float32 [0..1] (mask opening without copper)
    bottom_copper: np.ndarray
    bottom_gold: np.ndarray
    bottom_silk: np.ndarray
    bottom_bare: np.ndarray


# ---------------------------------------------------------------------------
# Mode A: Compile `board_ir.json` -> List[BoardLayerStack]
# ---------------------------------------------------------------------------

def _poly_to_px(ring: list[list[float]], scale: float, h_px: int) -> np.ndarray:
    pts = [[int(round(float(x) * scale)), int(round(h_px - float(y) * scale))] for x, y in ring]
    return np.array(pts, dtype=np.int32)


def _fill_poly_dicts(mask: np.ndarray, poly_dicts: list[dict[str, Any]], scale: float, h_px: int):
    for d in poly_dicts or []:
        outer = d.get("outer", [])
        if len(outer) < 3:
            continue
        cv2.fillPoly(mask, [_poly_to_px(outer, scale, h_px)], 255, lineType=cv2.LINE_AA)
        for hole in d.get("holes", []):
            if len(hole) >= 3:
                cv2.fillPoly(mask, [_poly_to_px(hole, scale, h_px)], 0, lineType=cv2.LINE_AA)


def load_scene_from_ir(
    ir_path: str | Path,
    px_per_mm_cap: float = 16.0,
) -> tuple[str, str, str, str, list[BoardLayerStack]]:
    """
    Load canonical `board_ir.json` into (project_name, assembly_mode, default_mask, default_finish, boards[]).
    """
    ir = load_board_ir(ir_path)
    mfg = ir["manufacturing"]
    thickness = float(mfg.get("thickness_mm", 1.6))
    default_mask = str(mfg.get("soldermask", "green"))
    default_finish = str(mfg.get("finish", "ENIG"))
    assembly_mode = str(ir.get("assembly", {}).get("mode", "single_2d"))
    proj_name = str(ir.get("project_name", Path(ir_path).stem))

    stacks: list[BoardLayerStack] = []
    for b in ir["boards"]:
        bw = float(b["width_mm"])
        bh = float(b["height_mm"])
        scale = max(8.0, min(px_per_mm_cap, 1150.0 / max(bw, bh, 1.0)))
        W = max(64, int(round(bw * scale)))
        H = max(64, int(round(bh * scale)))

        solid_u8 = np.zeros((H, W), dtype=np.uint8)
        cv2.fillPoly(solid_u8, [_poly_to_px(b["outline"], scale, H)], 255, lineType=cv2.LINE_AA)
        for cut in b.get("cutouts", []):
            ring = cut["outer"] if isinstance(cut, dict) else cut
            if len(ring) >= 3:
                cv2.fillPoly(solid_u8, [_poly_to_px(ring, scale, H)], 0, lineType=cv2.LINE_AA)
        for h in b.get("holes", []):
            cx = int(round(float(h["cx"]) * scale))
            cy = int(round(H - float(h["cy"]) * scale))
            r_px = max(1, int(round(float(h["diameter_mm"]) * 0.5 * scale)))
            cv2.circle(solid_u8, (cx, cy), r_px, 0, -1, lineType=cv2.LINE_AA)

        layers = b.get("layers", {})

        def _rast(key: str) -> np.ndarray:
            m = np.zeros((H, W), dtype=np.uint8)
            _fill_poly_dicts(m, layers.get(key, []), scale, H)
            return m.astype(np.float32) / 255.0

        stacks.append(
            BoardLayerStack(
                board_id=str(b["id"]),
                board_name=str(b.get("name", b["id"])),
                width_mm=bw,
                height_mm=bh,
                thickness_mm=thickness,
                transform_3d=dict(b.get("transform_3d", {})),
                alpha=solid_u8.astype(np.float32) / 255.0,
                top_copper=_rast("top_copper"),
                top_gold=_rast("top_gold"),
                top_silk=_rast("top_silk"),
                top_bare=_rast("top_bare"),
                bottom_copper=_rast("bottom_copper"),
                bottom_gold=_rast("bottom_gold"),
                bottom_silk=_rast("bottom_silk"),
                bottom_bare=_rast("bottom_bare"),
            )
        )

    return proj_name, assembly_mode, default_mask, default_finish, stacks


# ---------------------------------------------------------------------------
# Mode B: Clean-Room RS-274X Gerber + Excellon ZIP Parser
# ---------------------------------------------------------------------------

_RE_FS = re.compile(r"%FS([LT])([AI])X(\d)(\d)Y(\d)(\d)\*%")
_RE_AD = re.compile(r"%ADD(\d+)([A-Z]),([^*]+)\*%")
_RE_COORD = re.compile(r"([XYIJ])([+-]?\d+)")


def _parse_gerber_num(s: str, int_d: int, dec_d: int, zero_omit: str, unit_scale: float) -> float:
    sign = -1.0 if s.startswith("-") else 1.0
    digits = s.lstrip("+-")
    if zero_omit == "T":
        total = int_d + dec_d
        digits = digits.ljust(total, "0")
    val = int(digits) / float(10 ** dec_d)
    return sign * val * unit_scale


def _interpolate_arc(
    x0: float, y0: float, x1: float, y1: float, i_off: float, j_off: float, cw: bool
) -> list[tuple[float, float]]:
    cx, cy = x0 + i_off, y0 + j_off
    r = math.hypot(x0 - cx, y0 - cy)
    if r < 1e-6:
        return [(x1, y1)]
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    if cw:
        if a1 >= a0:
            a1 -= 2.0 * math.pi
        if abs(x1 - x0) < 1e-5 and abs(y1 - y0) < 1e-5:
            a1 = a0 - 2.0 * math.pi
    else:
        if a1 <= a0:
            a1 += 2.0 * math.pi
        if abs(x1 - x0) < 1e-5 and abs(y1 - y0) < 1e-5:
            a1 = a0 + 2.0 * math.pi
    sweep = abs(a1 - a0)
    steps = max(6, int(math.ceil(sweep / (math.pi / 18.0))))
    return [
        (cx + r * math.cos(a0 + (a1 - a0) * k / steps), cy + r * math.sin(a0 + (a1 - a0) * k / steps))
        for k in range(1, steps + 1)
    ]


def parse_rs274x_layer(text: str) -> dict[str, Any]:
    """
    Parse an RS-274X Gerber file into exact millimeter primitives:
      - regions: list of (polarity_dark: bool, pts: list[(x, y)])
      - strokes: list of (polarity_dark: bool, width_mm: float, pts: list[(x, y)])
      - flashes: list of (polarity_dark: bool, shape: str, params: tuple, x: float, y: float)
    """
    int_d, dec_d = 4, 5
    zero_omit = "L"
    unit_scale = 1.0  # mm default
    apertures: dict[int, tuple[str, tuple[float, ...]]] = {}
    cur_ap = 10
    cur_interp = "G01"
    polarity_dark = True
    in_region = False

    cur_x, cur_y = 0.0, 0.0
    cur_d = 2

    regions: list[tuple[bool, list[tuple[float, float]]]] = []
    strokes: list[tuple[bool, float, list[tuple[float, float]]]] = []
    flashes: list[tuple[bool, str, tuple[float, ...], float, float]] = []

    reg_pts: list[tuple[float, float]] = []
    stroke_pts: list[tuple[float, float]] = []
    stroke_w = 0.254

    def _flush_region():
        nonlocal reg_pts
        if len(reg_pts) >= 3:
            regions.append((polarity_dark, reg_pts))
        reg_pts = []

    def _flush_stroke():
        nonlocal stroke_pts
        if len(stroke_pts) >= 2:
            strokes.append((polarity_dark, stroke_w, stroke_pts))
        stroke_pts = []

    # Normalize line breaks and tokenize on '*' while preserving extended '%...*%' blocks
    raw = text.replace("\r", "\n")
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("G04"):
            continue

        if s.startswith("%"):
            m_fs = _RE_FS.search(s)
            if m_fs:
                zero_omit = m_fs.group(1)
                int_d = int(m_fs.group(3))
                dec_d = int(m_fs.group(4))
                continue
            if "%MOMM*%" in s:
                unit_scale = 1.0
                continue
            if "%MOIN*%" in s:
                unit_scale = 25.4
                continue
            if "%LPC*%" in s:
                _flush_stroke()
                _flush_region()
                polarity_dark = False
                continue
            if "%LPD*%" in s:
                _flush_stroke()
                _flush_region()
                polarity_dark = True
                continue
            m_ad = _RE_AD.search(s)
            if m_ad:
                code = int(m_ad.group(1))
                shape = m_ad.group(2)
                raw_params = m_ad.group(3).split("X")
                pvals = tuple(float(v) * unit_scale for v in raw_params if v)
                apertures[code] = (shape, pvals)
                continue
            continue

        for cmd in s.split("*"):
            c = cmd.strip()
            if not c or c.startswith("G04") or c == "M02":
                continue

            if c.startswith("G36"):
                _flush_stroke()
                in_region = True
                reg_pts = []
                c = c[3:]
                if not c:
                    continue
            if c.startswith("G37"):
                _flush_region()
                in_region = False
                c = c[3:]
                if not c:
                    continue

            # Aperture selection (`G54D10` or `D10`)
            m_ap = re.match(r"^(?:G54)?D(\d+)$", c)
            if m_ap and int(m_ap.group(1)) >= 10:
                _flush_stroke()
                cur_ap = int(m_ap.group(1))
                ap_info = apertures.get(cur_ap)
                stroke_w = ap_info[1][0] if (ap_info and ap_info[1]) else 0.254
                continue

            if c.startswith("G01"):
                cur_interp = "G01"
                c = c[3:]
            elif c.startswith("G02"):
                cur_interp = "G02"
                c = c[3:]
            elif c.startswith("G03"):
                cur_interp = "G03"
                c = c[3:]
            elif c in ("G74", "G75", "G70", "G71", "G90", "G91"):
                if c == "G70":
                    unit_scale = 25.4
                elif c == "G71":
                    unit_scale = 1.0
                continue

            # Parse coordinates + D01/D02/D03 operation
            m_d = re.search(r"D0([123])$", c)
            op = int(m_d.group(1)) if m_d else cur_d
            coords = dict(_RE_COORD.findall(c))
            if not coords and not m_d:
                continue

            nx = _parse_gerber_num(coords["X"], int_d, dec_d, zero_omit, unit_scale) if "X" in coords else cur_x
            ny = _parse_gerber_num(coords["Y"], int_d, dec_d, zero_omit, unit_scale) if "Y" in coords else cur_y
            i_off = _parse_gerber_num(coords["I"], int_d, dec_d, zero_omit, unit_scale) if "I" in coords else 0.0
            j_off = _parse_gerber_num(coords["J"], int_d, dec_d, zero_omit, unit_scale) if "J" in coords else 0.0

            if in_region:
                if op == 2:
                    _flush_region()
                    reg_pts = [(nx, ny)]
                elif op == 1:
                    if not reg_pts:
                        reg_pts = [(cur_x, cur_y)]
                    if cur_interp in ("G02", "G03") and (abs(i_off) > 1e-9 or abs(j_off) > 1e-9):
                        reg_pts.extend(_interpolate_arc(cur_x, cur_y, nx, ny, i_off, j_off, cw=(cur_interp == "G02")))
                    else:
                        reg_pts.append((nx, ny))
            else:
                if op == 2:
                    _flush_stroke()
                    stroke_pts = [(nx, ny)]
                elif op == 1:
                    if not stroke_pts:
                        stroke_pts = [(cur_x, cur_y)]
                    if cur_interp in ("G02", "G03") and (abs(i_off) > 1e-9 or abs(j_off) > 1e-9):
                        stroke_pts.extend(_interpolate_arc(cur_x, cur_y, nx, ny, i_off, j_off, cw=(cur_interp == "G02")))
                    else:
                        stroke_pts.append((nx, ny))
                elif op == 3:
                    _flush_stroke()
                    ap_shape, ap_params = apertures.get(cur_ap, ("C", (0.254,)))
                    flashes.append((polarity_dark, ap_shape, ap_params, nx, ny))

            cur_x, cur_y, cur_d = nx, ny, op

    _flush_region()
    _flush_stroke()
    return {"regions": regions, "strokes": strokes, "flashes": flashes}


def parse_excellon_drl(text: str) -> list[tuple[float, float, float]]:
    """Parse Excellon drill file into list of (x_mm, y_mm, diameter_mm)."""
    unit_scale = 1.0  # mm default
    tools: dict[str, float] = {}
    cur_tool = ""
    holes: list[tuple[float, float, float]] = []
    # Default EasyEDA Pro Excellon metric format is 3.3 (or explicit decimals)
    dec_d = 3

    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(";"):
            continue
        if s.startswith("METRIC"):
            unit_scale = 1.0
            if "000.000" in s:
                dec_d = 3
            elif "0000.00" in s:
                dec_d = 2
            continue
        if s.startswith("INCH"):
            unit_scale = 25.4
            dec_d = 4
            continue
        m_tool_def = re.match(r"^(T\d+)C([\d.]+)", s)
        if m_tool_def:
            tools[m_tool_def.group(1)] = float(m_tool_def.group(2)) * unit_scale
            continue
        m_tool_sel = re.match(r"^(T\d+)$", s)
        if m_tool_sel:
            cur_tool = m_tool_sel.group(1)
            continue
        m_xy = re.match(r"^X([+-]?[\d.]+)Y([+-]?[\d.]+)", s)
        if m_xy and cur_tool in tools:
            xs, ys = m_xy.group(1), m_xy.group(2)
            x = (float(xs) if "." in xs else int(xs) / float(10 ** dec_d)) * unit_scale
            y = (float(ys) if "." in ys else int(ys) / float(10 ** dec_d)) * unit_scale
            holes.append((x, y, tools[cur_tool]))
    return holes


def _rasterize_gerber_layer(
    parsed: dict[str, Any] | None,
    minx: float,
    miny: float,
    scale: float,
    W: int,
    H: int,
) -> np.ndarray:
    mask = np.zeros((H, W), dtype=np.uint8)
    if not parsed:
        return mask.astype(np.float32)

    def _pt(x: float, y: float) -> list[int]:
        return [int(round((x - minx) * scale)), int(round(H - (y - miny) * scale))]

    for dark, pts in parsed["regions"]:
        arr = np.array([_pt(x, y) for x, y in pts], dtype=np.int32)
        cv2.fillPoly(mask, [arr], 255 if dark else 0, lineType=cv2.LINE_AA)

    for dark, width_mm, pts in parsed["strokes"]:
        arr = np.array([_pt(x, y) for x, y in pts], dtype=np.int32)
        thick = max(1, int(round(width_mm * scale)))
        cv2.polylines(mask, [arr], isClosed=False, color=255 if dark else 0, thickness=thick, lineType=cv2.LINE_AA)

    for dark, shape, params, fx, fy in parsed["flashes"]:
        px, py = _pt(fx, fy)
        col = 255 if dark else 0
        if shape == "C" and params:
            r = max(1, int(round(params[0] * 0.5 * scale)))
            cv2.circle(mask, (px, py), r, col, -1, lineType=cv2.LINE_AA)
        elif shape in ("R", "O") and len(params) >= 2:
            hw = max(1, int(round(params[0] * 0.5 * scale)))
            hh = max(1, int(round(params[1] * 0.5 * scale)))
            cv2.rectangle(mask, (px - hw, py - hh), (px + hw, py + hh), col, -1)

    return mask.astype(np.float32) / 255.0


def load_scene_from_gerber_zip(
    zip_path: str | Path,
    thickness_mm: float = 1.6,
    px_per_mm_cap: float = 16.0,
) -> tuple[str, str, str, str, list[BoardLayerStack]]:
    """
    Parse a real factory `Gerber_*.zip` archive directly into a physically accurate
    `BoardLayerStack` with exact boolean derivation of:
      - `alpha` (outer `.GKO` contour minus interior `.GKO` cutouts minus `.DRL` holes)
      - `top_gold = GTL & GTS`, `top_copper = GTL & ~GTS`, `top_bare = ~GTL & GTS`, `top_silk = GTO & ~GTS`
      - same for bottom layers (`GBL`, `GBS`, `GBO`).
    """
    zp = Path(zip_path)
    layers_raw: dict[str, str] = {}
    drills_raw: list[str] = []

    with zipfile.ZipFile(zp, "r") as zf:
        for name in zf.namelist():
            up = name.upper()
            if up.endswith((".GKO", ".GM1", ".GML")):
                layers_raw["GKO"] = zf.read(name).decode("utf-8", errors="ignore")
            elif up.endswith(".GTL"):
                layers_raw["GTL"] = zf.read(name).decode("utf-8", errors="ignore")
            elif up.endswith(".GBL"):
                layers_raw["GBL"] = zf.read(name).decode("utf-8", errors="ignore")
            elif up.endswith(".GTS"):
                layers_raw["GTS"] = zf.read(name).decode("utf-8", errors="ignore")
            elif up.endswith(".GBS"):
                layers_raw["GBS"] = zf.read(name).decode("utf-8", errors="ignore")
            elif up.endswith(".GTO"):
                layers_raw["GTO"] = zf.read(name).decode("utf-8", errors="ignore")
            elif up.endswith(".GBO"):
                layers_raw["GBO"] = zf.read(name).decode("utf-8", errors="ignore")
            elif up.endswith(".DRL"):
                drills_raw.append(zf.read(name).decode("utf-8", errors="ignore"))

    if "GKO" not in layers_raw:
        raise ValueError(f"Gerber ZIP missing board outline (.GKO/.GM1/.GML): {zp}")

    parsed = {k: parse_rs274x_layer(v) for k, v in layers_raw.items()}
    gko = parsed["GKO"]

    # Collect all closed loops from GKO (both stroke polylines and region fills)
    loops: list[list[tuple[float, float]]] = []
    for _, _, pts in gko["strokes"]:
        if len(pts) >= 3:
            loops.append(pts)
    for _, pts in gko["regions"]:
        if len(pts) >= 3:
            loops.append(pts)

    if not loops:
        raise ValueError(f"No valid board outline loops found in GKO of {zp}")

    def _loop_area(pts: list[tuple[float, float]]) -> float:
        s = 0.0
        n = len(pts)
        for i in range(n):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % n]
            s += x1 * y2 - x2 * y1
        return abs(0.5 * s)

    loops.sort(key=_loop_area, reverse=True)
    outer_loop = loops[0]
    cutout_loops = loops[1:]

    xs = [p[0] for p in outer_loop]
    ys = [p[1] for p in outer_loop]
    minx, maxx = min(xs), max(xs)
    miny, maxy = min(ys), max(ys)
    bw = round(maxx - minx, 2)
    bh = round(maxy - miny, 2)

    scale = max(8.0, min(px_per_mm_cap, 1200.0 / max(bw, bh, 1.0)))
    W = max(64, int(round(bw * scale)))
    H = max(64, int(round(bh * scale)))

    def _to_px(pts: list[tuple[float, float]]) -> np.ndarray:
        return np.array([[int(round((x - minx) * scale)), int(round(H - (y - miny) * scale))] for x, y in pts], dtype=np.int32)

    solid_u8 = np.zeros((H, W), dtype=np.uint8)
    cv2.fillPoly(solid_u8, [_to_px(outer_loop)], 255, lineType=cv2.LINE_AA)
    for cl in cutout_loops:
        if _loop_area(cl) > 0.1:
            cv2.fillPoly(solid_u8, [_to_px(cl)], 0, lineType=cv2.LINE_AA)

    for drl_txt in drills_raw:
        for hx, hy, hd in parse_excellon_drl(drl_txt):
            cx = int(round((hx - minx) * scale))
            cy = int(round(H - (hy - miny) * scale))
            r_px = max(1, int(round(hd * 0.5 * scale)))
            cv2.circle(solid_u8, (cx, cy), r_px, 0, -1, lineType=cv2.LINE_AA)

    alpha = solid_u8.astype(np.float32) / 255.0

    gtl = _rasterize_gerber_layer(parsed.get("GTL"), minx, miny, scale, W, H)
    gts = _rasterize_gerber_layer(parsed.get("GTS"), minx, miny, scale, W, H)
    gto = _rasterize_gerber_layer(parsed.get("GTO"), minx, miny, scale, W, H)
    gbl = _rasterize_gerber_layer(parsed.get("GBL"), minx, miny, scale, W, H)
    gbs = _rasterize_gerber_layer(parsed.get("GBS"), minx, miny, scale, W, H)
    gbo = _rasterize_gerber_layer(parsed.get("GBO"), minx, miny, scale, W, H)

    # Exact physical PCB boolean craft layer derivation from factory Gerbers
    top_gold = np.clip(gtl * gts, 0.0, 1.0)
    top_copper = np.clip(gtl * (1.0 - gts), 0.0, 1.0)
    top_bare = np.clip((1.0 - gtl) * gts, 0.0, 1.0)
    top_silk = np.clip(gto * (1.0 - gts), 0.0, 1.0)

    bot_gold = np.clip(gbl * gbs, 0.0, 1.0)
    bot_copper = np.clip(gbl * (1.0 - gbs), 0.0, 1.0)
    bot_bare = np.clip((1.0 - gbl) * gbs, 0.0, 1.0)
    bot_silk = np.clip(gbo * (1.0 - gbs), 0.0, 1.0)

    proj_name = zp.stem.replace("Gerber_", "")
    stack = BoardLayerStack(
        board_id="gerber_main",
        board_name=proj_name,
        width_mm=bw,
        height_mm=bh,
        thickness_mm=thickness_mm,
        transform_3d={"pos_mm": [0.0, round(bh * 0.52, 2), 0.0], "rot_deg": [0.0, 0.0, 0.0], "explode_vec_mm": [0.0, 0.0, 0.0]},
        alpha=alpha,
        top_copper=top_copper,
        top_gold=top_gold,
        top_silk=top_silk,
        top_bare=top_bare,
        bottom_copper=bot_copper,
        bottom_gold=bot_gold,
        bottom_silk=bot_silk,
        bottom_bare=bot_bare,
    )
    return proj_name, "single_2d", "blue", "ENIG", [stack]


# ---------------------------------------------------------------------------
# Calibrated Material Surface Synthesizer & Linear PBR Lighting
# ---------------------------------------------------------------------------

def synthesize_face_maps(
    board: BoardLayerStack,
    materials: dict[str, Any],
    soldermask: str,
    finish: str,
    side: str = "top",
    mirror_x: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    Combine a `BoardLayerStack` + calibrated `config/pcb_materials.json` profile into:
      - albedo: (H, W, 3) float32 sRGB [0..1]
      - mat:    (H, W, 4) float32 [metallic, roughness, height, clearcoat]
      - alpha:  (H, W) float32 [0..1]
      - gx, gy: (H, W) float32 bump relief + micro-bevel gradients
    """
    sm = materials["soldermasks"][soldermask]
    fin = materials["finishes"][finish]
    bare_cfg = materials["bare_fr4"]

    base_rgb = np.array(sm["mask_no_copper_rgb"], dtype=np.float32) / 255.0
    cop_rgb = np.array(sm["mask_over_copper_rgb"], dtype=np.float32) / 255.0
    silk_rgb = np.array(sm["silk_rgb"], dtype=np.float32) / 255.0
    gold_rgb = np.array(fin["finish_base_rgb"], dtype=np.float32) / 255.0
    bare_rgb = np.array(bare_cfg["rgb"], dtype=np.float32) / 255.0

    mask_rough = float(sm["roughness"])
    mask_cc = float(sm["clearcoat_gloss"])
    weave_s = float(sm["weave_strength"])
    cop_relief = float(sm["copper_relief_strength"])

    alpha = board.alpha[:, ::-1].copy() if mirror_x else board.alpha
    f_cop = (board.top_copper if side == "top" else board.bottom_copper)
    f_gold = (board.top_gold if side == "top" else board.bottom_gold)
    f_silk = (board.top_silk if side == "top" else board.bottom_silk)
    f_bare = (board.top_bare if side == "top" else board.bottom_bare)
    if mirror_x:
        f_cop = f_cop[:, ::-1]
        f_gold = f_gold[:, ::-1]
        f_silk = f_silk[:, ::-1]
        f_bare = f_bare[:, ::-1]

    H, W = alpha.shape
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    weave = weave_s * (np.sin(xx * 0.85) * np.sin(yy * 0.85)) + (weave_s * 0.45) * np.cos((xx - yy) * 0.40)
    brushed = 0.022 * np.sin(xx * 0.08 + yy * 0.05) + 0.010 * np.cos(xx * 0.20 - yy * 0.13)

    albedo = np.empty((H, W, 3), dtype=np.float32)
    albedo[:] = base_rgb
    albedo += weave[:, :, None]

    mat = np.zeros((H, W, 4), dtype=np.float32)
    mat[:, :, 0] = 0.03
    mat[:, :, 1] = mask_rough
    mat[:, :, 2] = 0.22
    mat[:, :, 3] = mask_cc

    def _blend(cov: np.ndarray, col: np.ndarray, m_v: float, r_v: float, h_v: float, cc_v: float):
        c3 = cov[:, :, None]
        albedo[:] = albedo * (1.0 - c3) + col * c3
        mat[:, :, 0] = mat[:, :, 0] * (1.0 - cov) + m_v * cov
        mat[:, :, 1] = mat[:, :, 1] * (1.0 - cov) + r_v * cov
        mat[:, :, 2] = mat[:, :, 2] * (1.0 - cov) + h_v * cov
        mat[:, :, 3] = mat[:, :, 3] * (1.0 - cov) + cc_v * cov

    # 1. Copper under soldermask
    c_col = np.clip(cop_rgb[None, None, :] + weave[:, :, None] * 0.45, 0.0, 1.0)
    _blend(f_cop, c_col, 0.14, max(0.14, mask_rough - 0.08), 0.22 + 0.34 * cop_relief, min(0.95, mask_cc + 0.10))

    # 2. Bare FR4 substrate opening (no copper)
    b_weave = float(bare_cfg["weave_strength"]) * (np.sin(xx * 0.90) * np.sin(yy * 0.90))
    b_col = np.clip(bare_rgb[None, None, :] + b_weave[:, :, None], 0.0, 1.0)
    _blend(f_bare, b_col, 0.02, float(bare_cfg["roughness"]), 0.12, float(bare_cfg["clearcoat_gloss"]))

    # 3. Exposed Finish (ENIG 24K Gold / HASL Silver)
    g_col = np.clip(gold_rgb[None, None, :] + brushed[:, :, None], 0.0, 1.0)
    _blend(f_gold, g_col, float(fin["metallic"]), float(fin["roughness"]), 0.78, 0.32)

    # 4. Crisp Silkscreen Ink
    s_col = np.broadcast_to(silk_rgb[None, None, :], (H, W, 3))
    _blend(f_silk, s_col, 0.02, 0.56, 0.94, 0.18)

    albedo = np.clip(albedo, 0.0, 1.0)

    # Bump gradient + dedicated gold micro-bevel catchlight
    h_field = mat[:, :, 2] + cv2.GaussianBlur(f_gold, (5, 5), 1.0) * 0.45
    h_blur = cv2.GaussianBlur(h_field, (3, 3), 0.6)
    gx = cv2.Sobel(h_blur, cv2.CV_32F, 1, 0, ksize=3) * 0.52
    gy = cv2.Sobel(h_blur, cv2.CV_32F, 0, 1, ksize=3) * 0.52
    return albedo, mat, alpha, gx, gy


def _shade_pbr(
    alb_srgb: np.ndarray,
    metallic: np.ndarray,
    rough: np.ndarray,
    clearcoat: np.ndarray,
    N: np.ndarray,
    V: np.ndarray,
    fin_cfg: dict[str, Any],
) -> np.ndarray:
    """
    Photometrically calibrated studio PBR shader matched 1:1 to EasyEDA Pro v4.1.126:
      - Non-metallic soldermask diffuse gain is strictly capped <= 1.00 (no neon over-brightening!)
      - Neutral linear-below-0.90 soft-knee highlight rolloff preserves exact EasyEDA Pro RGBs
      - Metallic ENIG gold / HASL silver retains rich studio softbox specular & champagne gleam.
    """
    alb = np.power(np.clip(alb_srgb, 0.0, 1.0), 2.2)

    L1 = np.array([0.46, 0.74, 0.49], dtype=np.float32)
    L1 /= np.linalg.norm(L1)
    L1_spec_col = np.array([1.15, 1.10, 1.00], dtype=np.float32)

    L2 = np.array([-0.68, 0.44, -0.58], dtype=np.float32)
    L2 /= np.linalg.norm(L2)
    L2_spec_col = np.array([0.52, 0.65, 0.90], dtype=np.float32)

    L3 = np.array([-0.24, 0.30, 0.92], dtype=np.float32)
    L3 /= np.linalg.norm(L3)
    L3_spec_col = np.array([0.44, 0.43, 0.42], dtype=np.float32)

    hi_lin = np.power(np.array(fin_cfg["finish_highlight_rgb"], dtype=np.float32) / 255.0, 2.2) * 1.28
    sh_lin = np.power(np.array(fin_cfg["finish_shadow_rgb"], dtype=np.float32) / 255.0, 2.2)

    shininess = np.clip(2.0 / (rough * rough + 0.018) - 2.0, 10.0, 220.0)
    f0 = alb * metallic[:, None] + (1.0 - metallic[:, None]) * 0.032

    ndotv = np.clip(np.sum(N * V, axis=1), 0.0, 1.0)
    ref = 2.0 * ndotv[:, None] * N - V

    env_sky = np.clip(ref[:, 1] * 0.5 + 0.5, 0.0, 1.0)
    strip_pos = ref[:, 0] * 0.72 + ref[:, 1] * 0.58 + ref[:, 2] * 0.38
    sb_main = np.exp(-((strip_pos - 0.62) ** 2) / 0.075) * 1.75
    sb_cool = np.exp(-((ref[:, 0] + 0.52) ** 2 + (ref[:, 1] - 0.42) ** 2) * 5.2) * 0.82
    dark_card = np.exp(-((strip_pos + 0.22) ** 2) / 0.14)
    base_scale = 1.0 - 0.64 * dark_card

    env_col = (
        np.stack([0.06 + 0.14 * env_sky, 0.07 + 0.15 * env_sky, 0.09 + 0.18 * env_sky], axis=1) * base_scale[:, None]
        + sb_main[:, None] * hi_lin[None, :]
        + sb_cool[:, None] * np.array([0.58, 0.72, 0.98], dtype=np.float32)
    )

    fresnel = f0 + (1.0 - f0) * np.power(1.0 - ndotv, 4.5)[:, None]
    # Keep dielectric env reflection crisp & subtle while giving metallic gold full studio mirror depth
    env_weight = (1.0 - rough * 0.72)[:, None] * (0.08 + 0.92 * metallic[:, None])

    nl1 = np.clip(N @ L1, 0.0, 1.0)
    nl2 = np.clip(N @ L2, 0.0, 1.0)
    nl3 = np.clip(N @ L3, 0.0, 1.0)

    # Photometrically bounded diffuse lighting: flat front face ~= 0.96, peak strictly <= 1.00
    diff_gain = np.minimum(0.32 + 0.56 * nl1 + 0.22 * nl2 + 0.40 * nl3, 1.00)
    color = (
        alb * (1.0 - 0.80 * metallic[:, None]) * diff_gain[:, None]
        + sh_lin[None, :] * (metallic * (1.0 - dark_card * 0.28))[:, None] * 0.52
        + env_col * fresnel * env_weight
    )

    # Restrained enamel clearcoat sheen (zero milky lift on flat soldermask)
    cc_fresnel = 0.02 + 0.98 * np.power(1.0 - ndotv, 5.2)
    cc_env = (np.power(np.clip(sb_main * 0.45, 0.0, 1.0), 2.5) * 0.06 + sb_cool * 0.04) * clearcoat * (0.14 + 0.86 * cc_fresnel) * (1.0 - metallic * 0.75)
    color += cc_env[:, None] * np.array([0.96, 0.98, 1.0], dtype=np.float32)

    spec_tint = f0 * (1.0 - 0.35 * metallic[:, None]) + (hi_lin[None, :] * 0.48 + alb * 0.52) * (0.35 * metallic[:, None])
    for L, Lc, ndotl in ((L1, L1_spec_col, nl1), (L2, L2_spec_col, nl2), (L3, L3_spec_col, nl3)):
        H = L[None, :] + V
        H /= (np.linalg.norm(H, axis=1, keepdims=True) + 1e-6)
        ndoth = np.clip(np.sum(N * H, axis=1), 0.0, 1.0)
        spec = np.power(ndoth, shininess) * (0.04 + 1.28 * metallic) * (ndotl > 0.0)
        cc_spec = np.power(ndoth, 128.0) * clearcoat * 0.20 * (ndotl > 0.0) * (1.0 - metallic * 0.65)
        color += (spec_tint * spec[:, None] * 1.55 + cc_spec[:, None]) * Lc[None, :]

    # Color-preserving soft-knee highlight shoulder: exact 1:1 linear identity below 0.90,
    # smoothly compresses only hot metallic/clearcoat specular highlights above 0.90
    knee = 0.90
    over = np.maximum(color - knee, 0.0)
    color = np.where(color <= knee, color, knee + over / (1.0 + over / (1.0 - knee)))
    return np.clip(color, 0.0, 1.0)


# ---------------------------------------------------------------------------
# Output 1: Ultra-Crisp Orthographic Studio 2D Renders (`render_2d_top/bottom.png`)
# ---------------------------------------------------------------------------

def render_2d_canvas(
    boards: list[BoardLayerStack],
    materials: dict[str, Any],
    soldermask: str,
    finish: str,
    side: str = "top",
    canvas_w: int = 1280,
    canvas_h: int = 960,
) -> np.ndarray:
    mirror_x = (side == "bottom")
    fin_cfg = materials["finishes"][finish]

    yy, xx = np.mgrid[0:canvas_h, 0:canvas_w].astype(np.float32)
    dx = (xx - canvas_w * 0.5) / (canvas_w * 0.58)
    dy = (yy - canvas_h * 0.46) / (canvas_h * 0.58)
    rad = np.exp(-((dx * dx + dy * dy) * 0.85))
    bg = np.zeros((canvas_h, canvas_w, 3), dtype=np.float32)
    bg[:, :, 0] = 22.0 + 28.0 * rad
    bg[:, :, 1] = 27.0 + 34.0 * rad
    bg[:, :, 2] = 38.0 + 44.0 * rad
    canvas = bg.astype(np.uint8)

    gap_mm = 10.0
    total_w_mm = sum(b.width_mm for b in boards) + gap_mm * max(0, len(boards) - 1)
    max_h_mm = max(b.height_mm for b in boards)
    margin_x = int(round(canvas_w * 0.08))
    margin_y = int(round(canvas_h * 0.09))
    target_scale = min((canvas_w - 2 * margin_x) / max(total_w_mm, 1.0), (canvas_h - 2 * margin_y) / max(max_h_mm, 1.0))

    cur_x = int(round((canvas_w - total_w_mm * target_scale) * 0.5))
    for b in boards:
        albedo, mat, alpha, gx, gy = synthesize_face_maps(b, materials, soldermask, finish, side=side, mirror_x=mirror_x)
        H, W = alpha.shape

        nx = -gx
        ny = gy
        nz = np.ones_like(nx)
        nlen = np.sqrt(nx * nx + ny * ny + nz * nz) + 1e-6
        N = np.stack([nx / nlen, ny / nlen, nz / nlen], axis=2).reshape(-1, 3)

        by, bx = np.mgrid[0:H, 0:W].astype(np.float32)
        u = (bx / max(W - 1, 1)) * 2.0 - 1.0
        v = 1.0 - (by / max(H - 1, 1)) * 2.0
        vx, vy, vz = -u * 0.34, -v * 0.34 + 0.14, np.ones_like(u)
        vlen = np.sqrt(vx * vx + vy * vy + vz * vz) + 1e-6
        V = np.stack([vx / vlen, vy / vlen, vz / vlen], axis=2).reshape(-1, 3)

        lin = _shade_pbr(
            albedo.reshape(-1, 3),
            mat[:, :, 0].reshape(-1),
            mat[:, :, 1].reshape(-1),
            mat[:, :, 3].reshape(-1),
            N,
            V,
            fin_cfg,
        ).reshape(H, W, 3)
        shaded_u8 = (np.power(np.clip(lin, 0.0, 1.0), 1.0 / 2.2) * 255.0).astype(np.uint8)

        dst_w = max(16, int(round(b.width_mm * target_scale)))
        dst_h = max(16, int(round(b.height_mm * target_scale)))
        interp = cv2.INTER_AREA if dst_w < W else cv2.INTER_LINEAR
        rgb_r = cv2.resize(shaded_u8, (dst_w, dst_h), interpolation=interp)
        a_r = cv2.resize(alpha, (dst_w, dst_h), interpolation=interp)

        x0 = cur_x
        y0 = int(round((canvas_h - dst_h) * 0.5))

        sh_pad = 36
        sh_mask = np.zeros((dst_h + 2 * sh_pad, dst_w + 2 * sh_pad), dtype=np.float32)
        sh_mask[sh_pad : sh_pad + dst_h, sh_pad : sh_pad + dst_w] = a_r
        sh_mask = cv2.GaussianBlur(sh_mask, (0, 0), 14.0) * 0.55

        sx0, sy0 = x0 - sh_pad + 8, y0 - sh_pad + 15
        cx0, cy0 = max(0, sx0), max(0, sy0)
        cx1, cy1 = min(canvas_w, sx0 + sh_mask.shape[1]), min(canvas_h, sy0 + sh_mask.shape[0])
        if cx1 > cx0 and cy1 > cy0:
            sub_sh = sh_mask[cy0 - sy0 : cy1 - sy0, cx0 - sx0 : cx1 - sx0]
            canvas[cy0:cy1, cx0:cx1] = (canvas[cy0:cy1, cx0:cx1].astype(np.float32) * (1.0 - sub_sh[:, :, None])).astype(np.uint8)

        bx0, by0 = max(0, x0), max(0, y0)
        bx1, by1 = min(canvas_w, x0 + dst_w), min(canvas_h, y0 + dst_h)
        if bx1 > bx0 and by1 > by0:
            sub_a = a_r[by0 - y0 : by1 - y0, bx0 - x0 : bx1 - x0, None]
            sub_rgb = rgb_r[by0 - y0 : by1 - y0, bx0 - x0 : bx1 - x0].astype(np.float32)
            dst = canvas[by0:by1, bx0:bx1].astype(np.float32)
            canvas[by0:by1, bx0:bx1] = np.clip(sub_rgb * sub_a + dst * (1.0 - sub_a), 0, 255).astype(np.uint8)

        cur_x += dst_w + int(round(gap_mm * target_scale))

    return canvas


# ---------------------------------------------------------------------------
# Output 2 & 4: Precomputed 3D Scene Engine (for Hero 3D ISO & Stand-Up Video)
# ---------------------------------------------------------------------------

def _rot_matrix_yxz(rot_deg: list[float]) -> np.ndarray:
    rx, ry, rz = [math.radians(float(a)) for a in rot_deg]
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    Rx = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx], [0.0, sx, cx]], dtype=np.float64)
    Ry = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=np.float64)
    Rz = np.array([[cz, -sz, 0.0], [sz, cz, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    return Ry @ Rx @ Rz


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = max(0.0, min(1.0, (x - edge0) / max(edge1 - edge0, 1e-6)))
    return t * t * (3.0 - 2.0 * t)


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def prepare_3d_board_assets(
    boards: list[BoardLayerStack],
    materials: dict[str, Any],
    soldermask: str,
    finish: str,
) -> list[dict[str, Any]]:
    """Precompute face albedo/material/bump & edge normals once per soldermask color."""
    assets = []
    for b in boards:
        alb_f, mat_f, alpha_f, gx_f, gy_f = synthesize_face_maps(b, materials, soldermask, finish, side="top")
        alb_b, mat_b, _, gx_b, gy_b = synthesize_face_maps(b, materials, soldermask, finish, side="bottom")
        a_blur = cv2.GaussianBlur(alpha_f, (5, 5), 1.2)
        egx = -cv2.Sobel(a_blur, cv2.CV_32F, 1, 0, ksize=3)
        egy = cv2.Sobel(a_blur, cv2.CV_32F, 0, 1, ksize=3)
        elen = np.sqrt(egx * egx + egy * egy) + 1e-6
        egx /= elen
        egy /= elen
        assets.append({
            "board": b,
            "bw": b.width_mm,
            "bh": b.height_mm,
            "thickness": b.thickness_mm,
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
        })
    return assets


def compute_board_pose_at(board: BoardLayerStack, idx: int, is_multi: bool, progress: float) -> tuple[np.ndarray, list[float]]:
    """
    Matches `preview_3d.html`'s exact 3D Stand-Up & Interlock animation kinematics:
      progress = 0.0 -> Flat 2D lying on tabletop
      progress = 0.5 -> Upright 3D hovering at aligned exploded position
      progress = 1.0 -> Snapped & interlocked 3D sculpture
    """
    t3d = board.transform_3d or {}
    bw, bh, thick = board.width_mm, board.height_mm, board.thickness_mm

    if not is_multi:
        rise = _smoothstep(0.0, 1.0, progress)
        pos = np.array([0.0, _lerp(thick * 0.5, bh * 0.52, rise), 0.0], dtype=np.float64)
        rot = [_lerp(-90.0, -10.0, rise), 0.0, 0.0]
        return pos, rot

    asm_pos = list(t3d.get("pos_mm", [0.0, bh * 0.5, 0.0]))
    asm_rot = list(t3d.get("rot_deg", [0.0, 0.0, 0.0]))
    exp_vec = list(t3d.get("explode_vec_mm", [0.0, idx * 24.0, 0.0]))
    exp_pos = [asm_pos[0] + exp_vec[0], asm_pos[1] + exp_vec[1], asm_pos[2] + exp_vec[2]]

    flat_pos = list(t3d.get("flat_pos_mm", [(-bw * 0.62 if idx == 0 else bw * 0.62), thick * 0.5, 0.0]))
    flat_rot = list(t3d.get("flat_rot_deg", [-90.0, 0.0, 0.0]))

    if progress <= 0.5:
        u = _smoothstep(0.0, 0.5, progress)
        lift_arc = math.sin(u * math.pi) * 8.0
        pos = np.array([
            _lerp(flat_pos[0], exp_pos[0], u),
            _lerp(flat_pos[1], exp_pos[1], u) + lift_arc,
            _lerp(flat_pos[2], exp_pos[2], u),
        ], dtype=np.float64)
        rot = [
            _lerp(flat_rot[0], asm_rot[0], u),
            _lerp(flat_rot[1], asm_rot[1], u),
            _lerp(flat_rot[2], asm_rot[2], u),
        ]
        return pos, rot
    else:
        u = _smoothstep(0.56, 1.0, progress)
        pos = np.array([
            _lerp(exp_pos[0], asm_pos[0], u),
            _lerp(exp_pos[1], asm_pos[1], u),
            _lerp(exp_pos[2], asm_pos[2], u),
        ], dtype=np.float64)
        return pos, asm_rot


def render_3d_frame(
    assets: list[dict[str, Any]],
    materials: dict[str, Any],
    finish: str,
    assembly_mode: str,
    *,
    out_w: int = 1280,
    out_h: int = 960,
    supersample: float = 1.35,
    anim_progress: float = 1.0,
    yaw_deg: float | None = None,
    pitch_deg: float | None = None,
    cam_dist_scale: float = 1.06,
    num_edge_slices: int = 10,
    fixed_bounds: tuple[np.ndarray, float] | None = None,
) -> np.ndarray:
    """Render one studio 3D frame (RGB uint8) at any animation progress & camera angle."""
    is_multi = len(assets) > 1 or assembly_mode != "single_2d"
    fin_cfg = materials["finishes"][finish]
    fr4_edge_srgb = np.array(materials["fr4_edge"]["rgb"], dtype=np.float32) / 255.0

    rw = int(round(out_w * supersample))
    rh = int(round(out_h * supersample))

    poses = []
    all_corners = []
    for idx, a in enumerate(assets):
        pos, rot_deg = compute_board_pose_at(a["board"], idx, is_multi, anim_progress)
        R = _rot_matrix_yxz(rot_deg)
        poses.append((pos, R, R.T))
        bw, bh, thick = a["bw"], a["bh"], a["thickness"]
        for sx in (-bw * 0.5, bw * 0.5):
            for sy in (-bh * 0.5, bh * 0.5):
                for sz in (-thick * 0.5, thick * 0.5):
                    all_corners.append(R @ np.array([sx, sy, sz]) + pos)

    corners_arr = np.array(all_corners, dtype=np.float64)
    bmin = corners_arr.min(axis=0)
    bmax = corners_arr.max(axis=0)
    if fixed_bounds is not None:
        center, radius = fixed_bounds
        floor_y = -0.04
    else:
        center = 0.5 * (bmin + bmax)
        radius = float(np.linalg.norm(bmax - bmin) * 0.5)
        floor_y = float(bmin[1]) - (2.0 if not is_multi else 0.04)

    yaw = math.radians((31.0 if is_multi else 22.0) if yaw_deg is None else yaw_deg)
    pitch = math.radians((20.0 if is_multi else 13.0) if pitch_deg is None else pitch_deg)
    fov_y = math.radians(33.0)
    cam_dist = radius / math.sin(fov_y * 0.5) * cam_dist_scale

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
    right = np.cross(fwd, np.array([0.0, 1.0, 0.0], dtype=np.float64))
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

    for a, (pos, R_f64, Rt_f64) in zip(assets, poses):
        bw, bh, thick = a["bw"], a["bh"], a["thickness"]
        half_t = thick * 0.5
        R = R_f64.astype(np.float32)
        Rt = Rt_f64.astype(np.float32)
        th, tw = a["alpha"].shape

        o_loc = (Rt @ (cam_pos - pos).astype(np.float32)).astype(np.float32)
        d_loc = np.einsum("ij,hwj->hwi", Rt, ray_d)
        dz = d_loc[:, :, 2]
        safe_dz = np.where(np.abs(dz) > 1e-5, dz, 1e-5)

        def _hit_face(z_plane: float, is_front: bool):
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
            keep = a["alpha"][py, px] > 0.45
            if not np.any(keep):
                return

            ys_hit, xs_hit = ys_hit[keep], xs_hit[keep]
            px, py = px[keep], py[keep]
            t_vals = t_hit[ys_hit, xs_hit]

            alb = a["alb_f"][py, px] if is_front else a["alb_b"][py, px]
            mat = a["mat_f"][py, px] if is_front else a["mat_b"][py, px]
            gx = a["gx_f"][py, px] if is_front else a["gx_b"][py, px]
            gy = a["gy_f"][py, px] if is_front else a["gy_b"][py, px]

            sign = 1.0 if is_front else -1.0
            n_loc = np.stack([-gx * sign, gy * sign, np.full_like(gx, sign)], axis=1)
            n_loc /= (np.linalg.norm(n_loc, axis=1, keepdims=True) + 1e-6)
            N_world = n_loc @ R.T
            V_world = -ray_d[ys_hit, xs_hit]

            col = _shade_pbr(alb, mat[:, 0], mat[:, 1], mat[:, 3], N_world, V_world, fin_cfg)
            zbuf[ys_hit, xs_hit] = t_vals
            img[ys_hit, xs_hit] = col

        _hit_face(+half_t, True)
        _hit_face(-half_t, False)

        slice_zs = np.linspace(-half_t + 0.10, half_t - 0.10, num_edge_slices, dtype=np.float32)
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
            keep = a["alpha"][py, px] > 0.55
            if not np.any(keep):
                continue

            ys_hit, xs_hit = ys_hit[keep], xs_hit[keep]
            px, py = px[keep], py[keep]
            t_vals = t_hit[ys_hit, xs_hit]

            z_ratio = float(z_s) / max(half_t, 0.1)
            bevel_z = np.full(len(xs_hit), z_ratio * 0.25, dtype=np.float32)
            n_loc = np.stack([a["egx"][py, px], a["egy"][py, px], bevel_z], axis=1)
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

            col = _shade_pbr(alb, metallic, rough, cc, N_world, V_world, fin_cfg)
            zbuf[ys_hit, xs_hit] = t_vals
            img[ys_hit, xs_hit] = col

    srgb = np.power(np.clip(img, 0.0, 1.0), 1.0 / 2.2)
    hi_u8 = (srgb * 255.0).astype(np.uint8)
    if supersample != 1.0:
        return cv2.resize(hi_u8, (out_w, out_h), interpolation=cv2.INTER_AREA)
    return hi_u8


# ---------------------------------------------------------------------------
# Output 3: 4x2 Labeled JLCPCB 8-Colorway Showcase Matrix (`colorway_matrix.png`)
# ---------------------------------------------------------------------------

def _load_cjk_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\seguisb.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    ]
    for fp in candidates:
        if Path(fp).exists():
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def render_colorway_matrix(
    boards: list[BoardLayerStack],
    materials: dict[str, Any],
    finish: str,
    project_name: str,
    assembly_mode: str,
    out_path: Path,
) -> Path:
    """Render all calibrated JLCPCB soldermask colors in a crisp 5x2 (or 4x2) labeled studio wall."""
    order = materials.get("soldermask_order", list(materials["soldermasks"].keys()))
    is_multi = len(boards) > 1 or assembly_mode != "single_2d"

    cols = 5 if len(order) > 8 else 4
    rows = int(math.ceil(len(order) / float(cols)))
    cell_w, cell_h = (392, 368) if cols == 5 else (460, 400)
    pad = 16
    header_h = 68
    total_w = cols * cell_w + (cols + 1) * pad
    total_h = header_h + rows * cell_h + (rows + 1) * pad

    sheet = Image.new("RGB", (total_w, total_h), (16, 20, 29))
    draw = ImageDraw.Draw(sheet)
    font_title = _load_cjk_font(24)
    font_sub = _load_cjk_font(15)
    font_lbl = _load_cjk_font(16)
    font_en = _load_cjk_font(12)

    fin_lbl = materials["finishes"][finish]["label_zh"]
    draw.text((pad + 4, 14), f"{project_name} · 在线打板平台 {len(order)} 色标准阻焊实测配色矩阵 (与立创EDA 1:1)", fill=(242, 246, 252), font=font_title)
    draw.text((pad + 4, 44), f"表面工艺：{fin_lbl} ({finish})  |  1.6mm FR-4  |  EasyEDA Pro v4.1.126 像素级校准 (仅含可真实打样色)", fill=(154, 168, 192), font=font_sub)

    for idx, sm_key in enumerate(order):
        r = idx // cols
        c = idx % cols
        x0 = pad + c * (cell_w + pad)
        y0 = header_h + pad + r * (cell_h + pad)

        sm_cfg = materials["soldermasks"][sm_key]
        if is_multi:
            assets = prepare_3d_board_assets(boards, materials, sm_key, finish)
            tile_rgb = render_3d_frame(
                assets,
                materials,
                finish,
                assembly_mode,
                out_w=cell_w,
                out_h=cell_h - 46,
                supersample=1.15,
                anim_progress=1.0,
                num_edge_slices=8,
            )
        else:
            tile_rgb = render_2d_canvas(
                boards,
                materials,
                sm_key,
                finish,
                side="top",
                canvas_w=cell_w,
                canvas_h=cell_h - 46,
            )

        sheet.paste(Image.fromarray(tile_rgb, mode="RGB"), (x0, y0))
        draw.rectangle([x0, y0 + cell_h - 46, x0 + cell_w, y0 + cell_h], fill=(24, 30, 43))
        draw.rectangle([x0, y0, x0 + cell_w, y0 + cell_h], outline=(62, 74, 96), width=1)

        sw = tuple(int(v) for v in sm_cfg.get("swatch_rgb", sm_cfg["mask_no_copper_rgb"]))
        draw.ellipse([x0 + 12, y0 + cell_h - 33, x0 + 32, y0 + cell_h - 13], fill=sw, outline=(225, 230, 240), width=1)
        zh_text = f"{sm_cfg['label_zh']}"
        draw.text((x0 + 40, y0 + cell_h - 36), zh_text, fill=(242, 246, 252), font=font_lbl)
        zh_w = int(math.ceil(draw.textlength(zh_text, font=font_lbl)))
        en_x = max(x0 + 124, x0 + 40 + zh_w + 14)
        draw.text((en_x, y0 + cell_h - 31), f"{sm_cfg['label_en']}", fill=(154, 168, 192), font=font_en)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path)
    return out_path


# ---------------------------------------------------------------------------
# Output 4: Headless 3D "2D 立起来" Stand-Up & Interlock Video Exporter (MP4 / GIF)
# ---------------------------------------------------------------------------

def export_standup_animation(
    assets: list[dict[str, Any]],
    materials: dict[str, Any],
    finish: str,
    assembly_mode: str,
    out_dir: Path,
    *,
    mode: str = "both",
    fps: int = 30,
    duration_sec: float = 4.5,
    anim_w: int = 960,
    anim_h: int = 720,
) -> dict[str, str]:
    """
    Headless-render a smooth choreographed "2D 立起来" 3D stand-up & interlocking assembly video:
      0.00 -> 0.10: Flat 2D boards lying on the tabletop
      0.10 -> 0.44: Lift off & pitch 90° upright into aligned 3D exploded hover
      0.44 -> 0.56: Alignment hover beat (showcasing Dogbone slots & fit)
      0.56 -> 0.78: Crisp slide & snap together into interlocked 3D sculpture
      0.78 -> 1.00: Majestic hero turntable showcase sweep
    """
    is_multi = len(assets) > 1 or assembly_mode != "single_2d"
    # Precompute stable camera framing bounds covering BOTH flat 2D layout & assembled 3D height
    # so the camera smoothly orbits without jarring jumps!
    all_pts = []
    for sample_p in (0.0, 0.5, 1.0):
        for idx, a in enumerate(assets):
            pos, rot_deg = compute_board_pose_at(a["board"], idx, is_multi, sample_p)
            R = _rot_matrix_yxz(rot_deg)
            bw, bh, thick = a["bw"], a["bh"], a["thickness"]
            for sx in (-bw * 0.5, bw * 0.5):
                for sy in (-bh * 0.5, bh * 0.5):
                    for sz in (-thick * 0.5, thick * 0.5):
                        all_pts.append(R @ np.array([sx, sy, sz]) + pos)

    pts_arr = np.array(all_pts, dtype=np.float64)
    asm_pts = pts_arr[len(pts_arr) * 2 // 3 :]
    center_asm = 0.5 * (asm_pts.min(axis=0) + asm_pts.max(axis=0))
    radius_all = float(np.linalg.norm(pts_arr.max(axis=0) - pts_arr.min(axis=0)) * 0.46)
    center_flat = np.array([0.0, max(10.0, center_asm[1] * 0.35), 0.0], dtype=np.float64)

    n_frames = max(18, int(round(fps * duration_sec)))
    # Ensure even dimensions for H.264 yuv420p
    anim_w = anim_w - (anim_w % 2)
    anim_h = anim_h - (anim_h % 2)

    out_dir.mkdir(parents=True, exist_ok=True)
    mp4_path = out_dir / "standup_anim.mp4"
    gif_path = out_dir / "standup_anim.gif"
    want_mp4 = mode in ("mp4", "both")
    want_gif = mode in ("gif", "both")

    ffmpeg_bin = shutil.which("ffmpeg")
    ff_proc = None
    cv_writer = None
    if want_mp4:
        if ffmpeg_bin:
            ff_cmd = [
                ffmpeg_bin,
                "-y",
                "-f", "rawvideo",
                "-vcodec", "rawvideo",
                "-pix_fmt", "rgb24",
                "-s", f"{anim_w}x{anim_h}",
                "-r", str(fps),
                "-i", "-",
                "-c:v", "libx264",
                "-pix_fmt", "yuv420p",
                "-crf", "18",
                "-preset", "fast",
                "-movflags", "+faststart",
                str(mp4_path),
            ]
            ff_proc = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        else:
            fourcc = cv2.VideoWriter_fourcc(*"mp4v")
            cv_writer = cv2.VideoWriter(str(mp4_path), fourcc, float(fps), (anim_w, anim_h))

    gif_frames: list[Image.Image] = []
    gif_step = max(1, int(round(fps / 12.0)))

    for fi in range(n_frames):
        t = fi / float(max(n_frames - 1, 1))

        # Map timeline `t` -> mechanical assembly progress `p in [0..1]`
        if t < 0.10:
            p = 0.0
        elif t < 0.44:
            p = 0.5 * _smoothstep(0.10, 0.44, t)
        elif t < 0.56:
            p = 0.5
        elif t < 0.78:
            p = 0.5 + 0.5 * _smoothstep(0.56, 0.78, t)
        else:
            p = 1.0

        # Smooth studio camera choreography
        cam_rise = _smoothstep(0.08, 0.60, t)
        center_cur = center_flat * (1.0 - cam_rise) + center_asm * cam_rise
        pitch_cur = _lerp(42.0, 20.0 if is_multi else 14.0, cam_rise)
        yaw_base = _lerp(18.0, 32.0 if is_multi else 22.0, cam_rise)
        if t > 0.76:
            yaw_cur = yaw_base + 54.0 * _smoothstep(0.76, 1.0, t)
        else:
            yaw_cur = yaw_base
        dist_scale = _lerp(1.16, 0.96, _smoothstep(0.10, 0.78, t))

        frame_rgb = render_3d_frame(
            assets,
            materials,
            finish,
            assembly_mode,
            out_w=anim_w,
            out_h=anim_h,
            supersample=1.0,
            anim_progress=p,
            yaw_deg=yaw_cur,
            pitch_deg=pitch_cur,
            cam_dist_scale=dist_scale,
            num_edge_slices=6,
            fixed_bounds=(center_cur, radius_all),
        )

        if ff_proc is not None and ff_proc.stdin is not None:
            ff_proc.stdin.write(frame_rgb.tobytes())
        elif cv_writer is not None:
            cv_writer.write(cv2.cvtColor(frame_rgb, cv2.COLOR_RGB2BGR))

        if want_gif and (fi % gif_step == 0 or fi == n_frames - 1):
            gw = min(640, anim_w)
            gh = int(round(anim_h * gw / anim_w))
            pil_f = Image.fromarray(frame_rgb, mode="RGB").resize((gw, gh), Image.Resampling.LANCZOS)
            gif_frames.append(pil_f.quantize(colors=256, method=Image.Quantize.MEDIANCUT))

    results: dict[str, str] = {}
    if ff_proc is not None:
        if ff_proc.stdin is not None:
            ff_proc.stdin.close()
        stderr_out = ff_proc.stderr.read().decode("utf-8", errors="ignore") if ff_proc.stderr else ""
        rc = ff_proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg failed (rc={rc}): {stderr_out[:400]}")
        results["mp4"] = str(mp4_path)
    elif cv_writer is not None:
        cv_writer.release()
        results["mp4"] = str(mp4_path)

    if want_gif and gif_frames:
        frame_ms = int(round(1000.0 * gif_step / max(fps, 1)))
        gif_frames[0].save(
            gif_path,
            save_all=True,
            append_images=gif_frames[1:],
            duration=frame_ms,
            loop=0,
            optimize=True,
        )
        results["gif"] = str(gif_path)

    return results


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="PCB Craft Studio — Standalone Headless True-Color JLCPCB 2D/3D Renderer & Animation Exporter"
    )
    parser.add_argument("input", type=str, help="Path to `board_ir.json` OR factory `Gerber_*.zip`")
    parser.add_argument("--out-dir", type=str, required=True, help="Output directory for PNG / MP4 / GIF renders")
    parser.add_argument("--materials-json", type=str, default=None, help="Optional custom pcb_materials.json path")
    parser.add_argument("--soldermask", type=str, default=None, help="Override soldermask color preset (8 JLCPCB colors)")
    parser.add_argument("--finish", choices=["ENIG", "HASL"], default=None, help="Override surface finish")
    parser.add_argument("--views", type=str, default="2d_top,2d_bottom,3d_iso", help="Comma-separated views: 2d_top,2d_bottom,3d_iso")
    parser.add_argument("--color-matrix", action="store_true", help="Export 4x2 labeled 8-colorway showcase matrix")
    parser.add_argument("--export-anim", choices=["mp4", "gif", "both"], default=None, help="Export headless 3D '2D 立起来' stand-up animation")
    parser.add_argument("--anim-fps", type=int, default=30, help="Animation FPS (default 30)")
    parser.add_argument("--anim-sec", type=float, default=4.5, help="Animation duration in seconds (default 4.5)")
    parser.add_argument("--width", type=int, default=1280, help="Output image width in pixels (default 1280, 4:3 aspect)")
    args = parser.parse_args()

    materials = load_materials(args.materials_json)
    in_path = Path(args.input)
    if not in_path.exists():
        raise FileNotFoundError(f"Input file not found: {in_path}")

    if in_path.suffix.lower() == ".zip":
        proj_name, asm_mode, def_mask, def_fin, boards = load_scene_from_gerber_zip(in_path)
        src_kind = "Gerber ZIP"
    else:
        proj_name, asm_mode, def_mask, def_fin, boards = load_scene_from_ir(in_path)
        src_kind = "board_ir.json"

    soldermask = args.soldermask or def_mask
    if soldermask not in materials["soldermasks"]:
        raise ValueError(f"Unknown soldermask {soldermask!r}; choose from {list(materials['soldermasks'].keys())}")
    finish = args.finish or def_fin

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_w = int(args.width)
    out_h = int(round(out_w * 0.75))
    views = {v.strip().lower() for v in args.views.split(",") if v.strip()}

    print(f"[Headless PCB Renderer] Source={src_kind} ({proj_name}) | Mode={asm_mode} | Boards={len(boards)} | Mask={soldermask} | Finish={finish}")

    if "2d_top" in views:
        img_top = render_2d_canvas(boards, materials, soldermask, finish, side="top", canvas_w=out_w, canvas_h=out_h)
        p_top = out_dir / "render_2d_top.png"
        Image.fromarray(img_top, mode="RGB").save(p_top)
        print(f"  2D Top:    {p_top}")

    if "2d_bottom" in views:
        img_bot = render_2d_canvas(boards, materials, soldermask, finish, side="bottom", canvas_w=out_w, canvas_h=out_h)
        p_bot = out_dir / "render_2d_bottom.png"
        Image.fromarray(img_bot, mode="RGB").save(p_bot)
        print(f"  2D Bottom: {p_bot}")

    assets_3d = None
    if "3d_iso" in views or args.export_anim:
        assets_3d = prepare_3d_board_assets(boards, materials, soldermask, finish)

    if "3d_iso" in views and assets_3d is not None:
        img_iso = render_3d_frame(
            assets_3d,
            materials,
            finish,
            asm_mode,
            out_w=out_w,
            out_h=out_h,
            supersample=1.35,
            anim_progress=1.0,
        )
        p_iso = out_dir / "render_3d_iso.png"
        Image.fromarray(img_iso, mode="RGB").save(p_iso)
        print(f"  3D Iso:    {p_iso}")

    if args.color_matrix:
        p_mat = render_colorway_matrix(boards, materials, finish, proj_name, asm_mode, out_dir / "colorway_matrix.png")
        print(f"  8-Color:   {p_mat}")

    if args.export_anim and assets_3d is not None:
        anim_w = min(960, out_w)
        anim_h = int(round(anim_w * 0.75))
        res = export_standup_animation(
            assets_3d,
            materials,
            finish,
            asm_mode,
            out_dir,
            mode=args.export_anim,
            fps=args.anim_fps,
            duration_sec=args.anim_sec,
            anim_w=anim_w,
            anim_h=anim_h,
        )
        for k, v in res.items():
            sz_kb = Path(v).stat().st_size / 1024.0
            print(f"  Anim {k.upper():3s}:  {v} ({sz_kb:.1f} KB)")


if __name__ == "__main__":
    main()
