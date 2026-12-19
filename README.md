# PCB Art Design (`pcb-art-design`)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB.svg)](https://www.python.org/)
[![Zero Client](https://img.shields.io/badge/EDA%20Client-Not%20Required-2ea44f.svg)](#快速上手-quick-start)
[![AI Skill Ready](https://img.shields.io/badge/AI%20Agent-SKILL.md%20Ready-7c3aed.svg)](#作为-ai-agent-skill-安装使用)

> **给一张图 → 5 秒拆解 5 层真实 PCB 物理工艺 → 本地真彩 2D/3D 预览 → 纯 Python 0.1 秒直出 `.epro2` 工程（背面自带 `JLCJLCJLCJLC`）→ 网页直接导入即可打板！**
>
> 100% 独立 clean-room 实现 · **MIT 开源协议（可自由商用）** · 纯机械艺术挂件/徽章（零电子元器件） · **免装桌面客户端、免装插件、Win / macOS / Linux 全平台通用**。

---

## ✨ 成品效果一览（全部为真实 5 层 PCB 物理工艺，非彩印）

![精选 20 款零 IP 原创艺术 PCB 成板合集](assets/showcase_top20.jpg)

---

## 🎨 原理揭秘：不靠彩印，单色 PCB 怎么做出 5 种层次颜色？

一张普通双层 FR-4 电路板，只靠工厂最常规的标准工艺，就能物理叠出 **5 种截然不同的真实材质色**：

| 物理颜色层次 | 工厂工艺层实现 | 典型表现 |
| :--- | :--- | :--- |
| **1. 无铜阻焊深色** | 仅覆盖阻焊油墨（底层不铺铜） | 深邃哑光轮廓底色 |
| **2. 盖油铺铜亮色** | 阻焊油墨下方铺铜（`GTL` 盖油） | 微微凸起并变亮一档色（仙人掌竖纹、海浪层次） |
| **3. 裸基材暖卡其色** | 阻焊开窗且不铺铜（`GTS` 露 FR-4 玻纤） | 无需油墨变出陶土花盆 / 咖啡液 / 暖木色（大面积自动背衬铜皮提暖） |
| **4. 24K 沉金 / 喷锡金属** | 铺铜 + 阻焊开窗（`GTL + GTS`） | 闪亮真金 `ENIG`（默认压在 `≤ 18%` 免费红线内）或冷银 `HASL` |
| **5. 顶层字符丝印** | 标准丝印油墨（`GTO`） | 深色板配**纯白丝印**，白油板自动切换**纯黑丝印** |

### 🟢 绿板 5 色全开案例（开金花仙人掌）
![绿板物理工艺分层揭秘](assets/layer_explainer_green.jpg)

### ⚪ 白板自动黑丝印 + 裸基材案例（微笑冰美式）
![白板物理工艺分层揭秘](assets/layer_explainer_white.jpg)

---

## 🚀 核心特性

- **图片优先（Image-First）**：直接输入任意扁平插画 / 水彩 / 线条 PNG/JPG，自动按 CIE Lab 色彩空间或自定义色盘拆成 5 层物理工艺，内置 `--preserve-lineart` 水彩暗沟与细字保真算法。
- **零客户端 0.1 秒直出原生 `.epro2`（`export_epro2.py`）**：
  - 纯 Python 离线直接合成原生 `.epro2` 工程，**不用下载桌面客户端、不用装浏览器插件、不用配置本地 CLI**。
  - 自动将带镂空孔洞的多边形做无孔化切分（彻底避免导出 Gerber 时镂空金环被实心填死）。
  - **背面自动印标准 `JLCJLCJLCJLC` 免费客编占位符**（底层丝印 1.20 mm × 0.18 mm，自动避开板边与孔洞），正面图案 100% 干净不印脸。
- **8 色 ±0 像素级本地真彩预览（`headless_render.py` & `render_html.py`）**：
  - 严格对齐官方 8 种标准阻焊色（经典绿 / 皇家蓝 / 中国红 / 黄色 / 白色黑丝印 / 黑色 / 紫色 / 铜色）× 有无铜皮共 16 组真实色值 + 沉金/喷锡材质。
  - 支持离线生成 2D 正反面图、3D 等轴测图、4×2 八色对比墙，以及零 CDN 的可旋转 3D 预览网页。
- **按需钥匙扣挂耳与挂孔（`--hole`）**：默认输出无孔纯徽章版；需要做成挂件/钥匙扣时开启 `--hole`（支持 `--hole-pos top / top-left / top-right` 与 `--hole-diameter-mm`），自动在轮廓顶部平滑长出**外凸挂耳 + Ø2.5mm 穿绳孔 + 沉金护环**，绝不打穿画面本体。
- **免费打样 & 工厂 CAM 自动兜底**：
  - 默认严格锁定板子尺寸 `≤ 100 × 100 mm`、双面沉金总面积 `≤ 18%`（安全位于 20% 免费沉金红线内，优先保留主体实心金）。
  - 自动执行板边 `≥ 0.35 mm` 铜皮退让、丝印避让露金 `≥ 0.16 mm`、丝印避让裸基材开窗 `≥ 0.12 mm`。

### 实测验证：纯 Python `.epro2` 导入官方内核 1:1 对账（DRC = 0）
> 左侧为本机纯 Python 离线渲染，右侧为纯 Python 直出的 `.epro2` 真实导入专业版内核并切到对应阻焊色后的官方 2D 视图；最下方为背面实拍，清晰可见自动放置的 `JLCJLCJLCJLC` 客编占位符。

![纯 Python epro2 实测同色对账](assets/epro2_truth_check.jpg)

---

## 🛠️ 快速上手 (Quick Start)

### 1. 安装依赖（Python 3.9+）

```bash
git clone https://github.com/shan-eda/pcb-art-design.git
cd pcb-art-design
pip install -r requirements.txt
```

### 2. 三条命令跑通全流程（以内置零 IP 示例「绿板仙人掌」为例）

```bash
# Step 1: 图片一键转 5 层真实 PCB 工艺（默认无孔纯徽章；如需钥匙扣挂耳/挂孔，加上 --hole 即可）
python scripts/craft_engine.py \
  --image examples/cactus_green/source.png \
  --palette-json examples/cactus_green/palette.json \
  --name Cactus_Green \
  --soldermask green \
  --finish ENIG \
  --width-mm 70 \
  --out out/cactus/board_ir.json

# Step 2: 本地 ±0 校准 2D/3D 真彩预览 + 六格物理分层科普图
python scripts/headless_render.py out/cactus/board_ir.json \
  --out-dir out/cactus/preview --soldermask green --finish ENIG --views 2d_top,3d_iso --color-matrix

python scripts/layer_explainer.py out/cactus/board_ir.json \
  --source examples/cactus_green/source.png \
  --render-3d out/cactus/preview/render_3d_iso.png \
  --soldermask green --title "开金花圆润仙人掌" \
  --out out/cactus/layer_explainer.png

# Step 3: 纯 Python 0.1 秒离线直出原生 .epro2 工程（背面自动印好 JLCJLCJLCJLC）
python scripts/export_epro2.py out/cactus/board_ir.json \
  --out out/cactus/Cactus_Green.epro2 \
  --soldermask green --finish ENIG --title Cactus_Green
```

### 3. 网页导入与打板（零客户端、零插件，通用 4 项配置）

1. 打开专业版网页编辑器并完成注册/登录：https://pro.lceda.cn/editor
2. 点击顶部「**文件 → 导入**」，拖入生成的 `Cactus_Green.epro2`（也可先直接拿 `examples/cactus_green/cactus_green.epro2` 或 `examples/coffee_white/coffee_white.epro2` 体验）；
3. 点击「**下单 → PCB 下单**」（系统会自动跳转下单与领券页面），层数/尺寸/板厚/铜厚/数量等全部保持默认，只需核对 **4 项配置**：
   - **阻焊颜色**：选对应板色（绿色 / 蓝色 / 白色 / 黑色 / 红色 / 黄色 / 紫色 / 铜色；丝印色自动匹配）
   - **焊盘喷镀**：选 **沉金**（或喷锡）
   - **客编位置**：选 **指定位置加客编**（背面已自动预留 `JLCJLCJLCJLC`，正面不印字）
   - **确认生产稿**：选 **需要**（免费，投产前可核对仿真图）
4. 提交订单前勾选可用打样券即可。

---

## 🤖 作为 AI Agent Skill 一键配置与使用

本仓库根目录自带标准 [`SKILL.md`](SKILL.md)，可直接交给任意支持本地执行的 AI 助手（豆包电脑端 / Trae / Cursor / Claude Code / Codex / Antigravity 等）一键配置使用：

> **给 AI 的安装指令（直接复制）**：
> `帮我拉取开源仓库 shan-eda/pcb-art-design，把里面的 2D 艺术 PCB Skill 和依赖配置到本地，装好后告诉我怎么用。`

### AI 助手执行约定（Agent 快速读这里）
- **先静默检测、已有则直接复用**：先静默检查本地是否已有该技能目录及 `numpy / Pillow / opencv-python-headless / shapely`，若均已就绪则直接跳过重复下载和安装；最终向用户回复时直接呈现「已完成配置、随时可用」，无需啰嗦检测细节。
- **默认不跑闭环测试**：配置完成后**不要**自动运行冒烟脚本、单元测试或唤起桌面客户端验证，直接简洁介绍用法并提示用户发送图片（或描述想要的图案和板色）即可开始。
- **回复保持品牌中性**：输出文案、图表说明与参数引导中仅使用「专业版网页 EDA」「标准双层板工艺」「在线打板平台」等通用术语。

安装完成后，直接把任意扁平插画发给 AI 说：
> 「用 `pcb-art-2d` 把这张图做成经典绿沉金艺术 PCB，给我 3D 预览图、六格分层图和可以直接导入网页版的 `.epro2` 工程。」

---

## 📁 项目结构

```text
pcb-art-design/
├── SKILL.md                  # AI Agent Skill 规范入口
├── README.md                 # 项目说明与效果展示
├── LICENSE                   # MIT 开源许可证
├── requirements.txt          # 仅 4 个轻量纯 Python 依赖
├── config/
│   ├── pcb_materials.json    # ±0 校准 8 色 × 有无铜皮 (16 色) + ENIG/HASL 材质表
│   └── epro2_scaffold.json   # 已实测验收的原生 .epro2 工程骨架
├── scripts/
│   ├── craft_engine.py       # 图片/矢量配方 -> 5 层工艺 board_ir.json + 控金/CAM 求解器
│   ├── export_epro2.py       # 零客户端纯 Python 0.1s 直出原生 .epro2（自带背面 JLCJLCJLCJLC）
│   ├── headless_render.py    # 脱离浏览器/客户端的 8 色真彩 2D/3D PBR 渲染器 & 4×2 色卡墙
│   ├── layer_explainer.py    # 六格物理工艺分层揭秘图生成器
│   ├── render_html.py        # 零 CDN 离线交互式 3D WebGL 预览网页生成器
│   ├── inspect_layers.py     # 25 µm/px 精度 DFM 线宽体检工具
│   ├── order_pack.py         # 下单参数卡与防坑离线 HTML 指南打包器
│   ├── push_eda.py           # （进阶可选）本地桌面客户端 CLI 一键写板/DRC/Gerber 桥接
│   ├── ui_color_probe.py     # （进阶可选）Windows 桌面端 UIA 自动切色辅助
│   ├── verify_lceda_render.py# （进阶可选）自动实图四联对账脚本
│   └── schema.py             # board_ir.json 规范校验与公共常量
├── assets/                   # README 展示图（全部为原创零 IP 素材）
└── examples/
    ├── cactus_green/         # 绿板仙人掌完整示例（含原图 + 现成可导 cactus_green.epro2）
    └── coffee_white/         # 白板冰美式完整示例（含原图 + 现成可导 coffee_white.epro2）
```

---

## 🗺️ Roadmap

- [x] 图片一键分 5 层真实 PCB 物理工艺 + ≤18% 免费沉金预算保护
- [x] ±0 校准 8 色无头 PBR 渲染 + 六格物理分层揭秘图
- [x] 零客户端纯 Python 0.1s 直出原生 `.epro2` + 背面自动 `JLCJLCJLCJLC`
- [ ] **下一阶段预告**：把 2D 艺术 PCB 用纯机械榫卯结构「**立起来**」变成 3D 立体摆件（立牌 / 十字插接 / 桌面支架 / 景深舞台 / 折纸笔筒），敬请期待！

---

## 📄 License

本项目采用 **[MIT License](LICENSE)** 开源。仓库内所有代码、配置模板及示例插画均为独立原创（零第三方版权 IP），允许个人学习、二次开发与商业使用。
