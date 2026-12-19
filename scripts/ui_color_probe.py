#!/usr/bin/env python3
"""
PCB Craft Studio — EasyEDA Pro Desktop UIA Properties Inspector & Color/Finish Helper (PoC)

Non-destructive Windows UI Automation (`System.Windows.Automation`) tool for
EasyEDA Pro v4.1+ Desktop (`lceda-pro.exe`).

Discovery:
  EasyEDA Pro Desktop (Electron) exposes its full right-hand 2D/3D Preview
  Properties DOM (`aid='multi-attr'` / `aid='Property'`) directly to Windows
  UI Automation out of the box (no `--force-renderer-accessibility` needed),
  with native `InvokePattern` support on dropdown triggers (`container_*`) and
  dropdown options (`option-list-item_*`) — resolution-independent, DPI-safe,
  and zero mouse-cursor hijacking.

Safety Guarantees:
  - Default mode (`--inspect`) is 100% read-only.
  - Toggle mode (`--set-color` / `--set-finish` / `--set-side`) requires an
    explicit `--window-match` or `--hwnd` filter so it never touches an
    unintended window.
  - NEVER closes, kills, or steals focus/cursor from any window.

Usage:
  # Read-only inspection of all open EasyEDA Pro Desktop windows
  python scripts/ui_color_probe.py --inspect

  # Switch soldermask color / finish / side on a specific 2D/3D Preview window
  python scripts/ui_color_probe.py --window-match "MyBoard" --set-color red --set-finish ENIG
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

COLOR_MAP: dict[str, str] = {
    "green": "绿色",
    "绿色": "绿色",
    "blue": "蓝色",
    "蓝色": "蓝色",
    "red": "红色",
    "红色": "红色",
    "white": "白色",
    "白色": "白色",
    "yellow": "黄色",
    "黄色": "黄色",
    "black": "黑色",
    "matte_black": "黑色",
    "黑色": "黑色",
    "purple": "紫色",
    "紫色": "紫色",
    "copper": "铜色",
    "clear_fr4": "铜色",
    "铜色": "铜色",
}

FINISH_MAP: dict[str, str] = {
    "enig": "金色",
    "gold": "金色",
    "金色": "金色",
    "沉金": "金色",
    "hasl": "锡色",
    "tin": "锡色",
    "silver": "锡色",
    "锡色": "锡色",
    "银色": "锡色",
    "喷锡": "锡色",
}

SIDE_MAP: dict[str, str] = {
    "top": "顶面",
    "顶面": "顶面",
    "bottom": "底面",
    "底面": "底面",
}

_PS_SCRIPT = r"""
param(
    [string]$Mode = "inspect",
    [string]$WindowMatch = "",
    [string]$TargetHwnd = "",
    [string]$SetColor = "",
    [string]$SetFinish = "",
    [string]$SetSide = ""
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$root = [System.Windows.Automation.AutomationElement]::RootElement

function Get-ChildText([System.Windows.Automation.AutomationElement]$el) {
    if ($null -eq $el) { return "" }
    $cond = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
        [System.Windows.Automation.ControlType]::Text
    )
    $t = $el.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $cond)
    if ($null -ne $t) { return [string]$t.Current.Name }
    return [string]$el.Current.Name
}

function Invoke-El([System.Windows.Automation.AutomationElement]$el) {
    $pat = $null
    if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pat)) {
        $pat.Invoke()
        return $true
    }
    return $false
}

function Find-MultiAttr([System.Windows.Automation.AutomationElement]$win) {
    $cond = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::AutomationIdProperty,
        "multi-attr"
    )
    return $win.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $cond)
}

function Read-Props([System.Windows.Automation.AutomationElement]$multiAttr) {
    $props = [ordered]@{}
    if ($null -eq $multiAttr) { return $props }
    $kids = New-Object System.Collections.Generic.List[object]
    $c = $walker.GetFirstChild($multiAttr)
    while ($null -ne $c) {
        $kids.Add($c)
        $c = $walker.GetNextSibling($c)
    }
    for ($i = 0; $i -lt $kids.Count; $i++) {
        $k = $kids[$i]
        $label = (Get-ChildText $k).Trim()
        if ($label -in @("基板材质", "板面", "丝印工艺", "背景颜色", "板子颜色", "焊盘喷镀", "丝印")) {
            if (($i + 1) -lt $kids.Count) {
                $valNode = $kids[$i + 1]
                $valTxt = (Get-ChildText $valNode).Trim()
                if (-not $valTxt) {
                    $condEdit = New-Object System.Windows.Automation.PropertyCondition(
                        [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
                        [System.Windows.Automation.ControlType]::Edit
                    )
                    $edits = $valNode.FindAll([System.Windows.Automation.TreeScope]::Descendants, $condEdit)
                    foreach ($e in $edits) {
                        $vp = $null
                        if ($e.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {
                            if ($vp.Current.Value) { $valTxt = [string]$vp.Current.Value }
                        }
                    }
                }
                $props[$label] = $valTxt
            }
        }
    }
    return $props
}

function Ensure-PropertyTabOpen([System.Windows.Automation.AutomationElement]$win) {
    $ma = Find-MultiAttr $win
    if ($null -ne $ma) { return $ma }
    $condTab = New-Object System.Windows.Automation.AndCondition(
        (New-Object System.Windows.Automation.PropertyCondition(
            [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
            [System.Windows.Automation.ControlType]::Group
        )),
        (New-Object System.Windows.Automation.PropertyCondition(
            [System.Windows.Automation.AutomationElement]::NameProperty,
            "属性"
        ))
    )
    $tab = $win.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condTab)
    if ($null -ne $tab) {
        $null = Invoke-El $tab
        Start-Sleep -Milliseconds 350
        return (Find-MultiAttr $win)
    }
    return $null
}

function Set-DropdownProp(
    [System.Windows.Automation.AutomationElement]$win,
    [System.Windows.Automation.AutomationElement]$multiAttr,
    [string]$propLabel,
    [string]$targetValue
) {
    $kids = New-Object System.Collections.Generic.List[object]
    $c = $walker.GetFirstChild($multiAttr)
    while ($null -ne $c) {
        $kids.Add($c)
        $c = $walker.GetNextSibling($c)
    }
    $trigger = $null
    for ($i = 0; $i -lt ($kids.Count - 1); $i++) {
        if ((Get-ChildText $kids[$i]).Trim() -eq $propLabel) {
            $trigger = $kids[$i + 1]
            break
        }
    }
    if ($null -eq $trigger) {
        return @{ ok = $false; error = "Property row '$propLabel' not found (is 2D/3D Preview tab active?)" }
    }
    $before = (Get-ChildText $trigger).Trim()
    if ($before -eq $targetValue) {
        return @{ ok = $true; changed = $false; before = $before; after = $before; options = @() }
    }

    # Open dropdown via native UIA InvokePattern (no mouse movement)
    if (-not (Invoke-El $trigger)) {
        return @{ ok = $false; error = "Dropdown trigger for '$propLabel' does not support InvokePattern" }
    }
    Start-Sleep -Milliseconds 300

    # Find visible option-list-item_* entries
    $condGroup = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
        [System.Windows.Automation.ControlType]::Group
    )
    $groups = $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $condGroup)
    $foundOpt = $null
    $available = New-Object System.Collections.Generic.List[string]
    foreach ($g in $groups) {
        $cls = ""
        try { $cls = [string]$g.Current.ClassName } catch { continue }
        if ($cls -like "option-list-item_*") {
            $txt = (Get-ChildText $g).Trim()
            if ($txt) {
                $available.Add($txt)
                if ($txt -eq $targetValue -or ($propLabel -eq "焊盘喷镀" -and $targetValue -eq "锡色" -and ($txt -eq "银色" -or $txt -eq "锡色" -or $txt -like "*锡*" -or $txt -like "*银*"))) {
                    $foundOpt = $g
                }
            }
        }
    }
    if ($null -eq $foundOpt) {
        # Close dropdown cleanly by re-invoking trigger
        $null = Invoke-El $trigger
        return @{
            ok = $false
            error = "Option '$targetValue' not found in '$propLabel' dropdown"
            before = $before
            options = @($available)
        }
    }

    $null = Invoke-El $foundOpt
    Start-Sleep -Milliseconds 350
    $after = (Get-ChildText $trigger).Trim()
    return @{
        ok = ($after -eq (Get-ChildText $foundOpt).Trim() -or $after -eq $targetValue)
        changed = ($before -ne $after)
        before = $before
        after = $after
        options = @($available)
    }
}

$procs = Get-Process -Name "lceda-pro" -ErrorAction SilentlyContinue
$pids = @($procs | ForEach-Object { $_.Id })

$windows = New-Object System.Collections.Generic.List[object]
$w = $walker.GetFirstChild($root)
while ($null -ne $w) {
    $wpid = 0
    try { $wpid = $w.Current.ProcessId } catch {}
    if ($pids -contains $wpid) {
        $hwndHex = ("0x{0:X}" -f $w.Current.NativeWindowHandle)
        $wname = [string]$w.Current.Name
        $rect = $w.Current.BoundingRectangle

        # Check active editor entry URL from Document ValuePattern
        $entryUrls = New-Object System.Collections.Generic.List[string]
        $condDoc = New-Object System.Windows.Automation.PropertyCondition(
            [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
            [System.Windows.Automation.ControlType]::Document
        )
        $docs = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $condDoc)
        foreach ($d in $docs) {
            $vp = $null
            try {
                if ($d.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {
                    if ($vp.Current.Value) { $entryUrls.Add([string]$vp.Current.Value) }
                }
            } catch {}
        }

        $ma = Find-MultiAttr $w
        $props = Read-Props $ma
        $isPreview = ($entryUrls | Where-Object { $_ -match "entry=pcb3d|entry=pcb2d" } | Measure-Object).Count -gt 0

        $windows.Add([ordered]@{
            hwnd = $hwndHex
            pid = $wpid
            name = $wname
            rect = if ($rect.IsEmpty) { $null } else { @([int]$rect.X, [int]$rect.Y, [int]$rect.Width, [int]$rect.Height) }
            has_preview_document = $isPreview
            document_urls = @($entryUrls)
            property_panel_visible = ($null -ne $ma)
            properties = $props
            _el = $w
        })
    }
    $w = $walker.GetNextSibling($w)
}

if ($Mode -eq "inspect") {
    $clean = @($windows | ForEach-Object {
        $o = [ordered]@{}
        foreach ($k in $_.Keys) { if ($k -ne "_el") { $o[$k] = $_[$k] } }
        $o
    })
    @{
        ok = $true
        lceda_process_count = $pids.Count
        window_count = $clean.Count
        windows = $clean
    } | ConvertTo-Json -Depth 8
    exit 0
}

# Toggle mode: match target window explicitly
$matched = @($windows | Where-Object {
    ($TargetHwnd -and ($_.hwnd -ieq $TargetHwnd)) -or
    ($WindowMatch -and ($_.name -like "*$WindowMatch*"))
})
if ($matched.Count -eq 0) {
    @{ ok = $false; error = "No EasyEDA Pro window matched filter"; window_match = $WindowMatch; target_hwnd = $TargetHwnd; available = @($windows | ForEach-Object { @{ hwnd = $_.hwnd; name = $_.name } }) } | ConvertTo-Json -Depth 6
    exit 2
}
if ($matched.Count -gt 1) {
    @{ ok = $false; error = "Multiple EasyEDA Pro windows matched filter; specify a tighter --window-match or --hwnd"; matched = @($matched | ForEach-Object { @{ hwnd = $_.hwnd; name = $_.name } }) } | ConvertTo-Json -Depth 6
    exit 2
}

$target = $matched[0]
$elWin = $target["_el"]
$ma = Ensure-PropertyTabOpen $elWin
if ($null -eq $ma) {
    @{ ok = $false; error = "Could not open/locate Properties panel (aid='multi-attr') in target window"; hwnd = $target.hwnd; name = $target.name } | ConvertTo-Json -Depth 6
    exit 3
}

$results = [ordered]@{}
$allOk = $true
if ($SetSide) {
    $r = Set-DropdownProp $elWin $ma "板面" $SetSide
    $results["板面"] = $r
    if (-not $r.ok) { $allOk = $false }
}
if ($SetColor) {
    $r = Set-DropdownProp $elWin $ma "板子颜色" $SetColor
    $results["板子颜色"] = $r
    if (-not $r.ok) { $allOk = $false }
}
if ($SetFinish) {
    $r = Set-DropdownProp $elWin $ma "焊盘喷镀" $SetFinish
    $results["焊盘喷镀"] = $r
    if (-not $r.ok) { $allOk = $false }
}

$afterProps = Read-Props (Find-MultiAttr $elWin)
@{
    ok = $allOk
    hwnd = $target.hwnd
    name = $target.name
    actions = $results
    properties_after = $afterProps
} | ConvertTo-Json -Depth 8
if (-not $allOk) { exit 4 }
"""


def run_uia_probe(
    *,
    mode: str = "inspect",
    window_match: str = "",
    target_hwnd: str = "",
    set_color: str = "",
    set_finish: str = "",
    set_side: str = "",
) -> dict[str, Any]:
    """Execute the built-in PowerShell .NET UIA helper and parse its JSON response."""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory(prefix="pcb_craft_uia_") as td:
        ps_file = Path(td) / "uia_helper.ps1"
        ps_file.write_text(_PS_SCRIPT, encoding="utf-8-sig")
        cmd = [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ps_file),
            "-Mode",
            mode,
            "-WindowMatch",
            window_match,
            "-TargetHwnd",
            target_hwnd,
            "-SetColor",
            set_color,
            "-SetFinish",
            set_finish,
            "-SetSide",
            set_side,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        raw = proc.stdout.strip()
        if not raw:
            return {"ok": False, "returncode": proc.returncode, "stderr": proc.stderr.strip()}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {"ok": False, "returncode": proc.returncode, "stdout": raw, "stderr": proc.stderr.strip()}
        data["returncode"] = proc.returncode
        return data


def main() -> int:
    parser = argparse.ArgumentParser(
        description="PCB Craft Studio — EasyEDA Pro Desktop UIA Properties Inspector & Color/Finish Helper"
    )
    parser.add_argument("--inspect", action="store_true", help="Read-only inspection of all open EasyEDA Pro windows (default)")
    parser.add_argument("--window-match", default="", help="Substring match on EasyEDA Pro window title (required for toggle actions)")
    parser.add_argument("--hwnd", default="", help="Exact hex HWND filter (e.g. 0x15908FA)")
    parser.add_argument("--set-color", default="", help="Target board color: green|blue|red|white|yellow|black|purple|copper (or Chinese)")
    parser.add_argument("--set-finish", default="", help="Target pad plating finish: ENIG|HASL|金色|锡色")
    parser.add_argument("--set-side", default="", help="Target 2D preview side: top|bottom|顶面|底面")
    args = parser.parse_args()

    want_toggle = bool(args.set_color or args.set_finish or args.set_side)
    if want_toggle and not (args.window_match or args.hwnd):
        print(json.dumps({"ok": False, "error": "Safety guard: toggle actions require --window-match or --hwnd"}, ensure_ascii=False))
        return 2

    c_val = COLOR_MAP.get(args.set_color.strip().lower(), args.set_color.strip()) if args.set_color else ""
    f_val = FINISH_MAP.get(args.set_finish.strip().lower(), args.set_finish.strip()) if args.set_finish else ""
    s_val = SIDE_MAP.get(args.set_side.strip().lower(), args.set_side.strip()) if args.set_side else ""

    res = run_uia_probe(
        mode="toggle" if want_toggle else "inspect",
        window_match=args.window_match,
        target_hwnd=args.hwnd,
        set_color=c_val,
        set_finish=f_val,
        set_side=s_val,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
