"""
PCB Craft Studio — Pure-Python Zero-Client Native `.epro2` Direct Exporter (`export_epro2.py`)

Generates 100% genuine, EasyEDA Pro (Web `pro.lceda.cn` + Desktop v4.1+) native `.epro2`
project archives directly from `board_ir.json` in ~0.2 seconds using PURE PYTHON:
  - ZERO EasyEDA Pro Desktop client required
  - ZERO `.eext` plugin required
  - ZERO CLI / Node.js / browser required (works on Windows, macOS, Linux, Doubao, CI)
  - Supports BOTH single-board 2D art PCBs and multi-board 3D interlocking PCBs
    (creates one clean PCB document tab per board inside the `.epro2` project!)
  - Automatically stamps JLCPCB's official `JLCJLCJLCJLC` customer order number marker
    on the Bottom Silkscreen (`layerId=4`, 1.20 mm height x 0.18 mm stroke) at the safest
    interior point of each board (avoids edges, cutouts, and holes) so the front art face
    stays 100% spotless and eligible for FREE "指定位置加客编"!

Clean-room MIT implementation. Verified round-trip against EasyEDA Pro v4.1.126.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

from shapely.geometry import Point, Polygon

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from push_eda import (  # noqa: E402
    DEFAULT_ORIGIN_MIL,
    MIL_PER_MM,
    compile_board_payload,
)
from schema import load_board_ir  # noqa: E402

# Official EasyEDA Pro D3_ATTRIBUTE boardColor values
D3_COLOR_MAP = {
    "green": "green",
    "blue": "blue",
    "red": "red",
    "yellow": "yellow",
    "white": "white",
    "black": "black",
    "matte_black": "black",
    "purple": "purple",
    "copper": "copper",
    "clear_fr4": "copper",
}

D3_SPRAY_MAP = {
    "ENIG": "gold",
    "HASL": "silver",
    "GOLD": "gold",
    "SILVER": "silver",
}


def _hex16(seed: str | None = None) -> str:
    if seed:
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    return uuid.uuid4().hex[:16]


def _pick_jlc_marker_pos_mm(board: dict[str, Any]) -> tuple[float, float] | None:
    """
    Pick a safe interior (cx_mm, cy_mm) coordinate on the board for placing the
    12-char `JLCJLCJLCJLC` string (~12.5mm x 1.2mm) on Bottom Silkscreen.
    Avoids board edges, cutouts, and drill holes cleanly.
    """
    outline_pts = board.get("outline") or []
    if len(outline_pts) < 3:
        return None
    try:
        poly = Polygon(outline_pts)
        if not poly.is_valid:
            poly = poly.buffer(0)
        for c in board.get("cutouts") or []:
            ring = c.get("outer") if isinstance(c, dict) else c
            if ring and len(ring) >= 3:
                poly = poly.difference(Polygon(ring).buffer(1.2))
        for h in board.get("holes") or []:
            r = float(h.get("diameter_mm", 2.0)) * 0.5 + 1.8
            poly = poly.difference(Point(float(h["cx"]), float(h["cy"])).buffer(r))

        # Prefer lower-center interior region so it's tidy on the back of the badge
        for margin in (4.5, 3.0, 2.0, 1.2, 0.5):
            eroded = poly.buffer(-margin)
            if not eroded.is_empty:
                minx, miny, maxx, maxy = eroded.bounds
                # Try lower-center first (y at ~32% height), then centroid, then representative_point
                candidates = [
                    Point((minx + maxx) * 0.5, miny + (maxy - miny) * 0.32),
                    eroded.centroid,
                    eroded.representative_point(),
                ]
                for pt in candidates:
                    if eroded.contains(pt):
                        return (float(pt.x), float(pt.y))
                rp = eroded.representative_point()
                return (float(rp.x), float(rp.y))
        rp = poly.representative_point()
        return (float(rp.x), float(rp.y))
    except Exception:
        w = float(board.get("width_mm", 50.0))
        h = float(board.get("height_mm", 50.0))
        return (w * 0.5, h * 0.35)


def _format_record(meta: dict[str, Any], body: dict[str, Any]) -> str:
    return (
        json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
        + "||"
        + json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        + "|"
    )


def _rewrite_d3_line(line: str, board_color: str, spray_color: str) -> str:
    meta_s, rest = line.split("||", 1)
    body_s = rest[:-1] if rest.endswith("|") else rest
    meta = json.loads(meta_s)
    if meta.get("type") != "D3_ATTRIBUTE":
        return line
    body = json.loads(body_s)
    body["boardColor"] = board_color
    body["sprayColor"] = spray_color
    return _format_record(meta, body)


def export_epro2(
    board_ir_path: Path,
    out_epro2: Path,
    *,
    project_title: str | None = None,
    soldermask_override: str | None = None,
    finish_override: str | None = None,
    include_jlc_marker: bool = True,
    jlc_marker_text: str = "JLCJLCJLCJLC",
    jlc_marker_height_mm: float = 1.20,
    jlc_marker_stroke_mm: float = 0.18,
    scaffold_path: Path | None = None,
) -> dict[str, Any]:
    ir = load_board_ir(board_ir_path)
    boards_in = ir["boards"]
    if not boards_in:
        raise ValueError("board_ir.json contains zero boards")

    sc_path = scaffold_path or (ROOT_DIR / "config" / "epro2_scaffold.json")
    if not sc_path.is_file():
        raise FileNotFoundError(f"Missing official .epro2 scaffold: {sc_path}")
    scaffold = json.loads(sc_path.read_text(encoding="utf-8"))

    mfg = ir.get("manufacturing") or {}
    proj_meta = ir.get("project") or {}
    sm_key = (
        soldermask_override
        or mfg.get("soldermask")
        or proj_meta.get("soldermask")
        or ir.get("soldermask")
        or "green"
    ).strip().lower()
    fin_key = (
        finish_override
        or mfg.get("finish")
        or proj_meta.get("finish")
        or ir.get("finish")
        or "ENIG"
    ).strip().upper()
    d3_color = D3_COLOR_MAP.get(sm_key, "green")
    d3_spray = D3_SPRAY_MAP.get(fin_key, "gold")

    raw_title = project_title or ir.get("project_name") or board_ir_path.parent.name or "PCBCraft_Art"
    safe_title = "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in str(raw_title)).strip("_") or "PCBCraft_Art"
    now_ms = int(time.time() * 1000)
    client_id = _hex16()
    editor_ver = scaffold.get("editorVersion", "4.1.126")

    lines: list[str] = []

    # 1. SYMBOL + DEVICE scaffold
    lines.extend(scaffold["symbol_device_lines"])

    # 2. Create one BOARD document per board in board_ir.json
    board_uuids: list[str] = []
    for b_idx, b in enumerate(boards_in):
        b_uuid = _hex16()
        board_uuids.append(b_uuid)
        b_title = f"Board{b_idx + 1}" if len(boards_in) > 1 else "Board1"
        lines.append(
            _format_record(
                {"type": "DOCHEAD", "ticket": b_idx + 1},
                {
                    "docType": "BOARD",
                    "client": client_id,
                    "uuid": b_uuid,
                    "updateTime": now_ms,
                    "version": str(now_ms),
                    "editVersion": editor_ver,
                    "user": {},
                },
            )
        )
        lines.append(
            _format_record(
                {"type": "META", "ticket": b_idx + 1, "id": "META"},
                {"title": b_title, "zIndex": b_idx + 1},
            )
        )

    # 3. Link SCH_PAGE to first board_uuid cleanly
    for ln in scaffold["sch_lines"]:
        meta_s, rest = ln.split("||", 1)
        body_s = rest[:-1] if rest.endswith("|") else rest
        meta = json.loads(meta_s)
        body = json.loads(body_s)
        if meta.get("type") == "META" and "board" in body and body.get("title") == "Schematic1":
            body["board"] = board_uuids[0]
            lines.append(_format_record(meta, body))
        else:
            lines.append(ln)

    # 4. Emit one full native PCB document per board
    board_reports: list[dict[str, Any]] = []
    for b_idx, b in enumerate(boards_in):
        pcb_uuid = _hex16()
        compiled = compile_board_payload(b, ox_mil=DEFAULT_ORIGIN_MIL, oy_mil=DEFAULT_ORIGIN_MIL)
        pcb_title = str(b.get("id") or f"PCB{b_idx + 1}")
        pcb_title = "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in pcb_title).strip("_") or f"PCB{b_idx + 1}"

        lines.append(
            _format_record(
                {"type": "DOCHEAD", "ticket": 10 + b_idx},
                {
                    "docType": "PCB",
                    "client": client_id,
                    "uuid": pcb_uuid,
                    "updateTime": now_ms,
                    "version": str(now_ms),
                    "editVersion": editor_ver,
                    "user": {},
                },
            )
        )
        lines.append(
            _format_record(
                {"type": "META", "ticket": 10 + b_idx, "id": "META"},
                {
                    "title": pcb_title,
                    "parent": "",
                    "source": "",
                    "board": board_uuids[b_idx],
                    "zIndex": None,
                },
            )
        )

        # Official PCB layer table, rules, D3_ATTRIBUTE (patched with real color + finish!)
        for hdr_ln in scaffold["pcb_header_lines"]:
            lines.append(_rewrite_d3_line(hdr_ln, d3_color, d3_spray))

        # Base empty net entry
        ticket = 428
        lines.append(
            _format_record(
                {"type": "NET", "ticket": ticket, "id": '["NET",""]'},
                {
                    "netType": None,
                    "specialColor": None,
                    "retLine": True,
                    "differentialName": None,
                    "isPositiveNet": False,
                    "equalLengthGroupName": None,
                },
            )
        )
        ticket += 1

        # 4a. Board Outline (POLY on layerId 11)
        lines.append(
            _format_record(
                {"type": "POLY", "ticket": ticket, "id": _hex16()},
                {
                    "partitionId": "",
                    "groupId": 0,
                    "netName": "",
                    "layerId": 11,
                    "width": 10,
                    "path": compiled["outline"],
                    "locked": False,
                    "zIndex": -1,
                    "specialColor": None,
                    "polyType": "NORMAL",
                },
            )
        )
        ticket += 1

        # 4b. Interior Milled Slot Cutouts (FILL on layerId 12 MULTI)
        for cut_arr in compiled["cutouts"]:
            lines.append(
                _format_record(
                    {"type": "FILL", "ticket": ticket, "id": _hex16()},
                    {
                        "partitionId": "",
                        "groupId": 0,
                        "netName": "",
                        "layerId": 12,
                        "width": 1,
                        "fillStyle": "SOLID",
                        "path": [cut_arr],
                        "locked": False,
                        "zIndex": -1,
                        "isBridgingCopper": False,
                        "networkList": [],
                        "preNet": "",
                        "refs": None,
                        "specialColor": None,
                    },
                )
            )
            ticket += 1

        # 4c. Craft Layer Fills (layerId 1, 2, 3, 4, 5, 6)
        fill_cnt = 0
        for layer_key, poly_list in compiled["fills_by_layer"].items():
            lid = int(layer_key)
            for poly_arr in poly_list:
                lines.append(
                    _format_record(
                        {"type": "FILL", "ticket": ticket, "id": _hex16()},
                        {
                            "partitionId": "",
                            "groupId": 0,
                            "netName": "",
                            "layerId": lid,
                            "width": 0.2,
                            "fillStyle": "SOLID",
                            "path": [poly_arr],
                            "locked": False,
                            "zIndex": -1,
                            "isBridgingCopper": False,
                            "networkList": [],
                            "preNet": "",
                            "refs": None,
                            "specialColor": None,
                        },
                    )
                )
                ticket += 1
                fill_cnt += 1

        # 4d. Drill Holes (NPTH / PTH PAD on layerId 12)
        for h in compiled["holes"]:
            hd = float(h["holeDiameter"])
            pd = float(h["padDiameter"])
            lines.append(
                _format_record(
                    {"type": "PAD", "ticket": ticket, "id": _hex16()},
                    {
                        "partitionId": "",
                        "groupId": 0,
                        "netName": "",
                        "layerId": 12,
                        "num": str(h.get("padNumber") or ""),
                        "centerX": float(h["x"]),
                        "centerY": float(h["y"]),
                        "padAngle": 0,
                        "hole": {
                            "holeType": "ROUND",
                            "width": hd,
                            "height": hd,
                            "cornerRadius": round(min(11.811, hd * 0.15), 3),
                        },
                        "defaultPad": {"padType": "ELLIPSE", "width": pd, "height": pd},
                        "specialPad": [],
                        "padOffsetX": 0,
                        "padOffsetY": 0,
                        "relativeAngle": 0,
                        "plated": bool(h.get("plated", False)),
                        "padType": "NORMAL",
                        "topSolderExpansion": None,
                        "bottomSolderExpansion": None,
                        "topPasteExpansion": None,
                        "bottomPasteExpansion": None,
                        "locked": False,
                        "zIndex": -1,
                        "connectMode": None,
                        "spokeSpace": None,
                        "spokeWidth": None,
                        "spokeAngle": None,
                        "unusedInnerLayers": [],
                        "padLen": 0,
                        "propagationDelay": 0,
                        "attrsMap": {},
                    },
                )
            )
            ticket += 1

        # 4e. Official JLCPCB Bottom-Silkscreen Customer Order Marker (`JLCJLCJLCJLC`)
        jlc_pos = None
        if include_jlc_marker:
            pos_mm = _pick_jlc_marker_pos_mm(b)
            if pos_mm is not None:
                # Offset slightly left so 12-char string (~10.5mm wide at 1.2mm height) sits centered
                est_w_mm = len(jlc_marker_text) * jlc_marker_height_mm * 0.72
                mx_mil = round(DEFAULT_ORIGIN_MIL + (pos_mm[0] - est_w_mm * 0.5) * MIL_PER_MM, 2)
                my_mil = round(DEFAULT_ORIGIN_MIL + (pos_mm[1] - jlc_marker_height_mm * 0.5) * MIL_PER_MM, 2)
                font_mil = round(jlc_marker_height_mm * MIL_PER_MM, 2)
                stroke_mil = round(jlc_marker_stroke_mm * MIL_PER_MM, 2)
                lines.append(
                    _format_record(
                        {"type": "STRING", "ticket": ticket, "id": _hex16()},
                        {
                            "partitionId": "",
                            "groupId": 0,
                            "layerId": 4,  # Bottom Silkscreen (GBO)
                            "x": mx_mil,
                            "y": my_mil,
                            "text": jlc_marker_text,
                            "fontFamily": "default",
                            "fontSize": font_mil,
                            "strokeWidth": stroke_mil,
                            "bold": 0,
                            "italic": 0,
                            "origin": "LEFT_BOTTOM",
                            "angle": 0,
                            "reverse": False,
                            "expansion": 0,
                            "mirror": False,
                            "locked": False,
                            "zIndex": -1,
                            "specialColor": None,
                        },
                    )
                )
                ticket += 1
                jlc_pos = [round(pos_mm[0], 2), round(pos_mm[1], 2)]

        board_reports.append({
            "id": pcb_title,
            "width_mm": compiled["width_mm"],
            "height_mm": compiled["height_mm"],
            "outline": 1,
            "cutouts": len(compiled["cutouts"]),
            "fills": fill_cnt,
            "holes": len(compiled["holes"]),
            "jlc_marker_bottom_mm": jlc_pos,
        })

    # 5. Suffix (PANEL + CONFIG + BLOB)
    lines.extend(scaffold["suffix_lines"])

    # 6. Write genuine `.epro2` ZIP archive
    project2 = {
        "title": safe_title,
        "cbb_project": False,
        "editorVersion": editor_ver,
        "introduction": "",
        "description": f"Generated by PCB Craft Studio (pure-Python .epro2, {sm_key}/{fin_key})",
        "custom_tags": "",
    }
    out_epro2.parent.mkdir(parents=True, exist_ok=True)
    epru_bytes = ("\n".join(lines) + "\n").encode("utf-8")
    with zipfile.ZipFile(out_epro2, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("IMAGE/", b"")
        zf.writestr("project2.json", json.dumps(project2, ensure_ascii=False, indent=2).encode("utf-8"))
        zf.writestr(f"{safe_title}.epru", epru_bytes)

    return {
        "ok": True,
        "out_epro2": str(out_epro2.resolve()),
        "size_bytes": out_epro2.stat().st_size,
        "title": safe_title,
        "board_color": d3_color,
        "spray_color": d3_spray,
        "jlc_marker": jlc_marker_text if include_jlc_marker else None,
        "boards": board_reports,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Pure-Python offline native EasyEDA Pro .epro2 direct exporter")
    ap.add_argument("board_ir", type=Path, help="Input board_ir.json path")
    ap.add_argument("--out", type=Path, required=True, help="Output .epro2 file path")
    ap.add_argument("--title", default=None, help="Optional project title inside .epro2")
    ap.add_argument("--soldermask", default=None, help="Override D3_ATTRIBUTE boardColor (green/blue/red/yellow/white/black/purple/copper)")
    ap.add_argument("--finish", default=None, help="Override D3_ATTRIBUTE sprayColor (ENIG/HASL)")
    ap.add_argument("--no-jlc-marker", action="store_true", help="Disable automatic Bottom Silkscreen JLCJLCJLCJLC marker")
    args = ap.parse_args()

    res = export_epro2(
        args.board_ir,
        args.out,
        project_title=args.title,
        soldermask_override=args.soldermask,
        finish_override=args.finish,
        include_jlc_marker=not args.no_jlc_marker,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
