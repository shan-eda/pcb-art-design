"""
PCB Craft Studio — Real EasyEDA Pro Native Render Verification & Visual Comparison Tool

Runs a full truth-verification pipeline on one or more art-PCB cases:
  1. (Optional) Image / Recipe -> `craft_engine.py` -> `board_ir.json`
  2. Offline 3D studio render via `render_html.py` -> `preview_3d.html`, `preview_iso.png`, `preview_front.png`
  3. Live EasyEDA Pro v4.1+ push via `push_eda.py --push --drc --export-gerber --capture-preview`
     to capture **EasyEDA Pro's OWN native 2D & 3D rendered screenshots** (`lceda_2d_*.png`, `lceda_3d_*.png`)
  4. Composites a clean labeled 4-panel side-by-side truth comparison sheet:
       [Source Art / IR] | [Our 3D Studio Preview] | [EasyEDA Pro Native 2D] | [EasyEDA Pro Native 3D]

Usage:
  # Verify an already-built board_ir.json (2D or 3D multi-board):
  python scripts/verify_lceda_render.py ^
    --board-ir examples/christmas_tree_art/board_ir_2d.json ^
    --source-image examples/christmas_tree_art/source_tree.png ^
    --out-dir examples/christmas_tree_art/lceda_verify ^
    --headless

  # Batch-verify a JSON manifest of cases:
  python scripts/verify_lceda_render.py --manifest cases.json --out-dir out_verify --headless
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps

SCRIPTS_DIR = Path(__file__).resolve().parent


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _auto_crop_canvas(im: Image.Image, pad_frac: float = 0.06) -> Image.Image:
    """
    Gently crop uniform border margins from EasyEDA Pro canvas screenshots so
    the PCB artwork fills its comparison panel cleanly without losing context.
    """
    rgb = im.convert("RGB")
    w, h = rgb.size
    if w < 100 or h < 100:
        return rgb
    # Estimate corner background color from 4 corners
    corners = [rgb.getpixel((4, 4)), rgb.getpixel((w - 5, 4)), rgb.getpixel((4, h - 5)), rgb.getpixel((w - 5, h - 5))]
    bg = tuple(sorted(c[i] for c in corners)[1] for i in range(3))

    import numpy as np
    arr = np.asarray(rgb, dtype=np.int16)
    diff = np.abs(arr - np.array(bg, dtype=np.int16)).max(axis=2)
    ys, xs = np.where(diff > 18)
    if len(xs) < 200:
        return rgb
    x0, x1 = int(xs.min()), int(xs.max())
    y0, y1 = int(ys.min()), int(ys.max())
    bw, bh = x1 - x0, y1 - y0
    if bw < 20 or bh < 20:
        return rgb
    pad_x = int(max(12, bw * pad_frac))
    pad_y = int(max(12, bh * pad_frac))
    return rgb.crop((max(0, x0 - pad_x), max(0, y0 - pad_y), min(w, x1 + pad_x), min(h, y1 + pad_y)))


def build_comparison_sheet(
    panels: list[tuple[str, str, Path | None, bool]],
    out_path: Path,
    title: str,
    subtitle: str = "",
    panel_size: tuple[int, int] = (560, 620),
) -> Path:
    """
    Composite labeled visual panels into a clean dark-studio comparison PNG.
    Each panel entry is `(title_label, sub_label, image_path_or_None, auto_crop_bool)`.
    """
    pw, ph = panel_size
    gap = 20
    margin = 24
    header_h = 84
    label_h = 54
    n = len(panels)

    total_w = margin * 2 + n * pw + max(0, n - 1) * gap
    total_h = margin * 2 + header_h + label_h + ph

    canvas = Image.new("RGB", (total_w, total_h), (16, 20, 28))
    draw = ImageDraw.Draw(canvas)

    f_title = _load_font(26)
    f_sub = _load_font(16)
    f_lbl = _load_font(18)
    f_lbl_sub = _load_font(13)

    draw.text((margin, margin), title, fill=(244, 246, 250), font=f_title)
    if subtitle:
        draw.text((margin, margin + 38), subtitle, fill=(162, 174, 194), font=f_sub)

    top_y = margin + header_h
    for idx, (lbl, sub, img_path, do_crop) in enumerate(panels):
        x0 = margin + idx * (pw + gap)
        # Card frame
        draw.rounded_rectangle(
            (x0, top_y, x0 + pw, top_y + label_h + ph),
            radius=12,
            fill=(24, 30, 42),
            outline=(52, 64, 86),
            width=2,
        )
        draw.text((x0 + 14, top_y + 8), lbl, fill=(240, 210, 118), font=f_lbl)
        if sub:
            draw.text((x0 + 14, top_y + 32), sub, fill=(166, 178, 198), font=f_lbl_sub)

        img_box_y = top_y + label_h
        if img_path and Path(img_path).is_file():
            im = Image.open(img_path).convert("RGBA")
            # Composite transparent PNGs onto clean dark studio surface
            bg_tile = Image.new("RGBA", im.size, (18, 22, 30, 255))
            im_rgb = Image.alpha_composite(bg_tile, im).convert("RGB")
            if do_crop:
                im_rgb = _auto_crop_canvas(im_rgb)
            fitted = ImageOps.contain(im_rgb, (pw - 20, ph - 20), method=Image.Resampling.LANCZOS)
            px = x0 + (pw - fitted.width) // 2
            py = img_box_y + (ph - fitted.height) // 2
            canvas.paste(fitted, (px, py))
        else:
            draw.text(
                (x0 + pw // 2 - 70, img_box_y + ph // 2 - 10),
                "(Not available)",
                fill=(130, 140, 160),
                font=f_lbl,
            )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path)
    return out_path


def _run_py(script_name: str, args: list[str], timeout: int = 360) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(SCRIPTS_DIR / script_name), *args]
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def verify_case(
    *,
    name: str,
    board_ir_path: Path,
    out_dir: Path,
    source_image: Path | None = None,
    layout: str = "separate-boards",
    headless: bool = True,
    destroy_after: bool = False,
    skip_render: bool = False,
    lceda_exe: str | None = None,
) -> dict[str, Any]:
    """Run full offline render + live EasyEDA Pro push/DRC/Gerber/Native2D+3D capture + comparison sheet."""
    out_dir.mkdir(parents=True, exist_ok=True)
    board_ir_path = board_ir_path.resolve()

    # 1. Offline 3D Studio Render (or reuse existing adjacent preview PNGs if skip_render)
    render_dir = out_dir / "our_preview"
    html_path = render_dir / "preview_3d.html"
    if not skip_render:
        r_ren = _run_py("render_html.py", [str(board_ir_path), "--out-html", str(html_path), "--out-png-dir", str(render_dir)])
        if r_ren.returncode != 0:
            raise RuntimeError(f"render_html.py failed:\n{r_ren.stdout}\n{r_ren.stderr}")
        our_iso = render_dir / "preview_iso.png"
        our_front = render_dir / "preview_front.png"
    else:
        our_iso = board_ir_path.parent / "preview_iso.png"
        our_front = board_ir_path.parent / "preview_front.png"

    # 2. Live EasyEDA Pro Push + DRC + Gerber + Native 2D/3D Preview Capture
    js_path = out_dir / "import_eda.js"
    gerber_dir = out_dir / "gerber"
    lceda_pv_dir = out_dir / "lceda_native"
    push_json = out_dir / "push_summary.json"

    push_args = [
        str(board_ir_path),
        "--out-js", str(js_path),
        "--layout", layout,
        "--push",
        "--drc",
        "--export-gerber", str(gerber_dir),
        "--capture-preview", str(lceda_pv_dir),
        "--json-out", str(push_json),
    ]
    if headless:
        push_args.append("--headless")
    elif destroy_after:
        push_args.append("--destroy-after")
    if lceda_exe:
        push_args.extend(["--lceda-exe", lceda_exe])

    r_push = _run_py("push_eda.py", push_args, timeout=420)
    if r_push.returncode != 0:
        raise RuntimeError(f"push_eda.py failed:\n{r_push.stdout}\n{r_push.stderr}")

    summary = json.loads(push_json.read_text(encoding="utf-8"))

    # 2.5. Re-render interactive 3D Stand-Up HTML backed by EasyEDA Pro's AUTHENTIC 2D textures!
    lceda_3d_dir = out_dir / "lceda_3d_assembly"
    lceda_3d_html = out_dir / "preview_3d_lceda.html"
    r_lceda_ren = _run_py(
        "render_html.py",
        [
            str(board_ir_path),
            "--lceda-preview-dir", str(lceda_pv_dir),
            "--out-html", str(lceda_3d_html),
            "--out-png-dir", str(lceda_3d_dir),
        ],
    )
    if r_lceda_ren.returncode != 0:
        raise RuntimeError(f"render_html.py --lceda-preview-dir failed:\n{r_lceda_ren.stdout}\n{r_lceda_ren.stderr}")

    lceda_iso = lceda_3d_dir / "preview_iso.png"
    panel2_img = lceda_iso if lceda_iso.is_file() else (our_iso if our_iso.is_file() else our_front)
    panel2_sub = "render_html.py (True EasyEDA 2D Texture)" if lceda_iso.is_file() else "render_html.py (Offline WebGL/PBR)"

    # 3. Build 4-panel truth comparison PNG for each board in `summary["boards"]`
    comparisons: list[str] = []
    for b_res in summary.get("boards", []):
        bid = str(b_res.get("id", "main"))
        pv = b_res.get("previews") or {}
        p2d = Path(pv["preview2d"]["path"]) if isinstance(pv.get("preview2d"), dict) and pv["preview2d"].get("path") else None
        p3d_iso = Path(pv["preview3dIso"]["path"]) if isinstance(pv.get("preview3dIso"), dict) and pv["preview3dIso"].get("path") else None
        p3d = p3d_iso or (Path(pv["preview3d"]["path"]) if isinstance(pv.get("preview3d"), dict) and pv["preview3d"].get("path") else None)

        drc_info = b_res.get("drc") or {}
        drc_txt = f"DRC PASS (0 errors)" if drc_info.get("passed") else f"DRC errors={drc_info.get('errorCount')}"
        eng_txt = ""
        if isinstance(pv.get("engineInfo"), dict):
            eng_txt = f" | 3D Engine: {pv['engineInfo'].get('engine')} (ptNum={pv['engineInfo'].get('ptNum')})"

        panels: list[tuple[str, str, Path | None, bool]] = [
            ("1. Source / Reference", source_image.name if source_image else "Declarative JSON IR", source_image or (our_front if our_front.is_file() else None), False),
            ("2. Authentic 3D Assembly", panel2_sub, panel2_img, False),
            ("3. EasyEDA Pro Native 2D", f"openPcb2DPreview ({bid})", p2d, True),
            ("4. EasyEDA Pro Native 3D", f"openPcb3DPreview ({bid})", p3d, True),
        ]
        comp_path = out_dir / f"comparison_{bid}.png"
        build_comparison_sheet(
            panels=panels,
            out_path=comp_path,
            title=f"PCB Craft Studio Truth Check — {name} [{bid}]",
            subtitle=f"{b_res.get('width_mm')} x {b_res.get('height_mm')} mm | {drc_txt}{eng_txt}",
        )
        comparisons.append(str(comp_path.resolve()))

    return {
        "name": name,
        "board_ir": str(board_ir_path),
        "out_dir": str(out_dir.resolve()),
        "lceda_3d_html": str(lceda_3d_html.resolve()),
        "lceda_3d_iso_png": str(lceda_iso.resolve()) if lceda_iso.is_file() else None,
        "push_summary": summary,
        "comparisons": comparisons,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PCB Craft Studio — EasyEDA Pro Native Render Verification")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--board-ir", type=str, help="Single board_ir.json to verify")
    src.add_argument("--manifest", type=str, help="JSON list of verification cases [{name, board_ir, source_image?, layout?}]")

    parser.add_argument("--source-image", type=str, default=None, help="Optional original artwork PNG/JPG for panel 1")
    parser.add_argument("--name", type=str, default=None, help="Case label for --board-ir mode")
    parser.add_argument("--layout", choices=["separate-boards", "side-by-side"], default="separate-boards")
    parser.add_argument("--out-dir", type=str, required=True, help="Output directory for previews, Gerbers, and comparison sheets")
    parser.add_argument("--headless", action="store_true", help="Run EasyEDA Pro in managed headless mode")
    parser.add_argument("--visible-temp", action="store_true", help="Run in a temporary visible EasyEDA Pro window and destroy it on exit (never touches user windows)")
    parser.add_argument("--skip-render", action="store_true", help="Reuse existing preview_*.png adjacent to board_ir.json")
    parser.add_argument("--lceda-exe", type=str, default=None)
    args = parser.parse_args(argv)

    out_root = Path(args.out_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    use_headless = bool(args.headless) and not bool(args.visible_temp)
    destroy_after = bool(args.visible_temp)

    cases: list[dict[str, Any]] = []
    if args.board_ir:
        p = Path(args.board_ir).resolve()
        cases.append({
            "name": args.name or p.parent.name,
            "board_ir": str(p),
            "source_image": args.source_image,
            "layout": args.layout,
        })
    else:
        cases = json.loads(Path(args.manifest).read_text(encoding="utf-8"))

    reports = []
    for c in cases:
        cname = c["name"]
        case_out = out_root / cname if len(cases) > 1 else out_root
        print(f"\n[Verify EasyEDA Render] Running case: {cname} (headless={use_headless})...")
        rep = verify_case(
            name=cname,
            board_ir_path=Path(c["board_ir"]),
            out_dir=case_out,
            source_image=Path(c["source_image"]) if c.get("source_image") else None,
            layout=c.get("layout", args.layout),
            headless=use_headless,
            destroy_after=destroy_after,
            skip_render=args.skip_render,
            lceda_exe=args.lceda_exe,
        )
        reports.append(rep)
        for cp in rep["comparisons"]:
            print(f"  Comparison Sheet -> {cp}")

    rep_path = out_root / "verify_report.json"
    rep_path.write_text(json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[Verify EasyEDA Render] Completed {len(reports)} case(s). Report -> {rep_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
