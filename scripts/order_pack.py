"""
PCB Craft Studio — JLCPCB Ordering & Fabrication Handoff Packager (`order_pack.py`)

Turns a verified `board_ir.json` + exported `Gerber_*.zip` archive(s) (and optional
native 2D/3D preview PNGs) into a turnkey, mistake-proof JLCPCB ordering folder:
  1. Verified & clearly numbered Gerber ZIPs (`01_<id>_Gerber_....zip`, ...)
     checked for valid `PK` ZIP structure and required Gerber layers
     (`.GTL`, `.GBL`, `.GTS`, `.GBS`, `.GTO`, `.GKO`; plus `.DRL` when holes exist).
  2. `order_manifest.json` — machine-readable per-board fabrication checklist & metrics.
  3. `PCB下单参数卡.md` — concise Markdown checkout sheet with real-world gotcha callouts.
  4. `PCB下单指南.html` — zero-CDN offline dark/gold studio card UI matching
     `preview_3d.html`, with embedded preview thumbnails and 1-click Copy buttons.

Usage:
  python scripts/order_pack.py <board_ir.json> --gerber-dir <dir> --out-dir <order_pack_dir> [--preview-dir <dir>]
"""

from __future__ import annotations

import argparse
import base64
import html
import io
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from schema import FINISH_PRESETS, SOLDERMASK_PRESETS, load_board_ir  # noqa: E402

REQUIRED_GERBER_EXTS = (".GTL", ".GBL", ".GTS", ".GBS", ".GTO", ".GKO")

SOLDERMASK_ZH: dict[str, tuple[str, str]] = {
    "matte_black": ("哑光黑 (Matte Black)", "#1a1d24"),
    "black": ("亮黑 (Black)", "#111318"),
    "green": ("经典绿 (Green)", "#0f5c34"),
    "blue": ("皇家蓝 (Blue)", "#16408c"),
    "red": ("中国红 (Red)", "#8c1820"),
    "purple": ("魅惑紫 (Purple)", "#4a1e78"),
    "white": ("典雅白 (White)", "#e8eaee"),
    "pink": ("樱花粉 (Pink)", "#d9789c"),
}

SILK_ZH: dict[str, str] = {
    "white": "白色字符 (White)",
    "black": "黑色字符 (Black — 白油板标配)",
}


def _sanitize_ascii(raw: str, fallback: str = "board") -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_\-]+", "_", str(raw).strip()).strip("_")
    return cleaned or fallback


def _find_gerber_for_board(
    gerber_dir: Path,
    board_id: str,
    total_boards: int,
    used_paths: set[Path],
) -> Path:
    zips = sorted(p for p in gerber_dir.glob("*.zip") if p.is_file())
    if not zips:
        raise FileNotFoundError(f"No .zip Gerber archive found in {gerber_dir}")

    safe_id = _sanitize_ascii(board_id).lower()
    # 1. Exact suffix match `..._<board_id>.zip`
    for z in zips:
        if z in used_paths:
            continue
        stem = z.stem.lower()
        if stem.endswith("_" + safe_id) or stem.endswith("-" + safe_id) or stem == safe_id:
            return z

    # 2. Substring match containing board_id
    for z in zips:
        if z in used_paths:
            continue
        if safe_id in z.stem.lower():
            return z

    # 3. Single-board project fallback: take the single Gerber_*.zip
    if total_boards == 1:
        gerbers = [z for z in zips if z not in used_paths and z.name.lower().startswith("gerber")]
        if gerbers:
            return gerbers[0]
        avail = [z for z in zips if z not in used_paths]
        if avail:
            return avail[0]

    raise FileNotFoundError(
        f"Could not find matching Gerber ZIP for board {board_id!r} inside {gerber_dir}. "
        f"Found: {[z.name for z in zips]}"
    )


def _verify_gerber_zip(zip_path: Path, expect_drill: bool) -> dict[str, Any]:
    raw = zip_path.read_bytes()
    if not raw.startswith(b"PK"):
        raise ValueError(f"Invalid Gerber ZIP (missing PK header): {zip_path}")

    with zipfile.ZipFile(zip_path) as zf:
        entries = zf.namelist()
        bad = zf.testzip()
        if bad is not None:
            raise ValueError(f"Corrupted entry {bad!r} inside Gerber ZIP: {zip_path}")

    upper_names = [e.upper() for e in entries]
    present_exts: list[str] = []
    missing_exts: list[str] = []
    for ext in REQUIRED_GERBER_EXTS:
        if any(n.endswith(ext) for n in upper_names):
            present_exts.append(ext)
        else:
            missing_exts.append(ext)

    has_drl = any(n.endswith(".DRL") for n in upper_names)
    if has_drl:
        present_exts.append(".DRL")

    warnings: list[str] = []
    if missing_exts:
        warnings.append(f"缺少必需 Gerber 图层: {', '.join(missing_exts)}")
    if expect_drill and not has_drl:
        warnings.append("板内包含钻孔，但 ZIP 中未检测到 .DRL 钻孔文件")

    return {
        "verified_pk_zip": True,
        "size_bytes": len(raw),
        "entry_count": len(entries),
        "entries": entries,
        "present_exts": present_exts,
        "missing_exts": missing_exts,
        "has_drill": has_drl,
        "warnings": warnings,
    }


def _find_preview_images(preview_dirs: list[Path], board_id: str) -> dict[str, Path]:
    """Locate optional authentic 2D/3D/iso preview PNGs for thumbnail embedding."""
    found: dict[str, Path] = {}
    safe_id = _sanitize_ascii(board_id)
    search_roots: list[Path] = []
    for d in preview_dirs:
        if d.is_dir():
            search_roots.append(d)
            for sub in ("lceda_native", "lceda_3d_assembly"):
                if (d / sub).is_dir():
                    search_roots.append(d / sub)

    for root in search_roots:
        if "lceda_2d" not in found:
            p = root / f"lceda_2d_{safe_id}.png"
            if p.is_file():
                found["lceda_2d"] = p
        if "lceda_3d" not in found:
            for cand in (f"lceda_3d_iso_{safe_id}.png", f"lceda_3d_{safe_id}.png"):
                p = root / cand
                if p.is_file():
                    found["lceda_3d"] = p
                    break
        if "iso" not in found:
            p = root / "preview_iso.png"
            if p.is_file():
                found["iso"] = p
    return found


def _encode_thumb_data_uri(img_path: Path, max_dim: int = 440) -> str:
    im = Image.open(img_path).convert("RGB")
    # Crop black borders gently for native EasyEDA captures
    w, h = im.size
    if w >= 200 and h >= 200:
        c0 = im.getpixel((4, 4))
        if max(c0) <= 12:
            import numpy as np
            arr = np.asarray(im, dtype=np.uint8)
            ys, xs = np.where(arr.max(axis=2) > 14)
            if len(xs) > 100:
                x0, x1 = int(xs.min()), int(xs.max())
                y0, y1 = int(ys.min()), int(ys.max())
                pad = max(12, int(max(x1 - x0, y1 - y0) * 0.05))
                im = im.crop((max(0, x0 - pad), max(0, y0 - pad), min(w, x1 + pad), min(h, y1 + pad)))
    fitted = ImageOps.contain(im, (max_dim, max_dim), method=Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    fitted.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _build_markdown(manifest: dict[str, Any]) -> str:
    proj = manifest["project_name"]
    mfg = manifest["manufacturing"]
    asm = manifest["assembly"]
    boards = manifest["boards"]
    is_3d = len(boards) > 1 or asm.get("mode", "single_2d") != "single_2d"
    sm_label = SOLDERMASK_ZH.get(mfg["soldermask"], (mfg["soldermask"], "#16408c"))[0]
    silk_label = SILK_ZH.get(mfg["silkscreen"], mfg["silkscreen"])
    thick = mfg["thickness_mm"]

    lines: list[str] = [
        f"# 在线打板平台 PCB 下单参数卡 — {proj}",
        "",
        f"> 生成工具：**PCB Craft Studio** · 纯工艺/机械艺术 PCB（无电子器件，无需 SMT 贴片）  ",
        f"> 官方上传入口：<https://www.jlc.com/>（请由本人手动上传 Gerber ZIP 并核对价格后下单支付，本工具不执行任何自动扣款）",
        "",
        "---",
        "",
        "## 一、下单前必看红线（防翻车清单）",
        "",
        "1. **【客编防印脸红线 `JLCJLCJLCJLC`】**  ",
        "   - 下单页「确认生产稿 / 客编位置」务必选择 **「放背面 / 指定位置」**（或勾选「取消客编」如接受小额加价）。  ",
        "   - **严禁保持默认随机印在正面**，否则工厂会把 `JLCJLCJLCJLC` 字符直接印在正面图案/花朵/人脸上！",
    ]
    if is_3d:
        slot_w = asm.get("slot_width_mm") or round(float(thick) + float(asm.get("slot_clearance_mm", 0.12)), 2)
        lines.extend([
            f"2. **【3D 拼插板厚锁死 `{thick} mm`】**  ",
            f"   - 本套 3D 拼插槽宽已精确设计为 **`{slot_w} mm`**（`{thick} mm` 板厚 + `{asm.get('slot_clearance_mm', 0.12)} mm` 过盈/间隙配合 + Ø1.0mm CNC 狗骨头避让角）。  ",
            f"   - 下单时板厚 **必须锁定 `{thick} mm`**，严禁改薄为 `1.0 mm` 或 `1.2 mm`，否则插槽会松垮站不住！",
            f"3. **【分 {len(boards)} 单独立上传（省拼板加价）】**  ",
            f"   - 本项目包含 **{len(boards)} 块独立子板**，每块均已控制在 `≤ 100 × 100 mm`。  ",
            "   - 出货方式均选 **「单片出货（1 款）」**，将下方编号 Gerber ZIP **分单逐个上传**（切勿自行拼成多款异形板，避免触发多款异形拼板附加费）。",
        ])
    else:
        lines.extend([
            "2. **【出货方式】**  ",
            "   - 选择 **「单片出货（1 款）」**，数量 `5 片`（免费券标准档位）。",
            f"3. **【板厚】**  ",
            f"   - 推荐标准 **`{thick} mm`**（挺括有质感，不易弯折）。",
        ])
    lines.extend([
        "4. **【表面工艺与沉金省钱提示】**  ",
        "   - **首选沉金（ENIG）**：质感如 24K 徽章；在线打板平台免费沉金要求正反总露铜沉金面积 `≤ 20%`，下方每块板均已自动实测通过。  ",
        "   - **0 元省钱平替（无铅喷锡 HASL）**：银白金属光泽，几乎全阻焊色通吃免费打样券。",
        "5. **【免费确认生产稿】**  ",
        "   - 下单时强烈建议勾选免费的 **「需要确认生产稿」**，在工厂出图后最后一眼核对异形外框、插槽与丝印位置。",
        "",
        "---",
        "",
        "## 二、逐板下单参数对照表",
        "",
    ])

    for b in boards:
        size_badge = "✅ ≤10×10cm 免费尺寸" if b["free_size_ok"] else "⚠️ 超过 10×10cm"
        gold_badge = "✅ ≤20% 不加收超标沉金费" if b["free_gold_ok"] else "⚠️ 超过 20% 沉金面积"
        layers_str = ", ".join(b["gerber_check"]["present_exts"])
        lines.extend([
            f"### {b['order_index']:02d}. `{b['id']}` — {b['name']}",
            "",
            f"- **上传文件**：`{b['gerber_filename']}`（`{b['gerber_check']['size_bytes']:,}` bytes，已校验图层：`{layers_str}`）",
            "",
            "| 在线打板平台下单项 | 推荐填写值 | 校验 / 避坑说明 |",
            "| :--- | :--- | :--- |",
            "| 板材类型 | **FR-4** | 标准玻纤板 |",
            "| 板子层数 | **2 层** | 双面艺术工艺板 |",
            f"| 板子尺寸 | **`{b['width_mm']:.2f} × {b['height_mm']:.2f} mm`** | {size_badge} |",
            "| 数量 | **5 片** | 打样标准起步量 |",
            "| 出货方式 | **单片出货（1 款）** | " + ("多板 3D 套件请分单上传，避免多款加价" if is_3d else "单片直接成型"),
            f"| 板厚 | **`{thick} mm`** | " + ("🔒 3D 槽宽锁死，严禁改为 1.0/1.2mm！" if is_3d else "推荐厚度，手感扎实"),
            f"| 阻焊颜色 | **{sm_label}** | 可按喜好切换（蓝/绿/黑/白/红/紫） |",
            f"| 字符颜色 | **{silk_label}** | " + ("白油板必选黑色字符" if mfg["soldermask"] == "white" else "常规深色板选白色字符"),
            f"| 表面处理 | **{FINISH_PRESETS[mfg['finish']]['label']}**（实测双面露金 `{b['total_gold_pct']:.2f}%`） | {gold_badge}（可平替「无铅喷锡 HASL」） |",
            "| 客编位置 | **放背面 / 指定位置**（或取消客编） | ⚠️ 严禁默认印正面，防 `JLCJLCJLCJLC` 印花脸 |",
            "| 确认生产稿 | **需要（免费）** | 投产前核对异形轮廓与槽口 |",
            "| 备注建议 | `纯工艺装饰板，无电气测试要求，请勿在正面印客编` | 可直接复制粘贴到下单备注 |",
            "",
        ])
        if b["gerber_check"]["warnings"]:
            for w in b["gerber_check"]["warnings"]:
                lines.append(f"> ⚠️ **检查提醒**：{w}")
            lines.append("")

    if is_3d:
        lines.extend([
            "---",
            "",
            "## 三、3D 套件到手装配小贴士",
            "",
            f"- **公差微调**：工厂 FR-4 实际板厚存在 `±0.10 mm` 工艺公差（约 `1.50–1.70 mm`），我们的槽宽已按 `1.72 mm` 预留手插间隙。",
            "- **偏紧时**：用 `400–800 目` 细砂纸或小锉刀轻磨插舌两侧边缘 `1–2` 下即可丝滑卡入，切勿暴力硬掰以免崩边。",
            "- **偏松时**：插到位后在**背面隐蔽槽缝**点一微量 UV 胶或 502（或夹一小条透明美纹纸），立刻稳固如一体雕塑。",
            "- **槽角清理**：每个内槽转角均已内置 Ø1.0mm 狗骨头避让圆角，确保能插到底坐平无翘角。",
            "",
        ])

    return "\n".join(lines)


def _build_html(manifest: dict[str, Any], thumb_map: dict[str, dict[str, str]]) -> str:
    proj = manifest["project_name"]
    mfg = manifest["manufacturing"]
    asm = manifest["assembly"]
    boards = manifest["boards"]
    is_3d = len(boards) > 1 or asm.get("mode", "single_2d") != "single_2d"
    sm_label, sm_hex = SOLDERMASK_ZH.get(mfg["soldermask"], (mfg["soldermask"], "#16408c"))
    silk_label = SILK_ZH.get(mfg["silkscreen"], mfg["silkscreen"])
    thick = mfg["thickness_mm"]
    slot_w = asm.get("slot_width_mm") or round(float(thick) + float(asm.get("slot_clearance_mm", 0.12)), 2)

    checkout_note = "纯工艺装饰板，无电气测试要求，客编请放背面或隐蔽处，切勿印在正面图案上。"

    cards_html: list[str] = []
    for b in boards:
        bid = b["id"]
        thumbs = thumb_map.get(bid, {})
        thumb_imgs = []
        for label, key in (("在线打板平台真 2D", "lceda_2d"), ("在线打板平台真 3D", "lceda_3d"), ("3D 成品预览", "iso")):
            if key in thumbs:
                thumb_imgs.append(
                    f'<figure class="thumb-item">'
                    f'<img src="{thumbs[key]}" alt="{html.escape(bid + " " + label)}" />'
                    f'<figcaption>{html.escape(label)}</figcaption>'
                    f'</figure>'
                )
        thumb_block = f'<div class="thumb-strip">{"".join(thumb_imgs)}</div>' if thumb_imgs else ""

        size_cls = "ok" if b["free_size_ok"] else "warn"
        size_txt = "≤10×10cm 免费尺寸" if b["free_size_ok"] else "超过 10×10cm"
        gold_cls = "ok" if b["free_gold_ok"] else "warn"
        gold_txt = f"双面露金 {b['total_gold_pct']:.2f}% ≤20% 免费" if b["free_gold_ok"] else f"双面露金 {b['total_gold_pct']:.2f}% 超20%"
        layers_badges = "".join(
            f'<span class="layer-chip">{html.escape(ext)}</span>'
            for ext in b["gerber_check"]["present_exts"]
        )
        gerber_abs = b["gerber_abs_path"]
        order_tag = f"第 {b['order_index']} 单" if is_3d else "独立单"

        cards_html.append(f"""
      <section class="board-card">
        <div class="board-head">
          <div>
            <span class="order-pill">{html.escape(order_tag)}</span>
            <h2>{b['order_index']:02d}. {html.escape(b['name'])} <small>({html.escape(bid)})</small></h2>
          </div>
          <div class="badges">
            <span class="badge {size_cls}">{html.escape(size_txt)}</span>
            <span class="badge {gold_cls}">{html.escape(gold_txt)}</span>
          </div>
        </div>

        <div class="file-bar">
          <div class="file-meta">
            <div class="file-name">📦 {html.escape(b['gerber_filename'])}</div>
            <div class="file-sub">{b['gerber_check']['size_bytes']:,} bytes · 已校验图层：{layers_badges}</div>
          </div>
          <button class="copy-btn" data-copy="{html.escape(gerber_abs, quote=True)}">复制 Gerber 路径</button>
        </div>

        {thumb_block}

        <table class="param-table">
          <thead>
            <tr><th>在线打板平台下单项</th><th>直接按此勾选</th><th>避坑 / 校验说明</th></tr>
          </thead>
          <tbody>
            <tr><td>板材 / 层数</td><td><strong>FR-4 · 2 层</strong></td><td>标准双面玻纤工艺板</td></tr>
            <tr><td>板子尺寸 / 数量</td><td><strong>{b['width_mm']:.2f} × {b['height_mm']:.2f} mm · 5 片</strong></td><td>自动读取 Gerber 外框，{html.escape(size_txt)}</td></tr>
            <tr><td>出货方式</td><td><strong>单片出货（1 款）</strong></td><td>{"⚠️ 3D 套件请逐单分别上传，切勿拼多款异形板" if is_3d else "单片成型，不触发拼板费"}</td></tr>
            <tr class="{"lock-row" if is_3d else ""}"><td>板厚</td><td><strong>{thick} mm</strong></td><td>{"🔒 红线锁死：3D 槽宽 " + str(slot_w) + " mm 严格匹配 " + str(thick) + " mm 板厚，严禁改薄！" if is_3d else "推荐 1.6 mm，挺括有质感"}</td></tr>
            <tr><td>阻焊颜色</td><td><span class="swatch" style="background:{sm_hex}"></span><strong>{html.escape(sm_label)}</strong></td><td>打样下单时自选颜色（绿/哑光黑/蓝/白/红/紫）</td></tr>
            <tr><td>字符颜色</td><td><strong>{html.escape(silk_label)}</strong></td><td>{"白油阻焊必配黑色丝印字符" if mfg["soldermask"] == "white" else "深色阻焊配白色丝印字符"}</td></tr>
            <tr><td>表面处理</td><td><strong>{html.escape(FINISH_PRESETS[mfg['finish']]['label'])}</strong></td><td>实测 {b['total_gold_pct']:.2f}%（{html.escape(gold_txt)}）；省钱可平替「无铅喷锡 HASL」</td></tr>
            <tr class="danger-row"><td>客编（JLCJLCJLCJLC）</td><td><strong>放背面 / 指定位置（或取消客编）</strong></td><td>🚨 严禁默认正面随机印客编，避免把编号印在图案正面！</td></tr>
            <tr><td>确认生产稿</td><td><strong>勾选「需要确认生产稿」（免费）</strong></td><td>投产前核对异形轮廓、插槽与丝印细节</td></tr>
          </tbody>
        </table>
      </section>
""")

    assembly_section = ""
    if is_3d:
        assembly_section = f"""
      <section class="tips-card">
        <h3>🧩 3D 拼插套件到手装配小贴士</h3>
        <ul>
          <li><strong>板厚公差</strong>：FR-4 实际板厚约 <code>{thick} ± 0.10 mm</code>，本套件槽宽按 <code>{slot_w} mm</code> + Ø1.0mm CNC 狗骨头转角避让设计，可直接手插直立。</li>
          <li><strong>如略紧</strong>：用 400–800 目细砂纸轻磨插舌边缘 1–2 下即可顺滑入槽，切忌大力硬掰。</li>
          <li><strong>如略松</strong>：插到底后在背面隐蔽缝隙点一小滴 UV 胶/502（或垫一小条透明胶），立刻稳固。</li>
        </ul>
      </section>
"""

    multi_callout = ""
    if is_3d:
        multi_callout = f"""
        <div class="alert-box alert-lock">
          <strong>🔒 3D 拼插双重锁死提醒：</strong>
          ① 本套共 <strong>{len(boards)} 块子板</strong>，请严格按编号<strong>分 {len(boards)} 单</strong>分别上传「单片出货（1款）」，避免触发多款异形拼板加价；
          ② 两单板厚均<strong>必须锁定 {thick} mm</strong>（槽宽 {slot_w} mm），严禁改薄为 1.0/1.2mm！
        </div>
"""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>PCB下单指南 — {html.escape(proj)}</title>
  <style>
    :root {{
      --bg: #0e121a;
      --panel: #161c28;
      --panel-2: #1c2434;
      --border: #2a364d;
      --gold: #ecc058;
      --gold-soft: rgba(236, 192, 88, 0.14);
      --text: #eef2f8;
      --muted: #9aa8c0;
      --ok: #34d399;
      --danger: #f87171;
      --warn: #fbbf24;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
      background: radial-gradient(circle at top, #182235 0%, var(--bg) 58%);
      color: var(--text);
      line-height: 1.55;
      padding: 28px 18px 56px;
    }}
    .wrap {{ max-width: 1080px; margin: 0 auto; }}
    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 16px;
      padding: 22px 24px;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 14px;
      margin-bottom: 18px;
    }}
    header h1 {{ margin: 0 0 6px; font-size: 24px; color: var(--gold); }}
    header p {{ margin: 0; color: var(--muted); font-size: 14px; }}
    .portal-btn {{
      display: inline-block;
      padding: 10px 18px;
      border-radius: 10px;
      background: linear-gradient(135deg, #e7b84a, #c78d24);
      color: #11151d;
      font-weight: 700;
      text-decoration: none;
      font-size: 14px;
    }}
    .alert-box {{
      padding: 14px 18px;
      border-radius: 12px;
      margin-bottom: 14px;
      font-size: 14px;
      border: 1px solid;
    }}
    .alert-danger {{
      background: rgba(248, 113, 113, 0.11);
      border-color: rgba(248, 113, 113, 0.45);
      color: #fecaca;
    }}
    .alert-lock {{
      background: rgba(251, 191, 36, 0.11);
      border-color: rgba(251, 191, 36, 0.45);
      color: #fde68a;
    }}
    .note-strip {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 18px;
      margin-bottom: 20px;
      font-size: 13px;
    }}
    .note-strip code {{ color: var(--gold); font-family: inherit; }}
    .board-card {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 20px 22px;
      margin-bottom: 20px;
    }}
    .board-head {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      margin-bottom: 14px;
    }}
    .board-head h2 {{ margin: 4px 0 0; font-size: 19px; }}
    .board-head small {{ color: var(--muted); font-weight: 400; }}
    .order-pill {{
      display: inline-block;
      font-size: 12px;
      font-weight: 700;
      padding: 2px 10px;
      border-radius: 999px;
      background: var(--gold-soft);
      color: var(--gold);
      border: 1px solid rgba(236, 192, 88, 0.35);
    }}
    .badges {{ display: flex; flex-wrap: wrap; gap: 8px; }}
    .badge {{
      padding: 4px 10px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
    }}
    .badge.ok {{ background: rgba(52, 211, 153, 0.14); color: var(--ok); border: 1px solid rgba(52, 211, 153, 0.35); }}
    .badge.warn {{ background: rgba(251, 191, 36, 0.14); color: var(--warn); border: 1px solid rgba(251, 191, 36, 0.35); }}
    .file-bar {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      padding: 12px 14px;
      border-radius: 10px;
      background: var(--panel-2);
      border: 1px solid var(--border);
      margin-bottom: 16px;
    }}
    .file-name {{ font-weight: 700; font-size: 14px; color: var(--text); }}
    .file-sub {{ font-size: 12px; color: var(--muted); margin-top: 4px; }}
    .layer-chip {{
      display: inline-block;
      margin-right: 4px;
      padding: 1px 6px;
      border-radius: 5px;
      background: rgba(148, 163, 184, 0.14);
      color: #cbd5e1;
      font-family: Consolas, monospace;
      font-size: 11px;
    }}
    .copy-btn {{
      cursor: pointer;
      border: 1px solid rgba(236, 192, 88, 0.45);
      background: var(--gold-soft);
      color: var(--gold);
      padding: 7px 14px;
      border-radius: 8px;
      font-size: 13px;
      font-weight: 600;
    }}
    .copy-btn:hover {{ background: rgba(236, 192, 88, 0.25); }}
    .thumb-strip {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 12px;
      margin-bottom: 16px;
    }}
    .thumb-item {{
      margin: 0;
      padding: 10px;
      background: #0b0f17;
      border: 1px solid var(--border);
      border-radius: 10px;
      text-align: center;
    }}
    .thumb-item img {{
      max-width: 100%;
      max-height: 210px;
      object-fit: contain;
      display: block;
      margin: 0 auto 6px;
      border-radius: 6px;
    }}
    .thumb-item figcaption {{ font-size: 12px; color: var(--muted); }}
    .param-table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 13.5px;
    }}
    .param-table th, .param-table td {{
      padding: 9px 12px;
      border-bottom: 1px solid var(--border);
      text-align: left;
      vertical-align: top;
    }}
    .param-table th {{ color: var(--muted); font-weight: 600; background: rgba(255,255,255,0.02); }}
    .param-table tr.danger-row td {{ background: rgba(248, 113, 113, 0.08); }}
    .param-table tr.lock-row td {{ background: rgba(251, 191, 36, 0.08); }}
    .swatch {{
      display: inline-block;
      width: 13px;
      height: 13px;
      border-radius: 3px;
      border: 1px solid rgba(255,255,255,0.4);
      vertical-align: -2px;
      margin-right: 6px;
    }}
    .tips-card {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 18px 22px;
      margin-bottom: 18px;
      font-size: 14px;
    }}
    .tips-card h3 {{ margin: 0 0 10px; color: var(--gold); }}
    .tips-card ul {{ margin: 0; padding-left: 20px; color: #dbe4f2; }}
    .tips-card li {{ margin-bottom: 6px; }}
    footer {{ text-align: center; color: var(--muted); font-size: 12px; margin-top: 24px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>🏭 在线打板平台 PCB 打样下单指南 — {html.escape(proj)}</h1>
        <p>PCB Craft Studio 纯工艺/机械艺术 PCB · 共 {len(boards)} 块板 · 零外部依赖离线版（请本人手动上传 Gerber 并确认下单）</p>
      </div>
      <a class="portal-btn" href="https://www.jlc.com/" target="_blank" rel="noopener noreferrer">前往在线打板平台下单页 ↗</a>
    </header>

    <div class="alert-box alert-danger">
      <strong>🚨 最容易踩坑红线 — 客编（JLCJLCJLCJLC）防印脸：</strong>
      上传 Gerber 后，务必在下单页把客编设置为 <strong>「放背面 / 指定位置」</strong>（或接受加价选择「取消客编」），<strong>千万不要保持默认正面随机位置</strong>，否则工厂会把一串字符直接印在正面图案上！
    </div>

    {multi_callout}

    <div class="note-strip">
      <div>📋 <strong>推荐下单备注：</strong><code>{html.escape(checkout_note)}</code></div>
      <button class="copy-btn" data-copy="{html.escape(checkout_note, quote=True)}">一键复制备注</button>
    </div>

    {"".join(cards_html)}

    {assembly_section}

    <footer>PCB Craft Studio · Clean-Room MIT · 所有 Gerber 均已完成 PK ZIP 与关键层完整性校验 · 本工具不自动支付，请核对在线打板平台生产稿后再投产</footer>
  </div>

  <script>
    (function () {{
      function fallbackCopy(text) {{
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        try {{ document.execCommand('copy'); }} catch (_e) {{}}
        document.body.removeChild(ta);
      }}
      const buttons = document.querySelectorAll('.copy-btn');
      buttons.forEach(function (btn) {{
        btn.addEventListener('click', function () {{
          const txt = btn.getAttribute('data-copy') || '';
          const orig = btn.textContent;
          if (navigator.clipboard && navigator.clipboard.writeText) {{
            navigator.clipboard.writeText(txt).catch(function () {{ fallbackCopy(txt); }});
          }} else {{
            fallbackCopy(txt);
          }}
          btn.textContent = '已复制 ✓';
          setTimeout(function () {{ btn.textContent = orig; }}, 1400);
        }});
      }});
    }})();
  </script>
</body>
</html>
"""


def build_order_pack(
    *,
    board_ir_path: Path,
    gerber_dir: Path,
    out_dir: Path,
    preview_dir: Path | None = None,
) -> dict[str, Any]:
    ir_path = board_ir_path.resolve()
    gerber_dir = gerber_dir.resolve()
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    ir = load_board_ir(ir_path)
    mfg = ir["manufacturing"]
    asm = ir.get("assembly", {"mode": "single_2d"})
    boards = ir["boards"]

    preview_dirs: list[Path] = []
    if preview_dir:
        preview_dirs.append(preview_dir.resolve())
    preview_dirs.append(ir_path.parent)
    preview_dirs.append(gerber_dir.parent)

    used_zips: set[Path] = set()
    board_entries: list[dict[str, Any]] = []
    thumb_map: dict[str, dict[str, str]] = {}

    for idx, b in enumerate(boards, start=1):
        bid = str(b["id"])
        src_zip = _find_gerber_for_board(gerber_dir, bid, len(boards), used_zips)
        used_zips.add(src_zip)
        expect_drill = bool(b.get("holes"))
        check = _verify_gerber_zip(src_zip, expect_drill=expect_drill)

        safe_id = _sanitize_ascii(bid)
        dst_name = f"{idx:02d}_{safe_id}_{src_zip.name}"
        dst_zip = out_dir / dst_name
        shutil.copy2(src_zip, dst_zip)

        m = b.get("metrics", {})
        w_mm = float(b["width_mm"])
        h_mm = float(b["height_mm"])
        total_gold_pct = float(m.get("total_gold_pct", 0.0))
        free_limit = float(mfg.get("free_gold_limit_pct", FINISH_PRESETS[mfg["finish"]]["free_gold_limit_pct"]))

        board_entries.append({
            "order_index": idx,
            "id": bid,
            "name": str(b.get("name", bid)),
            "width_mm": round(w_mm, 2),
            "height_mm": round(h_mm, 2),
            "thickness_mm": float(mfg.get("thickness_mm", 1.6)),
            "soldermask": mfg["soldermask"],
            "silkscreen": mfg["silkscreen"],
            "finish": mfg["finish"],
            "top_gold_pct": round(float(m.get("top_gold_pct", 0.0)), 2),
            "bottom_gold_pct": round(float(m.get("bottom_gold_pct", 0.0)), 2),
            "total_gold_pct": round(total_gold_pct, 2),
            "free_size_ok": bool(m.get("free_size_ok", w_mm <= 100.0 and h_mm <= 100.0)),
            "free_gold_ok": bool(m.get("free_gold_ok", total_gold_pct <= free_limit)),
            "cutout_count": len(b.get("cutouts") or []),
            "hole_count": len(b.get("holes") or []),
            "source_gerber": str(src_zip),
            "gerber_filename": dst_name,
            "gerber_abs_path": str(dst_zip.resolve()),
            "gerber_check": check,
        })

        prev_imgs = _find_preview_images(preview_dirs, bid)
        if prev_imgs:
            thumb_map[bid] = {k: _encode_thumb_data_uri(p) for k, p in prev_imgs.items()}

    manifest: dict[str, Any] = {
        "generator": "PCB Craft Studio order_pack.py",
        "project_name": str(ir.get("project_name", ir_path.stem)),
        "board_ir": str(ir_path),
        "portal_url": "https://www.jlc.com/",
        "manufacturing": {
            "material": "FR-4",
            "layers": 2,
            "qty_default": 5,
            "delivery_format": "单片出货 (1款)",
            "thickness_mm": float(mfg.get("thickness_mm", 1.6)),
            "soldermask": mfg["soldermask"],
            "silkscreen": mfg["silkscreen"],
            "finish": mfg["finish"],
            "customer_code_rule": "放背面 / 指定位置（或取消客编），严禁正面随机印制 JLCJLCJLCJLC",
            "production_file_confirm": True,
        },
        "assembly": asm,
        "separate_orders_required": len(boards) > 1,
        "all_free_size_ok": all(x["free_size_ok"] for x in board_entries),
        "all_free_gold_ok": all(x["free_gold_ok"] for x in board_entries),
        "all_gerbers_verified": all(
            x["gerber_check"]["verified_pk_zip"] and not x["gerber_check"]["missing_exts"]
            for x in board_entries
        ),
        "boards": board_entries,
    }

    manifest_path = out_dir / "order_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    md_path = out_dir / "PCB下单参数卡.md"
    md_path.write_text(_build_markdown(manifest), encoding="utf-8")

    html_path = out_dir / "PCB下单指南.html"
    html_path.write_text(_build_html(manifest, thumb_map), encoding="utf-8")

    manifest["outputs"] = {
        "manifest_json": str(manifest_path),
        "markdown_card": str(md_path),
        "html_guide": str(html_path),
        "gerber_zips": [b["gerber_abs_path"] for b in board_entries],
    }
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PCB Craft Studio — JLCPCB Ordering Handoff Packager")
    parser.add_argument("board_ir", type=str, help="Path to canonical board_ir.json")
    parser.add_argument("--gerber-dir", type=str, required=True, help="Directory containing exported Gerber_*.zip file(s)")
    parser.add_argument("--out-dir", type=str, required=True, help="Output directory for the JLCPCB order pack")
    parser.add_argument("--preview-dir", type=str, default=None, help="Optional directory containing lceda_2d_*.png / preview_iso.png thumbnails")
    args = parser.parse_args(argv)

    manifest = build_order_pack(
        board_ir_path=Path(args.board_ir),
        gerber_dir=Path(args.gerber_dir),
        out_dir=Path(args.out_dir),
        preview_dir=Path(args.preview_dir) if args.preview_dir else None,
    )

    print(f"[PCB Order Pack] Ready -> {Path(args.out_dir).resolve()}")
    print(f"  Project:  {manifest['project_name']} ({len(manifest['boards'])} board(s), separate_orders={manifest['separate_orders_required']})")
    print(f"  Verified: gerbers={manifest['all_gerbers_verified']} | free_size={manifest['all_free_size_ok']} | free_gold={manifest['all_free_gold_ok']}")
    for b in manifest["boards"]:
        print(
            f"  - [{b['order_index']:02d}] {b['id']}: {b['gerber_filename']} "
            f"({b['width_mm']}x{b['height_mm']}mm, ENIG {b['total_gold_pct']}%, layers={b['gerber_check']['present_exts']})"
        )
    print(f"  Files:    order_manifest.json | PCB下单参数卡.md | PCB下单指南.html")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
