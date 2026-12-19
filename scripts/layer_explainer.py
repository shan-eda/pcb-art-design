"""
PCB Craft Studio — Visual Color-to-Layer Breakdown Explainer Poster Generator.

Generates a crystal-clear, video-ready 6-panel breakdown image showing exactly
how each real PCB manufacturing layer (Soldermask, Copper-under-Mask, Bare FR-4,
ENIG/HASL Exposed Metal, Silkscreen) combines to produce the final artwork:
  [1. 原图 Reference]
  [2. 阻焊 + 盖油铜皮 (GTL/GTS 深浅两档主色)]
  [3. 裸基材区 (GTS 开窗无铜 -> 暖卡其/焦糖色)]
  [4. 沉金/喷锡金属层 (GTL有铜 + GTS开窗)]
  [5. 顶层丝印层 (GTO 白丝印 / 白板切黑丝印)]
  [6. 全部物理层叠合 -> 真实 2D/3D 成板]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from schema import load_board_ir  # noqa: E402


def _font(size: int):
    for fp in (
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ):
        if os.path.exists(fp):
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _load_materials() -> dict[str, Any]:
    mat_path = ROOT / "config" / "pcb_materials.json"
    return json.loads(mat_path.read_text(encoding="utf-8"))


def _mm_ring_to_px(ring: list[list[float]], h_mm: float, ppm: float, pad_px: int) -> np.ndarray:
    pts = [
        [int(round(float(x) * ppm)) + pad_px, int(round((h_mm - float(y)) * ppm)) + pad_px]
        for x, y in ring
    ]
    return np.array(pts, dtype=np.int32)


def _rasterize_polys(polys, img_w: int, img_h: int, h_mm: float, ppm: float, pad_px: int) -> np.ndarray:
    mask = np.zeros((img_h, img_w), dtype=np.uint8)
    for d in polys or []:
        outer = d.get("outer") or []
        if len(outer) < 3:
            continue
        p = np.zeros((img_h, img_w), dtype=np.uint8)
        cv2.fillPoly(p, [_mm_ring_to_px(outer, h_mm, ppm, pad_px)], 255)
        for h in d.get("holes") or []:
            if len(h) >= 3:
                cv2.fillPoly(p, [_mm_ring_to_px(h, h_mm, ppm, pad_px)], 0)
        mask = cv2.bitwise_or(mask, p)
    return mask


def _rasterize_outline(board: dict, img_w: int, img_h: int, h_mm: float, ppm: float, pad_px: int) -> np.ndarray:
    mask = np.zeros((img_h, img_w), dtype=np.uint8)
    cv2.fillPoly(mask, [_mm_ring_to_px(board["outline"], h_mm, ppm, pad_px)], 255)
    for c in board.get("cutouts") or []:
        ring = c.get("outer") if isinstance(c, dict) else c
        if ring and len(ring) >= 3:
            cv2.fillPoly(mask, [_mm_ring_to_px(ring, h_mm, ppm, pad_px)], 0)
    return mask


def _fit(im: Image.Image, tw: int, th: int, bg=(15, 19, 28)) -> Image.Image:
    c = Image.new("RGB", (tw, th), bg)
    rgb = im.convert("RGB")
    s = min((tw - 16) / rgb.width, (th - 16) / rgb.height)
    nw, nh = max(1, int(rgb.width * s)), max(1, int(rgb.height * s))
    c.paste(rgb.resize((nw, nh), Image.Resampling.LANCZOS), ((tw - nw) // 2, (th - nh) // 2))
    return c


def _draw_panel(
    outline: np.ndarray,
    fills: list[tuple[np.ndarray, tuple[int, int, int]]],
    bg=(15, 19, 28),
    board_base=(28, 34, 46),
    edge=(110, 130, 165),
) -> Image.Image:
    h, w = outline.shape
    canvas = np.full((h, w, 3), bg, dtype=np.uint8)
    canvas[outline > 0] = board_base
    for m, col in fills:
        canvas[(m > 0) & (outline > 0)] = col
    cnts, _ = cv2.findContours(outline, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    cv2.drawContours(canvas, cnts, -1, edge, thickness=3, lineType=cv2.LINE_AA)
    return Image.fromarray(canvas, mode="RGB")


def _rgb_hex(rgb) -> str:
    return f"#{int(rgb[0]):02X}{int(rgb[1]):02X}{int(rgb[2]):02X}"


def build_explainer(
    board_ir_path: Path,
    source_png: Path | None,
    render_3d_png: Path | None,
    out_png: Path,
    title_zh: str | None = None,
    soldermask_override: str | None = None,
) -> dict:
    ir = load_board_ir(board_ir_path)
    board = ir["boards"][0]
    w_mm = float(board["width_mm"])
    h_mm = float(board["height_mm"])
    proj = ir.get("project") or {}
    color_key = soldermask_override or board.get("soldermask") or proj.get("soldermask") or ir.get("soldermask") or "green"
    finish = board.get("finish") or proj.get("finish") or ir.get("finish") or "ENIG"
    metrics = board.get("metrics") or {}

    mats = _load_materials()
    sm = mats["soldermasks"].get(color_key, mats["soldermasks"]["green"])
    fin = mats["finishes"].get(finish, mats["finishes"]["ENIG"])
    bare_rgb = tuple(mats["bare_fr4"]["rgb"])
    dark_rgb = tuple(sm["mask_no_copper_rgb"])
    light_rgb = tuple(sm["mask_over_copper_rgb"])
    silk_rgb = tuple(sm["silk_rgb"])
    metal_rgb = tuple(fin["finish_base_rgb"])
    is_white_board = color_key == "white"

    ppm = 16.0
    pad_px = 24
    img_w = int(round(w_mm * ppm)) + pad_px * 2
    img_h = int(round(h_mm * ppm)) + pad_px * 2

    outline = _rasterize_outline(board, img_w, img_h, h_mm, ppm, pad_px)
    layers = board.get("layers") or {}
    m_copper = _rasterize_polys(layers.get("top_copper"), img_w, img_h, h_mm, ppm, pad_px)
    m_gold = _rasterize_polys(layers.get("top_gold"), img_w, img_h, h_mm, ppm, pad_px)
    m_bare = _rasterize_polys(layers.get("top_bare"), img_w, img_h, h_mm, ppm, pad_px)
    m_silk = _rasterize_polys(layers.get("top_silk"), img_w, img_h, h_mm, ppm, pad_px)

    # Compute exact area percentages of board area
    board_px = max(1, int(np.count_nonzero(outline)))
    pct_copper_under = 100.0 * np.count_nonzero((m_copper > 0) & (m_gold == 0) & (outline > 0)) / board_px
    pct_bare = 100.0 * np.count_nonzero((m_bare > 0) & (outline > 0)) / board_px
    pct_gold_top = 100.0 * np.count_nonzero((m_gold > 0) & (outline > 0)) / board_px
    pct_silk = 100.0 * np.count_nonzero((m_silk > 0) & (outline > 0)) / board_px

    # Build the 6 panels
    # 1. Source image
    p1 = Image.open(source_png).convert("RGB") if (source_png and source_png.exists()) else _draw_panel(outline, [])

    # 2. Soldermask base + copper-under-mask highlight (two-tone color layer)
    p2 = _draw_panel(
        outline,
        [(m_copper, light_rgb)],
        board_base=dark_rgb,
        edge=(180, 195, 220) if not is_white_board else (110, 130, 165),
    )

    # 3. Bare FR-4 substrate (GTS opening with NO copper)
    p3 = _draw_panel(
        outline,
        [(m_bare, bare_rgb)],
        board_base=(26, 31, 42),
        edge=(115, 132, 160),
    )

    # 4. Exposed ENIG/HASL metal (GTL copper + GTS opening)
    p4 = _draw_panel(
        outline,
        [(m_gold, metal_rgb)],
        board_base=(26, 31, 42),
        edge=(115, 132, 160),
    )

    # 5. Top Silkscreen (white ink on dark boards; BLACK ink on white boards — show on light-slate plate for white board!)
    if is_white_board:
        p5 = _draw_panel(
            outline,
            [(m_silk, (18, 20, 24))],
            board_base=(232, 236, 242),
            edge=(120, 135, 160),
        )
    else:
        p5 = _draw_panel(
            outline,
            [(m_silk, (255, 255, 255))],
            board_base=(26, 31, 42),
            edge=(115, 132, 160),
        )

    # 6. Final Composite (real 3D render if provided, else exact 2D stackup)
    if render_3d_png and render_3d_png.exists():
        p6 = Image.open(render_3d_png).convert("RGB")
    else:
        p6 = _draw_panel(
            outline,
            [(m_copper, light_rgb), (m_bare, bare_rgb), (m_gold, metal_rgb), (m_silk, silk_rgb)],
            board_base=dark_rgb,
            edge=(180, 195, 220),
        )

    color_zh = sm.get("label_zh", color_key)
    fin_zh = "沉金 ENIG" if finish.upper() == "ENIG" else "有铅喷锡 HASL"
    silk_zh = "黑色丝印（白油自动切黑）" if is_white_board else "白色丝印（标准白墨）"
    mask_desc = (
        f"纯白阻焊 {_rgb_hex(dark_rgb)}（白油盖铜微亮 {_rgb_hex(light_rgb)}）"
        if is_white_board
        else f"无铜深色 {_rgb_hex(dark_rgb)} + 盖油铺铜亮色 {_rgb_hex(light_rgb)}"
    )

    panels = [
        (
            "1. 输入参考原图",
            "原始插画（零 IP 扁平微缩徽章）",
            p1,
            [],
            f"尺寸 {w_mm:.1f} × {h_mm:.1f} mm",
        ),
        (
            f"2. 阻焊底色 + 盖油铺铜",
            f"GTL 铜皮藏在阻焊油下 → 变亮一档色",
            p2,
            [("无铜阻焊", dark_rgb), ("盖油铺铜", light_rgb)],
            f"盖油铺铜面积 {pct_copper_under:.1f}%",
        ),
        (
            "3. 裸基材层 (GTS 开窗无铜)",
            "挖掉阻焊不铺铜 → 露出 FR-4 暖卡其玻纤",
            p3,
            [("裸 FR-4 基材", bare_rgb)],
            f"裸基材面积 {pct_bare:.1f}%（无油墨变色魔法）",
        ),
        (
            f"4. 金属露金层 ({fin_zh})",
            "GTL 铺铜 + GTS 阻焊开窗 → 表面金属化",
            p4,
            [(fin_zh, metal_rgb)],
            f"顶面 {pct_gold_top:.1f}% · 双面总露金 {metrics.get('total_gold_pct', pct_gold_top):.2f}% (≤18%免费)",
        ),
        (
            f"5. 字符丝印层 (GTO)",
            silk_zh,
            p5,
            [("顶层丝印", silk_rgb)],
            f"丝印覆盖 {pct_silk:.1f}%（线条与表情细节）",
        ),
        (
            "6. 五层物理叠合 · 真 PCB 成品",
            "以上 4 个物理工艺层在工厂叠压出真板",
            p6,
            [("阻焊", dark_rgb), ("盖铜", light_rgb), ("基材", bare_rgb), ("金属", metal_rgb), ("丝印", silk_rgb)],
            f"嘉立创标准工艺 · 100% 可打板",
        ),
    ]

    # Layout 3 columns x 2 rows (16:9-ish presentation card)
    pw, ph = 420, 420
    pad_x, pad_y = 26, 26
    card_head_h = 56
    card_foot_h = 64
    card_w = pw
    card_h = card_head_h + ph + card_foot_h
    margin = 32
    top_h = 104

    W = margin * 2 + card_w * 3 + pad_x * 2
    H = top_h + card_h * 2 + pad_y + margin

    canvas = Image.new("RGB", (W, H), (12, 16, 24))
    draw = ImageDraw.Draw(canvas)
    f_h1 = _font(32)
    f_sub = _font(17)
    f_ct = _font(19)
    f_cs = _font(13)
    f_ft = _font(13)

    disp_title = title_zh or board.get("name") or board_ir_path.parent.name
    draw.text(
        (margin, 20),
        f"PCB 物理工艺分层揭秘 · 【{color_zh}板】{disp_title}",
        fill=(246, 248, 252),
        font=f_h1,
    )
    draw.text(
        (margin, 64),
        f"不靠彩印！纯靠「{mask_desc} + 裸 FR-4 基材 + {fin_zh} + {silk_zh}」叠出丰富层次",
        fill=(170, 184, 206),
        font=f_sub,
    )

    for i, (ptitle, psub, pim, swatches, foot_text) in enumerate(panels):
        row, col_i = divmod(i, 3)
        x0 = margin + col_i * (card_w + pad_x)
        y0 = top_h + row * (card_h + pad_y)

        # Card background & border
        draw.rounded_rectangle([x0, y0, x0 + card_w, y0 + card_h], radius=12, fill=(20, 26, 38), outline=(52, 64, 88), width=2)
        draw.text((x0 + 14, y0 + 10), ptitle, fill=(242, 208, 107), font=f_ct)
        draw.text((x0 + 14, y0 + 34), psub, fill=(162, 176, 200), font=f_cs)

        # Image area
        fitted = _fit(pim, pw - 12, ph - 12, bg=(14, 18, 26))
        canvas.paste(fitted, (x0 + 6, y0 + card_head_h + 6))

        # Swatch pills + footer metrics
        sy = y0 + card_head_h + ph + 8
        sx = x0 + 14
        for s_name, s_rgb in swatches:
            draw.rounded_rectangle([sx, sy, sx + 16, sy + 16], radius=4, fill=s_rgb, outline=(180, 190, 210), width=1)
            sx += 22
            draw.text((sx, sy - 1), s_name, fill=(215, 224, 240), font=f_ft)
            bbox = draw.textbbox((sx, sy - 1), s_name, font=f_ft)
            sx = bbox[2] + 12

        draw.text((x0 + 14, sy + 24), foot_text, fill=(148, 165, 192), font=f_ft)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png)
    return {
        "out_png": str(out_png),
        "color": color_key,
        "pct_copper_under": round(pct_copper_under, 2),
        "pct_bare": round(pct_bare, 2),
        "pct_gold_top": round(pct_gold_top, 2),
        "pct_silk": round(pct_silk, 2),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("board_ir", type=Path)
    ap.add_argument("--source", type=Path, default=None)
    ap.add_argument("--render-3d", type=Path, default=None)
    ap.add_argument("--title", default=None)
    ap.add_argument("--soldermask", default=None)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    res = build_explainer(args.board_ir, args.source, args.render_3d, args.out, args.title, args.soldermask)
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
