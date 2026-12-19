---
name: pcb-art-2d
description: "Image-first, clean-room MIT 2D Art-PCB Studio skill (zero electronics). Give ONE image (PNG/JPG) or ask AI to generate clean original art -> automatically separate into 5 physical PCB craft layers (mask dark, copper light, 24K ENIG gold <=18%, crisp silkscreen, bare FR4) with watercolor/calligraphy line-art preservation & JLCPCB CAM 0.12mm silkscreen protection -> offline 8-color +/-0 pixel-calibrated preview (`headless_render.py` + `render_html.py`) -> 1-command EasyEDA Pro v4.1+ headless DRC=0, Gerber ZIP, `.epro2`, `.obj` export & optional Windows Desktop UIA auto color switch -> mistake-proof JLCPCB ordering handoff pack. Trigger words: 艺术PCB、2D艺术PCB、沉金艺术板、图片转PCB、挂件PCB、书签PCB、工艺PCB、嘉立创艺术板、pcb-art-2d."
---

# PCB Art 2D (`pcb-art-2d`)

> **Give ONE Image → 5 Physical PCB Craft Layers → ±0 Calibrated 8-Color Preview → 1-Click EasyEDA Pro DRC=0, Gerber & JLCPCB Order Pack**
> 100% clean-room MIT · Pure craft art PCB (**zero electronics, zero components, zero schematics**).

---

## Core Workflow: Image-First (给一张图，一站出板)

Users do **NOT** need to hand-write JSON or fight an EDA GUI. Start directly from **ONE image** (or generate a clean, zero-IP, craft-palette illustration first):

```text
Stage 1: 用户给 1 张图（或 AI 先出原创无版权草图）
   │
Stage 2: 一键分 5 层工艺 + 自动免费沉金控金 (<=18%) + CAM 防坑保护 (craft_engine.py --image)
   │      └─ 自动生成内部规范中间文件 board_ir.json（含 <=100×100mm 与 0.12mm 丝印退让）
Stage 3: 本地 ±0 校准 8 色 2D/3D 预览 + 六格工艺分层揭秘图 (headless_render.py / render_html.py / layer_explainer.py)
   │      └─ 全程离线纯 Python 渲染，不依赖任何客户端或浏览器插件
Stage 4: 【默认零客户端主交付】纯 Python 0.1 秒离线直出原生 `.epro2` 工程 (export_epro2.py)
   │      └─ 背面自动印标准 `JLCJLCJLCJLC` 客编占位符 → 用户打开网页端「文件 → 导入」一步到位（零客户端、零插件、零 CLI）
Stage 5: 【进阶可选】本地客户端 CLI 无头 DRC/Gerber (`push_eda.py`) + 防坑下单指南 (`order_pack.py`)
```

---

## Stage 1 & 2: Image → 5 Physical PCB Craft Layers (`craft_engine.py`)

A single soldermask color produces **5 distinct physical visual tones** on a standard 2-layer FR-4 PCB:
1. **Soldermask over FR-4 (`mask_dark`)** — deep, rich base tone (no copper underneath).
2. **Soldermask over Copper (`copper_light`)** — brighter raised metallic-tint relief.
3. **Exposed Copper + Surface Finish (`gold`)** — gleaming 24K **ENIG 沉金 (`#E6BC4E`)** or cool silver **HASL 喷锡 (`#A0A0A0`)**.
4. **Silkscreen (`silk`)** — crisp white ink (or jet-black `#000000` ink on white soldermask).
5. **Bare FR-4 Window (`bare_fr4`)** — exposed translucent fiberglass (`#AEAE67`), warmed automatically by masked backside copper backing when large (`> 50 mm²`) with zero extra ENIG cost.

### Primary Entrypoint — Direct Image Conversion (`--image`)

```powershell
# 1. Flat / enamel-pin style illustration (auto CIE Lab palette separation, optional hanging hole)
python scripts/craft_engine.py --image art.png --out out/board_ir.json --name MyArtPCB --width-mm 72 --soldermask green --finish ENIG --target-gold-pct 18.0

# 2. Shaded watercolor / ink / calligraphy artwork (`--preserve-lineart` preserves dark valleys & fine calligraphy strokes!)
python scripts/craft_engine.py --image bouquet.png --out out/board_ir.json --name Bouquet_2D --width-mm 74 --soldermask blue --no-hole --preserve-lineart

# 3. White soldermask + black silkscreen + warm Bare FR-4 illustration (explicit swatch map via --palette-json)
python scripts/craft_engine.py --image toast.png --out out/board_ir.json --name Toast_2D --width-mm 68 --soldermask white --palette-json palette.json
```

> **Automatic Internal IR (`board_ir.json`)**: `craft_engine.py` automatically outputs `board_ir.json` as the canonical millimeter-unit intermediate representation consumed by all downstream tools.
> **Optional Advanced Vector Mode (`--recipe`)**: When crisp procedural geometry (compasses, medallions, badges) is preferred over raster input, pass `--recipe craft_recipe.json` instead of `--image`.

### Automatic JLCPCB Free-Tier & CAM Guardrails

- **Exact 8 Official EasyEDA Pro / JLCPCB Soldermask Colors (`config/pcb_materials.json`)**:
  `green` (经典绿), `blue` (皇家蓝), `red` (中国红), `yellow` (黄色), `white` (白色 + 黑丝印), `black` (黑色), `purple` (紫色), `copper` (铜色 / alias `clear_fr4`) — all `8 × 2 = 16` no-copper & over-copper RGBs calibrated to **±0 integer RGB** directly from EasyEDA Pro v4.1.126!
- **Free-Tier Size & ENIG Gold Budget**: Enforces `<= 100 × 100 mm` (`free_size_ok`) and double-sided ENIG gold `<= 18%` (`free_gold_ok`, safely under JLCPCB's `20%` free ENIG ceiling) via the Aesthetic-First solver (keeps hero gold solid while demoting secondary regions to masked copper first).
- **Factory CAM Hardening**:
  - Copper/gold edge clearance `>= 0.35 mm`.
  - Silkscreen keep-out `>= 0.16 mm` around exposed gold pads/fills.
  - Silkscreen-to-bare-FR4 clearance `>= 0.12 mm` (carves `*_bare` around `*_silk` so factory CAM never clips black/white silkscreen strokes near soldermask openings!).
  - Automatic masked `bottom_copper` optical backing under large `top_bare` regions (`> 50 mm²`) for warmer translucent FR-4 tone at zero extra ENIG cost.

---

## Stage 3 & 4: Local Preview & Pure-Python Zero-Client `.epro2` Direct Export (`export_epro2.py` + `layer_explainer.py`)

**Recommended primary delivery (zero Desktop client, zero `.eext` plugin, zero CLI — works on Windows / macOS / Linux / Doubao):**

```powershell
# 1. Local +/-0 8-color 2D/3D PBR preview + 4x2 colorway wall
python scripts/headless_render.py out/board_ir.json --out-dir out/preview --views 2d_top,2d_bottom,3d_iso --color-matrix

# 2. 6-panel physical color-layer explainer poster (great for videos & tutorials)
python scripts/layer_explainer.py out/board_ir.json --source art.png --render-3d out/preview/render_3d_iso.png --out out/layer_explainer.png

# 3. Pure-Python 0.1s direct `.epro2` export (auto-stamps backside `JLCJLCJLCJLC` on Bottom Silkscreen!)
python scripts/export_epro2.py out/board_ir.json --out out/MyArt.epro2 --title MyArt
```

Then the user simply opens the web editor (`pro.lceda.cn`) -> **文件 → 导入 → 嘉立创EDA(专业版)** -> selects `MyArt.epro2` (verified DRC=0, 10-file Gerber exportable, backside `JLCJLCJLCJLC` ready for free "指定位置加客编").

---

## Stage 5 (Optional Advanced): One-Click EasyEDA Pro v4.1+ CLI Push (`push_eda.py`)

```powershell
# Compile-only (works offline anywhere, outputs node--check clean import_eda.js for CLI or manual 高级 -> 运行脚本)
python scripts/push_eda.py out/board_ir.json --out-js out/import_eda.js

# Full 1-command headless fabrication: push + DRC=0 + Gerber ZIP + .epro2 + .obj + native capture + Order Pack
python scripts/push_eda.py out/board_ir.json --out-js out/import_eda.js --push --headless --drc --export-gerber out/gerber --export-epro2 out/MyArt.epro2 --export-3d out/model3d --capture-preview out/lceda_native --order-pack out/order_pack

# Visible Desktop GUI mode + native Windows UIA auto color/finish switching (no mouse hijacking!)
python scripts/push_eda.py out/board_ir.json --push --drc --capture-preview out/lceda_red --ui-color red --ui-finish gold
```

- **Hole-Free Gerber Parity**: Automatically splits polygons with holes via Shapely before `PCB_PrimitiveFill.create` so EasyEDA Pro's Gerber exporter never fills in hollow gold rings or frames.
- **Safety Guarantee**: Never closes or kills user-opened EasyEDA Pro windows (`origin: "user"`); `--headless` auto-destroys only its own temporary hidden session.
- **Windows Sandbox Note**: All scripts run 100% offline in standard sandbox mode except `push_eda.py --push` (Named Pipe IPC to `lceda-pro.exe`) and `ui_color_probe.py` (Windows Desktop UIA), which require running outside the sandbox.

---

## Stage 4: ±0 Calibrated 8-Color Preview, Honest DFM Audit & Desktop UIA Color Switch

### 4A. Standalone Zero-Browser True-Color Renderer (`headless_render.py`)

Works on **BOTH** `board_ir.json` AND direct factory **`Gerber_*.zip`** archives — zero browser, zero EasyEDA Pro needed:

```powershell
# Render front/back/angled views + 4x2 exact 8-colorway wall directly from Gerber ZIP or board_ir.json
python scripts/headless_render.py out/gerber/Gerber_MyArt.zip --out-dir out/preview --views 2d_top,2d_bottom,3d_iso --color-matrix

# Compare ENIG (暖金 #E6BC4E) vs HASL (冷银 #A0A0A0)
python scripts/headless_render.py out/board_ir.json --out-dir out/preview_hasl --soldermask white --finish HASL --views 2d_top,3d_iso
```

### 4B. Offline Zero-CDN Interactive WebGL Viewer (`render_html.py`) & 5-Layer DFM Audit (`inspect_layers.py`)

```powershell
# Interactive zero-CDN HTML preview (supports authentic EasyEDA 2D textures via --lceda-preview-dir + 8-color switcher)
python scripts/render_html.py out/board_ir.json --lceda-preview-dir out/lceda_native --out-html out/preview.html --out-png-dir out/renders

# 5-layer physical breakdown PNG + honest 25 um/px JLCPCB linewidth DFM audit JSON
python scripts/inspect_layers.py out/board_ir.json --lceda-2d out/lceda_native/lceda_2d_main.png --out-png out/layer_breakdown.png --out-json out/dfm_audit.json

# Automated end-to-end EasyEDA Pro truth check + 4-panel comparison sheet
python scripts/verify_lceda_render.py --board-ir out/board_ir.json --source-image art.png --out-dir out/lceda_verify --headless
```

### 4C. Optional Windows Desktop UIA Color/Finish Switcher (`ui_color_probe.py`)

Switches EasyEDA Pro v4.1+ Desktop's right-hand Properties panel (`板子颜色` / `焊盘喷镀` / `板面`) via native `.NET System.Windows.Automation` `InvokePattern` — resolution-independent, DPI-safe, zero mouse movement:

```powershell
# 100% read-only inspection of all open EasyEDA Pro windows
python scripts/ui_color_probe.py --inspect

# Switch a specific open 2D Preview window to Crimson Red + ENIG Gold
python scripts/ui_color_probe.py --window-match "MyArt" --set-color red --set-finish ENIG
```

---

## Stage 5: Mistake-Proof JLCPCB Ordering Pack (`order_pack.py`)

```powershell
python scripts/order_pack.py out/board_ir.json --gerber-dir out/gerber --out-dir out/order_pack --preview-dir out/lceda_native
```

Generates `out/order_pack/` containing:
- Numbered, integrity-verified Gerber ZIP (`01_<id>_Gerber_*.zip`, verified `PK` + `.GTL/.GBL/.GTS/.GBS/.GTO/.GKO` + `.DRL` if holes exist).
- `order_manifest.json`, `嘉立创下单参数卡.md`, and zero-CDN offline **`嘉立创下单指南.html`** (with 1-click Copy buttons & embedded preview thumbnails).
- Built-in fabrication red-line checklists:
  - **客编 (`JLCJLCJLCJLC`) 防印脸**: Must select **「放背面 / 指定位置」** or **「取消客编」** — NEVER leave default random front placement.
  - **沉金 ≤ 20% 免费校验 & 0 元平替提示（无铅喷锡 HASL）** + free **「确认生产稿」**.
  - Direct portal link (`https://www.jlc.com/`) — user always uploads and checks out manually.

---

## Script Index

| Script | Responsibility |
| :--- | :--- |
| `scripts/craft_engine.py` | Image (`--image`) or Vector Recipe (`--recipe`) → 5-layer `board_ir.json` + ENIG `<=18%` & CAM `0.12mm` solver |
| `scripts/schema.py` | Canonical `board_ir.json` validator, soldermask/finish presets, millimeter coordinate contract |
| `scripts/headless_render.py` | Zero-browser ±0 8-color true-color renderer & `4×2` colorway matrix (accepts `board_ir.json` & `Gerber_*.zip`) |
| `scripts/render_html.py` | Zero-CDN offline interactive WebGL viewer (`preview.html`) + studio PNG renderer |
| `scripts/push_eda.py` | EasyEDA Pro v4.1+ JS compiler + 1-click CLI push, DRC=0, Gerber, `.epro2`, `.obj`/`.step`, native capture & `--ui-color` |
| `scripts/ui_color_probe.py` | Non-destructive Windows UIA inspector & `板子颜色`/`焊盘喷镀` dropdown controller for visible EasyEDA Desktop |
| `scripts/inspect_layers.py` | 5-layer physical breakdown visualizer & honest 25 µm/px JLCPCB linewidth DFM auditor |
| `scripts/verify_lceda_render.py` | Automated EasyEDA Pro truth check & 4-panel visual comparison sheet builder |
| `scripts/order_pack.py` | Turnkey JLCPCB ordering handoff packager (verified Gerber ZIP + Markdown/HTML checkout guides) |
| `scripts/export_epro2.py` | **Zero-client pure-Python native `.epro2` direct exporter** (~0.1s, auto backside `JLCJLCJLCJLC`, Web import ready) |
| `scripts/layer_explainer.py` | 6-panel physical color-to-layer explainer poster (with color swatches & exact area %) |
| `config/epro2_scaffold.json` | Verified EasyEDA Pro v4.1.126 official `.epro2` document scaffold used by `export_epro2.py` |
| `config/pcb_materials.json` | ±0 pixel-calibrated EasyEDA Pro v4.1.126 8-color × 2-copper-state & ENIG/HASL material profiles |
