"""
Declarative Board IR (Intermediate Representation) Schema for PCB Craft Studio.

Design goal:
- AI or image pipeline writes a clean, human-readable JSON file (`board_ir.json`).
- Both the standalone 3D WebGL HTML Renderer (`render_html.py`) and the
  one-click EasyEDA Pro CLI Importer (`push_eda.py`) consume this exact JSON.
- Schema natively supports `boards[]` with 3D transforms and slot cutouts,
  so v1.0 (single 2D art PCB) upgrades cleanly to v2.0 (multi-board 3D interlocking)
  without breaking downstream tools.

Coordinate convention:
- All dimensions in millimeters (mm).
- Board local origin (0, 0) at bottom-left of board bounding box; +X right, +Y up.
- Polygons are represented as `{ "outer": [[x, y], ...], "holes": [[[x, y], ...], ...] }`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"

SOLDERMASK_PRESETS: dict[str, dict[str, Any]] = {
    "green": {
        "label": "经典绿 (JLCPCB Green)",
        "base_rgb": [24, 105, 49],
        "copper_rgb": [41, 121, 59],
        "silk_default": "white",
        "gloss": 0.60,
    },
    "blue": {
        "label": "皇家蓝 (Royal Blue)",
        "base_rgb": [0, 43, 107],
        "copper_rgb": [0, 97, 190],
        "silk_default": "white",
        "gloss": 0.62,
    },
    "red": {
        "label": "中国红 (Crimson Red)",
        "base_rgb": [155, 3, 0],
        "copper_rgb": [226, 3, 6],
        "silk_default": "white",
        "gloss": 0.60,
    },
    "yellow": {
        "label": "黄色 (JLCPCB Yellow)",
        "base_rgb": [192, 167, 13],
        "copper_rgb": [248, 161, 0],
        "silk_default": "white",
        "gloss": 0.58,
    },
    "white": {
        "label": "白色 (Pure White)",
        "base_rgb": [255, 255, 255],
        "copper_rgb": [245, 245, 245],
        "silk_default": "black",
        "gloss": 0.58,
    },
    "black": {
        "label": "黑色 (Jet Black)",
        "base_rgb": [17, 17, 17],
        "copper_rgb": [0, 0, 0],
        "silk_default": "white",
        "gloss": 0.65,
    },
    "purple": {
        "label": "紫色 (Deep Purple)",
        "base_rgb": [26, 0, 31],
        "copper_rgb": [128, 9, 90],
        "silk_default": "white",
        "gloss": 0.62,
    },
    "copper": {
        "label": "铜色 (Raw Copper / Clear)",
        "base_rgb": [109, 100, 75],
        "copper_rgb": [255, 171, 90],
        "silk_default": "white",
        "gloss": 0.45,
    },
    "clear_fr4": {
        "label": "铜色 (Raw Copper / Clear)",
        "base_rgb": [109, 100, 75],
        "copper_rgb": [255, 171, 90],
        "silk_default": "white",
        "gloss": 0.45,
    },
    "matte_black": {
        "label": "黑色 (Jet Black)",
        "base_rgb": [17, 17, 17],
        "copper_rgb": [0, 0, 0],
        "silk_default": "white",
        "gloss": 0.25,
    },
    "pink": {
        "label": "樱花粉 (Legacy Pink)",
        "base_rgb": [224, 134, 162],
        "copper_rgb": [240, 162, 186],
        "silk_default": "white",
        "gloss": 0.55,
    },
}

FINISH_PRESETS: dict[str, dict[str, Any]] = {
    "ENIG": {
        "label": "沉金 (ENIG)",
        "rgb": [230, 188, 78],
        "free_gold_limit_pct": 20.0,
    },
    "HASL": {
        "label": "喷锡/沉锡 (HASL 银灰)",
        "rgb": [160, 160, 160],
        "free_gold_limit_pct": 100.0,
    },
}

LAYER_KEYS = (
    "top_copper",      # Masked copper (creates subtle brighter tint under soldermask)
    "top_gold",        # Exposed copper + solder mask opening (ENIG gold / HASL silver)
    "top_silk",        # Top silkscreen ink
    "top_bare",        # Optional mask-open FR4 substrate window (no copper underneath)
    "bottom_copper",
    "bottom_gold",
    "bottom_silk",
    "bottom_bare",
)


def validate_board_ir(data: dict[str, Any]) -> list[str]:
    """Return a list of validation errors (empty list means valid)."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["Root must be a JSON object"]

    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"Unsupported schema_version: {data.get('schema_version')!r} (expected {SCHEMA_VERSION!r})")

    mfg = data.get("manufacturing")
    if not isinstance(mfg, dict):
        errors.append("Missing 'manufacturing' object")
    else:
        if mfg.get("soldermask") not in SOLDERMASK_PRESETS:
            errors.append(f"Unknown soldermask preset: {mfg.get('soldermask')!r}")
        if mfg.get("finish") not in FINISH_PRESETS:
            errors.append(f"Unknown finish preset: {mfg.get('finish')!r}")
        thick = mfg.get("thickness_mm", 1.6)
        if not isinstance(thick, (int, float)) or thick <= 0 or thick > 5.0:
            errors.append(f"Invalid thickness_mm: {thick!r}")

    boards = data.get("boards")
    if not isinstance(boards, list) or len(boards) == 0:
        errors.append("'boards' must be a non-empty list")
    else:
        for idx, b in enumerate(boards):
            prefix = f"boards[{idx}]"
            if not isinstance(b, dict):
                errors.append(f"{prefix} must be an object")
                continue
            for req in ("id", "name", "width_mm", "height_mm", "outline", "layers"):
                if req not in b:
                    errors.append(f"{prefix} missing required field '{req}'")
            outline = b.get("outline", [])
            if not isinstance(outline, list) or len(outline) < 3:
                errors.append(f"{prefix}.outline must have >= 3 points")
            layers = b.get("layers", {})
            if not isinstance(layers, dict):
                errors.append(f"{prefix}.layers must be an object")

    return errors


def load_board_ir(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    errs = validate_board_ir(data)
    if errs:
        raise ValueError(f"Invalid board_ir JSON ({p}):\n  - " + "\n  - ".join(errs))
    return data


def save_board_ir(data: dict[str, Any], path: str | Path) -> Path:
    errs = validate_board_ir(data)
    if errs:
        raise ValueError("Refusing to write invalid board_ir JSON:\n  - " + "\n  - ".join(errs))
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return p
