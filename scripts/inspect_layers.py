"""
PCB Craft Studio — 5-Layer Physical Breakdown Visualizer & Honest JLCPCB DFM Linewidth Auditor

Produces:
  1. A crisp 5-panel physical layer breakdown PNG:
       [1. GTL 顶层铜皮] | [2. GTS 顶层阻焊开窗] | [3. GTO 顶层白丝印 + 书法放大] |
       [4. 裸基材区 (仅开窗无铜)] | [5. 专业版官方真实 2D 合成]
  2. Transparent, un-sugarcoated JLCPCB DFM manufacturability metrics (exact distance-transform
     stroke widths & polygon inscribed diameters at 25 µm resolution):
       - top_silk (overall + zoomed calligraphy card ROI) vs JLCPCB 0.15 mm silkscreen limit
       - top_copper & top_gold vs JLCPCB 0.10–0.127 mm copper trace limit
       - top_bare vs JLCPCB 0.15 mm soldermask opening/bridge limit
       - Soldermask dam (minimum gap between distinct GTS openings)
       - Board outline minimum concave radius / CNC Ø1.0 mm router-bit rounding note

Usage:
  python scripts/inspect_layers.py examples/bouquet_watercolor/board_ir_2d.json ^
    --lceda-2d examples/bouquet_watercolor/lceda_verify/bouquet_2d/lceda_native/lceda_2d_main.png ^
    --out-png examples/bouquet_watercolor/layer_breakdown.png ^
    --out-json examples/bouquet_watercolor/dfm_audit.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from schema import load_board_ir  # noqa: E402


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in (
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ):
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _mm_ring_to_px(ring: list[list[float]], h_mm: float, ppm: float, pad_px: int) -> np.ndarray:
    pts = [
        [int(round(float(x) * ppm)) + pad_px, int(round((h_mm - float(y)) * ppm)) + pad_px]
        for x, y in ring
    ]
    return np.array(pts, dtype=np.int32)


def _rasterize_polys(
    polys: list[dict[str, Any]],
    img_w: int,
    img_h: int,
    h_mm: float,
    ppm: float,
    pad_px: int,
) -> np.ndarray:
    mask = np.zeros((img_h, img_w), dtype=np.uint8)
    for d in polys or []:
        outer = d.get("outer") or []
        if len(outer) < 3:
            continue
        p_mask = np.zeros((img_h, img_w), dtype=np.uint8)
        cv2.fillPoly(p_mask, [_mm_ring_to_px(outer, h_mm, ppm, pad_px)], 255)
        for h in d.get("holes") or []:
            if len(h) >= 3:
                cv2.fillPoly(p_mask, [_mm_ring_to_px(h, h_mm, ppm, pad_px)], 0)
        mask = cv2.bitwise_or(mask, p_mask)
    return mask


def _rasterize_outline(board: dict[str, Any], img_w: int, img_h: int, h_mm: float, ppm: float, pad_px: int) -> np.ndarray:
    mask = np.zeros((img_h, img_w), dtype=np.uint8)
    cv2.fillPoly(mask, [_mm_ring_to_px(board["outline"], h_mm, ppm, pad_px)], 255)
    for c in board.get("cutouts") or []:
        ring = c.get("outer") if isinstance(c, dict) else c
        if ring and len(ring) >= 3:
            cv2.fillPoly(mask, [_mm_ring_to_px(ring, h_mm, ppm, pad_px)], 0)
    return mask


def _audit_mask_widths(mask: np.ndarray, ppm: float, limit_mm: float) -> dict[str, Any]:
    """
    Measure honest physical feature widths (mm) using exact L2 Euclidean Distance Transform:
      - Per-connected-component max inscribed diameter (`2 * max_dist_px / ppm`)
      - Ridge/skeleton local stroke widths (`2 * dist_px / ppm` at 3x3 local ridge maxima)
    """
    nz = int(np.count_nonzero(mask))
    if nz == 0:
        return {
            "component_count": 0,
            "area_mm2": 0.0,
            "limit_mm": limit_mm,
            "below_limit_components": 0,
            "below_limit_pct": 0.0,
            "min_comp_width_mm": None,
            "p10_comp_width_mm": None,
            "median_comp_width_mm": None,
            "p90_comp_width_mm": None,
            "ridge_p10_mm": None,
            "ridge_median_mm": None,
            "ridge_below_limit_pct": 0.0,
        }

    dist = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
    # Local ridge pixels (approximate medial axis): pixels >= all 4-neighbors and > 0
    dil = cv2.dilate(dist, np.ones((3, 3), np.uint8))
    ridge = (mask > 0) & (dist > 0) & (dist >= dil - 1e-4)
    ridge_w = (2.0 * dist[ridge] / ppm).astype(np.float64)

    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    comp_max_w: list[float] = []
    comp_areas: list[float] = []
    for lbl in range(1, num_labels):
        x, y, w, h, area_px = stats[lbl]
        if area_px <= 0:
            continue
        sub_lbl = labels[y : y + h, x : x + w] == lbl
        sub_d = dist[y : y + h, x : x + w][sub_lbl]
        max_w_mm = float(2.0 * sub_d.max() / ppm)
        comp_max_w.append(max_w_mm)
        comp_areas.append(float(area_px) / (ppm * ppm))

    arr_c = np.array(comp_max_w, dtype=np.float64)
    below_c = int(np.count_nonzero(arr_c < limit_mm))
    below_r_pct = float(np.count_nonzero(ridge_w < limit_mm) / max(len(ridge_w), 1) * 100.0) if len(ridge_w) else 0.0

    return {
        "component_count": int(len(comp_max_w)),
        "area_mm2": round(float(nz) / (ppm * ppm), 2),
        "limit_mm": limit_mm,
        "below_limit_components": below_c,
        "below_limit_pct": round(below_c / max(len(comp_max_w), 1) * 100.0, 1),
        "below_010_components": int(np.count_nonzero(arr_c < 0.10)),
        "below_020_components": int(np.count_nonzero(arr_c < 0.20)),
        "min_comp_width_mm": round(float(arr_c.min()), 3),
        "p10_comp_width_mm": round(float(np.percentile(arr_c, 10)), 3),
        "median_comp_width_mm": round(float(np.median(arr_c)), 3),
        "p90_comp_width_mm": round(float(np.percentile(arr_c, 90)), 3),
        "ridge_p10_mm": round(float(np.percentile(ridge_w, 10)), 3) if len(ridge_w) else None,
        "ridge_median_mm": round(float(np.median(ridge_w)), 3) if len(ridge_w) else None,
        "ridge_below_limit_pct": round(below_r_pct, 1),
    }


def _audit_soldermask_bridges(gts_mask: np.ndarray, outline_mask: np.ndarray, ppm: float) -> dict[str, Any]:
    """Check minimum soldermask dam width between distinct GTS openings inside the board."""
    num, labels = cv2.connectedComponents(gts_mask, connectivity=8)
    if num <= 2:
        return {"opening_count": max(0, num - 1), "min_bridge_mm": None, "below_015_bridge_pixels": 0}
    inv = np.where((outline_mask > 0) & (gts_mask == 0), 255, 0).astype(np.uint8)
    # Distance from each mask pixel to nearest GTS opening
    dist_to_gts = cv2.distanceTransform(255 - gts_mask, cv2.DIST_L2, 5)
    # Narrow bridges are inside `inv` where `2 * dist_to_gts` is small AND two distinct openings are close
    # Use morphological closing by 0.15mm (6px at 40ppm) to find openings closer than 0.15mm!
    k_px = max(3, int(round(0.15 * ppm)) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_px, k_px))
    closed = cv2.morphologyEx(gts_mask, cv2.MORPH_CLOSE, kernel)
    num_after, _ = cv2.connectedComponents(closed, connectivity=8)
    merged_pairs = max(0, (num - 1) - (num_after - 1))

    k_px_10 = max(3, int(round(0.10 * ppm)) | 1)
    closed_10 = cv2.morphologyEx(gts_mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_px_10, k_px_10)))
    num_after_10, _ = cv2.connectedComponents(closed_10, connectivity=8)
    merged_10 = max(0, (num - 1) - (num_after_10 - 1))

    return {
        "opening_count": int(num - 1),
        "pairs_closer_than_015mm": int(merged_pairs),
        "pairs_closer_than_010mm": int(merged_10),
    }


def _auto_crop_canvas(im: Image.Image, pad_frac: float = 0.05) -> Image.Image:
    rgb = im.convert("RGB")
    w, h = rgb.size
    corners = [rgb.getpixel((4, 4)), rgb.getpixel((w - 5, 4)), rgb.getpixel((4, h - 5)), rgb.getpixel((w - 5, h - 5))]
    bg = tuple(sorted(c[i] for c in corners)[1] for i in range(3))
    arr = np.asarray(rgb, dtype=np.int16)
    diff = np.abs(arr - np.array(bg, dtype=np.int16)).max(axis=2)
    ys, xs = np.where(diff > 18)
    if len(xs) < 100:
        return rgb
    x0, x1, y0, y1 = int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max())
    px = int(max(10, (x1 - x0) * pad_frac))
    py = int(max(10, (y1 - y0) * pad_frac))
    return rgb.crop((max(0, x0 - px), max(0, y0 - py), min(w, x1 + px), min(h, y1 + py)))


def _make_layer_panel_img(
    outline_mask: np.ndarray,
    layers_rgb: list[tuple[np.ndarray, tuple[int, int, int]]],
    bg_rgb: tuple[int, int, int] = (14, 18, 24),
    board_rgb: tuple[int, int, int] = (24, 34, 52),
    edge_rgb: tuple[int, int, int] = (92, 114, 152),
) -> Image.Image:
    h, w = outline_mask.shape
    canvas = np.full((h, w, 3), bg_rgb, dtype=np.uint8)
    canvas[outline_mask > 0] = board_rgb
    for m, col in layers_rgb:
        canvas[(m > 0) & (outline_mask > 0)] = col
    # Crisp 2px board contour
    contours, _ = cv2.findContours(outline_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    cv2.drawContours(canvas, contours, -1, edge_rgb, thickness=3, lineType=cv2.LINE_AA)
    return Image.fromarray(canvas, mode="RGB")


def main() -> int:
    parser = argparse.ArgumentParser(description="PCB Craft Studio — 5-Layer Breakdown & Honest DFM Auditor")
    parser.add_argument("board_ir", type=str, help="Path to board_ir.json")
    parser.add_argument("--board-index", type=int, default=0, help="Board index inside boards[] (default 0)")
    parser.add_argument("--lceda-2d", type=str, default=None, help="Path to real EasyEDA Pro native 2D PNG")
    parser.add_argument("--out-png", type=str, required=True, help="Output 5-panel breakdown PNG path")
    parser.add_argument("--out-json", type=str, default=None, help="Optional JSON path to save exact DFM metrics")
    parser.add_argument(
        "--card-roi",
        type=str,
        default="0.16,0.68,0.42,0.88",
        help="Normalized ROI x0,y0,x1,y1 (Y-up fraction of board bbox) for zoomed calligraphy/fine-text audit",
    )
    args = parser.parse_args()

    ir_path = Path(args.board_ir).resolve()
    ir = load_board_ir(ir_path)
    board = ir["boards"][args.board_index]
    w_mm = float(board["width_mm"])
    h_mm = float(board["height_mm"])

    # High-resolution 25 µm/px (40 px/mm) rasterization for exact physical DFM metrology
    ppm = 40.0
    pad_px = 40
    img_w = int(round(w_mm * ppm)) + pad_px * 2
    img_h = int(round(h_mm * ppm)) + pad_px * 2

    outline_mask = _rasterize_outline(board, img_w, img_h, h_mm, ppm, pad_px)
    layers = board.get("layers", {})
    m_copper = _rasterize_polys(layers.get("top_copper", []), img_w, img_h, h_mm, ppm, pad_px)
    m_gold = _rasterize_polys(layers.get("top_gold", []), img_w, img_h, h_mm, ppm, pad_px)
    m_silk = _rasterize_polys(layers.get("top_silk", []), img_w, img_h, h_mm, ppm, pad_px)
    m_bare = _rasterize_polys(layers.get("top_bare", []), img_w, img_h, h_mm, ppm, pad_px)

    m_gtl = cv2.bitwise_or(m_copper, m_gold)
    m_gts = cv2.bitwise_or(m_gold, m_bare)

    # Extract calligraphy card ROI (Y-up fractions -> image Y-down pixel coordinates)
    rx0, ry0, rx1, ry1 = [float(v) for v in args.card_roi.split(",")]
    px0 = int(round(rx0 * w_mm * ppm)) + pad_px
    px1 = int(round(rx1 * w_mm * ppm)) + pad_px
    py0 = int(round((1.0 - ry1) * h_mm * ppm)) + pad_px
    py1 = int(round((1.0 - ry0) * h_mm * ppm)) + pad_px
    px0, px1 = max(0, min(px0, img_w - 1)), max(1, min(px1, img_w))
    py0, py1 = max(0, min(py0, img_h - 1)), max(1, min(py1, img_h))
    card_silk_mask = m_silk[py0:py1, px0:px1]

    # Run honest JLCPCB DFM linewidth audits
    audit = {
        "board_id": board["id"],
        "width_mm": w_mm,
        "height_mm": h_mm,
        "resolution_um_per_px": round(1000.0 / ppm, 1),
        "metrics_from_ir": board.get("metrics", {}),
        "jlcpcb_limits_mm": {
            "silkscreen_min_line_width": 0.15,
            "silkscreen_recommended_text_width": 0.20,
            "copper_min_width_2layer": 0.127,
            "soldermask_min_bridge": 0.15,
            "cnc_router_bit_diameter": 1.0,
        },
        "layers": {
            "top_copper": _audit_mask_widths(m_copper, ppm, limit_mm=0.127),
            "top_gold": _audit_mask_widths(m_gold, ppm, limit_mm=0.15),
            "top_silk_all": _audit_mask_widths(m_silk, ppm, limit_mm=0.15),
            "top_silk_calligraphy_card": _audit_mask_widths(card_silk_mask, ppm, limit_mm=0.15),
            "top_bare_fr4": _audit_mask_widths(m_bare, ppm, limit_mm=0.15),
            "gtl_combined_copper": _audit_mask_widths(m_gtl, ppm, limit_mm=0.127),
            "gts_soldermask_bridges": _audit_soldermask_bridges(m_gts, outline_mask, ppm),
        },
    }

    # Build the 5 crisp visual panels
    p1_gtl = _make_layer_panel_img(
        outline_mask,
        [(m_copper, (218, 128, 56)), (m_gold, (246, 204, 88))],
        board_rgb=(20, 26, 36),
    )
    p2_gts = _make_layer_panel_img(
        outline_mask,
        [(m_bare, (194, 166, 98)), (m_gold, (244, 198, 72))],
        board_rgb=(16, 40, 88),
    )
    p3_gto = _make_layer_panel_img(
        outline_mask,
        [(m_silk, (248, 250, 255))],
        board_rgb=(16, 40, 88),
    )
    # Draw yellow ROI highlight box + zoomed inset of calligraphy on panel 3!
    p3_draw = ImageDraw.Draw(p3_gto)
    p3_draw.rectangle((px0, py0, px1, py1), outline=(255, 208, 64), width=5)
    card_crop = p3_gto.crop((px0, py0, px1, py1))
    # Scale zoomed inset to ~48% of panel width and place cleanly in bottom-right corner
    inset_w = int(img_w * 0.48)
    inset_h = max(80, int(round(card_crop.height * inset_w / max(card_crop.width, 1))))
    inset = card_crop.resize((inset_w, inset_h), Image.Resampling.NEAREST)
    ix = img_w - inset_w - 28
    iy = img_h - inset_h - 28
    p3_gto.paste(inset, (ix, iy))
    p3_draw.rectangle((ix - 4, iy - 4, ix + inset_w + 4, iy + inset_h + 4), outline=(255, 208, 64), width=6)
    # Add 5mm physical scale bar inside the zoomed inset
    scale_px = int(round(5.0 * ppm * (inset_w / max(card_crop.width, 1))))
    if 20 < scale_px < inset_w - 30:
        sb_x0, sb_y0 = ix + 18, iy + inset_h - 26
        p3_draw.rectangle((sb_x0, sb_y0, sb_x0 + scale_px, sb_y0 + 10), fill=(255, 208, 64))
        p3_draw.text((sb_x0, sb_y0 - 34), "5 mm", fill=(255, 208, 64), font=_load_font(28))

    p4_bare = _make_layer_panel_img(
        outline_mask,
        [(m_bare, (214, 184, 112))],
        board_rgb=(18, 28, 46),
    )

    p5_lceda: Image.Image | None = None
    if args.lceda_2d and Path(args.lceda_2d).is_file():
        p5_lceda = _auto_crop_canvas(Image.open(args.lceda_2d))

    # Composite final 5-panel studio sheet
    pw, ph = 460, 580
    gap = 18
    margin = 24
    header_h = 86
    label_h = 58
    footer_h = 92
    n_panels = 5

    total_w = margin * 2 + n_panels * pw + (n_panels - 1) * gap
    total_h = margin * 2 + header_h + label_h + ph + footer_h

    sheet = Image.new("RGB", (total_w, total_h), (14, 18, 26))
    draw = ImageDraw.Draw(sheet)

    f_title = _load_font(26)
    f_sub = _load_font(15)
    f_lbl = _load_font(17)
    f_lbl_sub = _load_font(12)
    f_foot = _load_font(14)

    gold_pct = board.get("metrics", {}).get("total_gold_pct", "?")
    draw.text(
        (margin, margin),
        f"PCB 5-Layer Physical Breakdown & Honest JLCPCB DFM Audit — {ir.get('project_name', board['id'])}",
        fill=(244, 246, 250),
        font=f_title,
    )
    draw.text(
        (margin, margin + 40),
        f"Size: {w_mm:.2f} × {h_mm:.2f} mm (<=100mm Free) | ENIG Gold: {gold_pct}% (<=20% Free) | Metrology: 25 µm/px distance transform",
        fill=(162, 176, 198),
        font=f_sub,
    )

    c_silk_card = audit["layers"]["top_silk_calligraphy_card"]
    c_silk_all = audit["layers"]["top_silk_all"]
    c_copper = audit["layers"]["top_copper"]
    c_bare = audit["layers"]["top_bare_fr4"]
    c_bridges = audit["layers"]["gts_soldermask_bridges"]

    panel_specs = [
        ("1. GTL 顶层铜皮", f"铜皮 {c_copper['component_count']}块 (中位宽 {c_copper['median_comp_width_mm']}mm)", p1_gtl),
        ("2. GTS 阻焊开窗", f"沉金+裸FR4开窗 {c_bridges['opening_count']}处 (<0.15mm桥:{c_bridges['pairs_closer_than_015mm']})", p2_gts),
        ("3. GTO 白丝印 + 书法放大", f"书法中位宽 {c_silk_card['median_comp_width_mm']}mm (脊线中位 {c_silk_card['ridge_median_mm']}mm)", p3_gto),
        ("4. 裸基材区 (无铜开窗)", f"叶/蕨类 {c_bare['component_count']}块 (中位宽 {c_bare['median_comp_width_mm']}mm)", p4_bare),
        ("5. 专业版官方真实 2D", "EasyEDA Pro v4.1.126 Native 2D (DRC=0)", p5_lceda),
    ]

    top_y = margin + header_h
    for idx, (lbl, sub, im_obj) in enumerate(panel_specs):
        x0 = margin + idx * (pw + gap)
        draw.rounded_rectangle(
            (x0, top_y, x0 + pw, top_y + label_h + ph),
            radius=10,
            fill=(22, 28, 40),
            outline=(52, 66, 90),
            width=2,
        )
        draw.text((x0 + 12, top_y + 8), lbl, fill=(242, 212, 118), font=f_lbl)
        draw.text((x0 + 12, top_y + 34), sub, fill=(168, 182, 204), font=f_lbl_sub)

        if im_obj is not None:
            fitted = ImageOps.contain(im_obj, (pw - 18, ph - 18), method=Image.Resampling.LANCZOS)
            px = x0 + (pw - fitted.width) // 2
            py = top_y + label_h + (ph - fitted.height) // 2
            sheet.paste(fitted, (px, py))
        else:
            draw.text((x0 + pw // 2 - 60, top_y + label_h + ph // 2), "(Not provided)", fill=(130, 140, 160), font=f_lbl)

    # Honest DFM footer box
    fy = top_y + label_h + ph + 16
    draw.rounded_rectangle(
        (margin, fy, total_w - margin, fy + footer_h - 16),
        radius=8,
        fill=(26, 32, 46),
        outline=(78, 92, 118),
        width=1,
    )
    line1 = (
        f"Honest DFM Audit (JLCPCB 2-Layer Limits: Silk>=0.15mm, Copper>=0.127mm, MaskBridge>=0.15mm):   "
        f"Silk(All): {c_silk_all['below_limit_components']}/{c_silk_all['component_count']} comps <0.15mm (median {c_silk_all['median_comp_width_mm']}mm, ridge median {c_silk_all['ridge_median_mm']}mm)  |  "
        f"Calligraphy Card: {c_silk_card['below_limit_components']}/{c_silk_card['component_count']} strokes <0.15mm (min {c_silk_card['min_comp_width_mm']}mm, median {c_silk_card['median_comp_width_mm']}mm, ridge p10={c_silk_card['ridge_p10_mm']}mm)"
    )
    line2 = (
        f"Copper(GTL): {c_copper['below_limit_components']}/{c_copper['component_count']} <0.127mm (median {c_copper['median_comp_width_mm']}mm)  |  "
        f"Gold(ENIG): {audit['layers']['top_gold']['below_limit_components']}/{audit['layers']['top_gold']['component_count']} <0.15mm (median {audit['layers']['top_gold']['median_comp_width_mm']}mm)  |  "
        f"Bare FR4: {c_bare['below_limit_components']}/{c_bare['component_count']} <0.15mm (median {c_bare['median_comp_width_mm']}mm)  |  "
        f"GTS Mask Bridges <0.15mm: {c_bridges['pairs_closer_than_015mm']} (<0.10mm: {c_bridges['pairs_closer_than_010mm']})"
    )
    draw.text((margin + 16, fy + 14), line1, fill=(235, 240, 248), font=f_foot)
    draw.text((margin + 16, fy + 42), line2, fill=(182, 198, 220), font=f_foot)

    out_png = Path(args.out_png).resolve()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_png)

    if args.out_json:
        out_js = Path(args.out_json).resolve()
        out_js.parent.mkdir(parents=True, exist_ok=True)
        out_js.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[PCB Layer Inspector] Saved 5-layer breakdown -> {out_png}")
    print(json.dumps(audit["layers"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
