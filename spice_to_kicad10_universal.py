#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Universal SPICE (.cir/.net/.sp/.lib/.sub/.txt) -> KiCad 10 Schematic (.kicad_sch) [PRO]
-----------------------------------------------------------------------------------------
Bygger et pænt, professionelt, lagdelt og A*-routet KiCad 10-skema ud fra enhver
SPICE-netliste – uden hardcodet kredsløbstype.

Funktioner:
  1. Fuld SPICE-parser (R, C, L, D, Q, M, J, V, I, B, E, G, H, F, X-subcircuits)
     inkl. linjefortsættelser ('+'), kommentarer ('*' / ';') og .subckt/.ends.
  2. Automatisk opdeling i logiske blokke (Hovedsignalvej + Hjælpe-/sideblokke)
     med stiplede rammer og bloktitler (inspireret af build_schematic.py).
  3. Smart symbolvalg:
       - B-kilder med LAMP/BULB/PAERE i navnet -> ægte glødepæresymbol (Custom:Lamp)
       - Alle B-kilder gemmer deres lange formel skjult i 'Spice_Model'
       - 5-benede subcircuits med op-amp-navn -> trekantet Custom:OPAMP_5P
       - GND/VSS/0 og VCC/VDD/+5V/VREF/VGND -> lokale power-symboler ved benet
  4. Lagdelt placering med barycenter-sortering og PAV-justering, så forbundne
     ben flugter vandret og krydsninger minimeres.
  5. Tekst-spærring i RoutingGrid (Reference/Value-felter spærres før routing),
     så A*-routerens ledninger aldrig kører tværs gennem tekst.
  6. Indbygget selvtest: parentesbalance, UUID-unikhed og KiCad 10 fill-typer.

Kørsel:
    python spice_to_kicad10_universal_pro.py
"""

import heapq
import math
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)


# ---------------------------------------------------------------------------
# Konstanter (KiCad 10 grid & A*-omkostninger)
# ---------------------------------------------------------------------------

GRID_MM = 1.27  # 50 mil standard KiCad schematic grid
GND_NAMES = {"0", "gnd", "agnd", "dgnd", "pgnd", "vss", "gnda", "gndd", "com"}
VCC_NAMES = {"vcc", "vdd", "+5v", "5v", "+3v3", "3v3", "+12v", "12v", "v+", "avcc", "dvcc"}
REF_NAMES = {"vref", "vgnd", "agnd_ref", "vmid"}
VALID_FILL_TYPES = {"none", "outline", "hatch", "reverse_hatch", "cross_hatch", "color", "background"}

C_STEP = 1.0
C_BEND = 3.0
C_CROSS = 8.0
C_NEAR = 0.4

DIRS = [(1, 0), (-1, 0), (0, 1), (0, -1)]
AXIS = {(1, 0): "h", (-1, 0): "h", (0, 1): "v", (0, -1): "v"}


def new_uuid() -> str:
    return str(uuid.uuid4())


def snap(val: float, grid: float = GRID_MM) -> float:
    return round(round(val / grid) * grid, 4)


def to_g(mm_val: float) -> int:
    return int(round(mm_val / GRID_MM))


def to_mm(g_val: int) -> float:
    return round(g_val * GRID_MM, 4) + 0.0


def fmt_num(val: float) -> str:
    s = f"{val:.4f}".rstrip("0").rstrip(".")
    return "0" if s == "-0" else s


def esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def est_text_w(text: str, h: float = 1.27) -> float:
    return len(text) * h * 0.8 + 0.6


def is_gnd_node(node: str) -> bool:
    return node.strip().lower() in GND_NAMES


def is_vcc_node(node: str) -> bool:
    return node.strip().lower() in VCC_NAMES


def is_ref_node(node: str) -> bool:
    return node.strip().lower() in REF_NAMES


def is_power_node(node: str) -> bool:
    return is_gnd_node(node) or is_vcc_node(node) or is_ref_node(node)


def is_lamp_comp(comp: "SpiceComponent") -> bool:
    name = (comp.ref + " " + comp.value).lower()
    return comp.comp_type == "B" and any(k in name for k in ("lamp", "bulb", "paere", "pære"))


def is_opamp_comp(comp: "SpiceComponent") -> bool:
    if comp.comp_type != "X" or len(comp.nodes) != 5:
        return False
    name = (comp.ref + " " + comp.value).lower()
    return any(k in name for k in ("opamp", "mcp", "tl0", "ne553", "lm358", "lm324", "ad8", "opa", "u1", "xu"))


# ---------------------------------------------------------------------------
# Datastrukturer
# ---------------------------------------------------------------------------

@dataclass
class SpiceComponent:
    ref: str
    comp_type: str       # 'R','C','L','D','Q','M','J','V','I','B','E','G','H','F','X'
    nodes: List[str]
    value: str
    raw_line: str = ""
    params: Dict[str, str] = field(default_factory=dict)


@dataclass
class SubcktDef:
    name: str
    pins: List[str]
    body_lines: List[str] = field(default_factory=list)


@dataclass
class ParseResult:
    title: str
    components: List[SpiceComponent]
    subckts: Dict[str, SubcktDef]
    directives: List[str]
    warnings: List[str]

    @property
    def unique_nodes(self) -> Set[str]:
        nodes: Set[str] = set()
        for c in self.components:
            for n in c.nodes:
                nodes.add(n)
        return nodes


@dataclass
class PlacedPin:
    number: str
    node: str
    rel_g: Tuple[int, int]
    out_dir: Tuple[int, int]
    abs_g: Tuple[int, int] = (0, 0)


@dataclass
class PlacedComp:
    comp: SpiceComponent
    lib_id: str
    display_value: str
    angle: int
    pins: List[PlacedPin]
    body_bbox_mm: Tuple[float, float, float, float]
    ref_offset: Tuple[float, float]
    val_offset: Tuple[float, float]
    extra_props: Dict[str, str] = field(default_factory=dict)
    ox: int = 0
    oy: int = 0
    layer: int = 0
    block_id: int = 0
    is_opamp: bool = False


# ---------------------------------------------------------------------------
# SPICE-parser
# ---------------------------------------------------------------------------

def _strip_inline_comment(line: str) -> str:
    in_quotes = False
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ";" and not in_quotes:
            return line[:idx].strip()
    return line.strip()


def _join_continuations(raw_text: str) -> List[str]:
    logical_lines: List[str] = []
    for raw_line in raw_text.splitlines():
        cleaned = _strip_inline_comment(raw_line.strip())
        if not cleaned or cleaned.startswith("*"):
            continue
        if cleaned.startswith("+"):
            cont = cleaned[1:].strip()
            if logical_lines and cont:
                logical_lines[-1] = logical_lines[-1] + " " + cont
        else:
            logical_lines.append(cleaned)
    return logical_lines


def _split_value_and_params(tokens: List[str]) -> Tuple[str, Dict[str, str]]:
    params: Dict[str, str] = {}
    val_parts: List[str] = []
    for tok in tokens:
        if "=" in tok:
            k, v = tok.split("=", 1)
            params[k.strip()] = v.strip()
        else:
            val_parts.append(tok)
    value = " ".join(val_parts).strip() if val_parts else ""
    return value, params


def parse_spice_text(raw_text: str, default_title: str = "SPICE Schematic") -> ParseResult:
    lines = _join_continuations(raw_text)
    components: List[SpiceComponent] = []
    subckts: Dict[str, SubcktDef] = {}
    directives: List[str] = []
    warnings: List[str] = []

    current_subckt: Optional[SubcktDef] = None
    title = default_title

    for rl in raw_text.splitlines():
        s = rl.strip()
        if s:
            if s.startswith("*"):
                cand = s.lstrip("*").strip()
                if cand:
                    title = cand
            elif not s.startswith("."):
                first_tok = s.split()[0] if s.split() else ""
                if first_tok and first_tok[0].upper() not in "RCLDQMJVIEXGHFB":
                    title = s
            break

    for line in lines:
        low = line.lower()

        if low.startswith(".subckt"):
            parts = line.split()
            if len(parts) >= 2:
                sc_name = parts[1]
                sc_pins = parts[2:]
                current_subckt = SubcktDef(name=sc_name, pins=sc_pins)
                subckts[sc_name.lower()] = current_subckt
            directives.append(line)
            continue

        if low.startswith(".ends"):
            current_subckt = None
            directives.append(line)
            continue

        if current_subckt is not None:
            current_subckt.body_lines.append(line)
            continue

        if line.startswith("."):
            directives.append(line)
            continue

        parts = line.split()
        if len(parts) < 3:
            warnings.append(f"Sprunget over (for få tokens): {line}")
            continue

        ref = parts[0]
        prefix = ref[0].upper()

        if prefix in ("R", "C", "L"):
            if len(parts) < 4:
                warnings.append(f"Ugyldig {prefix}-linje: {line}")
                continue
            val, params = _split_value_and_params(parts[3:])
            components.append(SpiceComponent(ref, prefix, [parts[1], parts[2]], val or prefix, line, params))

        elif prefix == "D":
            if len(parts) < 4:
                warnings.append(f"Ugyldig D-linje: {line}")
                continue
            val, params = _split_value_and_params(parts[3:])
            components.append(SpiceComponent(ref, "D", [parts[1], parts[2]], val or "D", line, params))

        elif prefix in ("V", "I", "B"):
            nodes = [parts[1], parts[2]]
            if prefix == "B":
                expr = " ".join(parts[3:]).strip()
                components.append(SpiceComponent(ref, "B", nodes, expr or "B_SRC", line, {}))
            else:
                val, params = _split_value_and_params(parts[3:])
                default_val = "VDC" if prefix == "V" else "IDC"
                components.append(SpiceComponent(ref, prefix, nodes, val or default_val, line, params))

        elif prefix == "Q":
            if len(parts) < 5:
                warnings.append(f"Ugyldig Q-linje: {line}")
                continue
            if len(parts) >= 6 and "=" not in parts[4]:
                nodes = [parts[1], parts[2], parts[3]]
                val, params = _split_value_and_params(parts[5:])
                if not val:
                    val = parts[4]
            else:
                nodes = [parts[1], parts[2], parts[3]]
                val, params = _split_value_and_params(parts[4:])
            components.append(SpiceComponent(ref, "Q", nodes, val or "NPN", line, params))

        elif prefix == "J":
            if len(parts) < 5:
                warnings.append(f"Ugyldig J-linje: {line}")
                continue
            val, params = _split_value_and_params(parts[4:])
            components.append(SpiceComponent(ref, "J", [parts[1], parts[2], parts[3]], val or "NJF", line, params))

        elif prefix == "M":
            if len(parts) < 6:
                warnings.append(f"Ugyldig M-linje: {line}")
                continue
            val, params = _split_value_and_params(parts[5:])
            components.append(SpiceComponent(ref, "M", parts[1:5], val or "NMOS", line, params))

        elif prefix in ("E", "G"):
            if len(parts) < 6:
                warnings.append(f"Ugyldig {prefix}-linje: {line}")
                continue
            val, params = _split_value_and_params(parts[5:])
            components.append(SpiceComponent(ref, prefix, parts[1:5], val or prefix, line, params))

        elif prefix in ("H", "F"):
            if len(parts) < 5:
                warnings.append(f"Ugyldig {prefix}-linje: {line}")
                continue
            val, params = _split_value_and_params(parts[3:])
            components.append(SpiceComponent(ref, prefix, parts[1:3], val or prefix, line, params))

        elif prefix == "X":
            clean_tokens: List[str] = []
            params = {}
            for tok in parts[1:]:
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    params[k.strip()] = v.strip()
                else:
                    clean_tokens.append(tok)
            if len(clean_tokens) < 2:
                warnings.append(f"Ugyldig X-linje: {line}")
                continue
            components.append(SpiceComponent(ref, "X", clean_tokens[:-1], clean_tokens[-1], line, params))

        else:
            warnings.append(f"Ukendt SPICE-element (sprunget over): {line}")

    return ParseResult(title=title, components=components, subckts=subckts, directives=directives, warnings=warnings)


def parse_spice_file(filepath: str) -> ParseResult:
    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        raw_text = f.read()
    return parse_spice_text(raw_text, default_title=os.path.splitext(os.path.basename(filepath))[0])


# ---------------------------------------------------------------------------
# Indlejrede KiCad 10 lib_symbols (inkl. Custom:Lamp, Custom:OPAMP_5P, power:VCC)
# ---------------------------------------------------------------------------

def _make_generic_subckt_symbol(
    lib_name: str, num_pins: int, pin_names: Optional[List[str]] = None
) -> Tuple[str, List[Tuple[str, float, float, Tuple[int, int]]]]:
    left_count = (num_pins + 1) // 2
    right_count = num_pins - left_count
    rows = max(left_count, right_count, 1)

    pitch = 2.54
    half_h = snap((rows * pitch) / 2.0 + 1.27, GRID_MM)
    half_w = 7.62
    pin_len = 2.54

    pin_defs: List[str] = []
    pin_offsets: List[Tuple[str, float, float, Tuple[int, int]]] = []
    top_y = (rows - 1) * pitch / 2.0

    for i in range(left_count):
        pnum = str(i + 1)
        pname = pin_names[i] if (pin_names and i < len(pin_names)) else pnum
        py = snap(top_y - i * pitch, GRID_MM)
        px = -(half_w + pin_len)
        pin_defs.append(
            f'        (pin passive line (at {fmt_num(px)} {fmt_num(py)} 0) (length {fmt_num(pin_len)}) '
            f'(name "{esc(pname)}" (effects (font (size 1.0 1.0)))) '
            f'(number "{pnum}" (effects (font (size 1.0 1.0)))))'
        )
        pin_offsets.append((pnum, px, -py, (-1, 0)))

    for i in range(right_count):
        idx = left_count + i
        pnum = str(idx + 1)
        pname = pin_names[idx] if (pin_names and idx < len(pin_names)) else pnum
        py = snap(top_y - i * pitch, GRID_MM)
        px = half_w + pin_len
        pin_defs.append(
            f'        (pin passive line (at {fmt_num(px)} {fmt_num(py)} 180) (length {fmt_num(pin_len)}) '
            f'(name "{esc(pname)}" (effects (font (size 1.0 1.0)))) '
            f'(number "{pnum}" (effects (font (size 1.0 1.0)))))'
        )
        pin_offsets.append((pnum, px, -py, (1, 0)))

    short_name = lib_name.split(":", 1)[1] if ":" in lib_name else lib_name
    sexpr = (
        f'    (symbol "{esc(lib_name)}" (pin_names (offset 0.635))\n'
        f'      (exclude_from_sim no) (in_bom yes) (on_board yes)\n'
        f'      (property "Reference" "U" (at 0 {fmt_num(half_h + 1.905)} 0) (effects (font (size 1.27 1.27))))\n'
        f'      (property "Value" "{esc(short_name)}" (at 0 {fmt_num(-(half_h + 1.905))} 0) (effects (font (size 1.27 1.27))))\n'
        f'      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        f'      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        f'      (symbol "{esc(short_name)}_0_1"\n'
        f'        (rectangle (start {fmt_num(-half_w)} {fmt_num(half_h)}) (end {fmt_num(half_w)} {fmt_num(-half_h)})\n'
        f'          (stroke (width 0.254) (type default)) (fill (type background))))\n'
        f'      (symbol "{esc(short_name)}_1_1"\n'
        + "\n".join(pin_defs)
        + "))"
    )
    return sexpr, pin_offsets


def build_base_lib_symbols() -> str:
    return """    (symbol "Device:R" (pin_numbers (hide yes)) (pin_names (offset 0))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "R" (at 2.032 0 90) (effects (font (size 1.27 1.27))))
      (property "Value" "R" (at 0 0 90) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at -1.778 0 90) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "R_0_1"
        (rectangle (start -1.016 -2.54) (end 1.016 2.54)
          (stroke (width 0.254) (type default)) (fill (type none))))
      (symbol "R_1_1"
        (pin passive line (at 0 3.81 270) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Device:C" (pin_numbers (hide yes)) (pin_names (offset 0.254))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "C" (at 0.635 2.54 0) (effects (font (size 1.27 1.27)) (justify left)))
      (property "Value" "C" (at 0.635 -2.54 0) (effects (font (size 1.27 1.27)) (justify left)))
      (property "Footprint" "" (at 0.9652 -3.81 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "C_0_1"
        (polyline (pts (xy -2.032 -0.762) (xy 2.032 -0.762)) (stroke (width 0.508) (type default)) (fill (type none)))
        (polyline (pts (xy -2.032 0.762) (xy 2.032 0.762)) (stroke (width 0.508) (type default)) (fill (type none))))
      (symbol "C_1_1"
        (pin passive line (at 0 3.81 270) (length 3.048) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 3.048) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Device:L" (pin_numbers (hide yes)) (pin_names (offset 1.016))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "L" (at 1.27 0 90) (effects (font (size 1.27 1.27))))
      (property "Value" "L" (at -1.905 0 90) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "L_0_1"
        (rectangle (start -1.016 -2.54) (end 1.016 2.54)
          (stroke (width 0.254) (type default)) (fill (type outline))))
      (symbol "L_1_1"
        (pin passive line (at 0 3.81 270) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Device:D" (pin_numbers (hide yes)) (pin_names (offset 1.016))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "D" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
      (property "Value" "D" (at 0 -2.54 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "D_0_1"
        (polyline (pts (xy -1.27 1.27) (xy -1.27 -1.27)) (stroke (width 0.254) (type default)) (fill (type none)))
        (polyline (pts (xy 1.27 0) (xy -1.27 0)) (stroke (width 0) (type default)) (fill (type none)))
        (polyline (pts (xy 1.27 1.27) (xy 1.27 -1.27) (xy -1.27 0) (xy 1.27 1.27)) (stroke (width 0.254) (type default)) (fill (type none))))
      (symbol "D_1_1"
        (pin passive line (at -3.81 0 0) (length 2.54) (name "K" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 3.81 0 180) (length 2.54) (name "A" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Custom:Lamp" (pin_numbers (hide yes)) (pin_names (offset 0))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "LA" (at 3.81 1.27 0) (effects (font (size 1.27 1.27))))
      (property "Value" "Lamp" (at 3.81 -1.27 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "Lamp_0_1"
        (circle (center 0 0) (radius 2.54) (stroke (width 0.254) (type default)) (fill (type none)))
        (polyline (pts (xy -1.796 -1.796) (xy 1.796 1.796)) (stroke (width 0.254) (type default)) (fill (type none)))
        (polyline (pts (xy -1.796 1.796) (xy 1.796 -1.796)) (stroke (width 0.254) (type default)) (fill (type none))))
      (symbol "Lamp_1_1"
        (pin passive line (at 0 5.08 270) (length 2.54) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -5.08 90) (length 2.54) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Simulation_SPICE:VDC" (pin_numbers (hide yes)) (pin_names (offset 0))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "V" (at 3.81 1.27 0) (effects (font (size 1.27 1.27))))
      (property "Value" "VDC" (at 3.81 -1.27 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "VDC_0_1"
        (circle (center 0 0) (radius 2.54) (stroke (width 0.254) (type default)) (fill (type none))))
      (symbol "VDC_1_1"
        (pin power_out line (at 0 5.08 270) (length 2.54) (name "+" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin power_out line (at 0 -5.08 90) (length 2.54) (name "-" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Simulation_SPICE:IDC" (pin_numbers (hide yes)) (pin_names (offset 0))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "I" (at 3.81 1.27 0) (effects (font (size 1.27 1.27))))
      (property "Value" "IDC" (at 3.81 -1.27 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "IDC_0_1"
        (circle (center 0 0) (radius 2.54) (stroke (width 0.254) (type default)) (fill (type none)))
        (polyline (pts (xy 0 1.27) (xy 0 -1.27)) (stroke (width 0.254) (type default)) (fill (type none))))
      (symbol "IDC_1_1"
        (pin passive line (at 0 5.08 270) (length 2.54) (name "+" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -5.08 90) (length 2.54) (name "-" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Simulation_SPICE:BSRC" (pin_numbers (hide yes)) (pin_names (offset 0))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "B" (at 3.81 1.27 0) (effects (font (size 1.27 1.27))))
      (property "Value" "BSRC" (at 3.81 -1.27 0) (effects (font (size 1.0 1.0))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "BSRC_0_1"
        (polyline (pts (xy 0 2.54) (xy 2.54 0) (xy 0 -2.54) (xy -2.54 0) (xy 0 2.54))
          (stroke (width 0.254) (type default)) (fill (type none))))
      (symbol "BSRC_1_1"
        (pin passive line (at 0 5.08 270) (length 2.54) (name "+" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -5.08 90) (length 2.54) (name "-" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Custom:OPAMP_5P" (pin_names (offset 0.127))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "U" (at 0 7.62 0) (effects (font (size 1.27 1.27))))
      (property "Value" "OPAMP" (at 0 -7.62 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "OPAMP_5P_0_1"
        (polyline (pts (xy -5.08 5.08) (xy 5.08 0) (xy -5.08 -5.08) (xy -5.08 5.08))
          (stroke (width 0.254) (type default)) (fill (type background))))
      (symbol "OPAMP_5P_1_1"
        (pin input line (at -7.62 2.54 0) (length 2.54) (name "+" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.0 1.0)))))
        (pin input line (at -7.62 -2.54 0) (length 2.54) (name "-" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.0 1.0)))))
        (pin power_in line (at 0 5.08 270) (length 2.54) (name "VDD" (effects (font (size 0.9 0.9)) (hide yes))) (number "3" (effects (font (size 0.9 0.9)))))
        (pin power_in line (at 0 -5.08 90) (length 2.54) (name "VSS" (effects (font (size 0.9 0.9)) (hide yes))) (number "4" (effects (font (size 0.9 0.9)))))
        (pin output line (at 7.62 0 180) (length 2.54) (name "~" (effects (font (size 1.27 1.27)))) (number "5" (effects (font (size 1.0 1.0)))))))
    (symbol "power:GND" (power) (pin_names (offset 0))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "#PWR" (at 0 -6.35 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Value" "GND" (at 0 -3.81 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "GND_0_1"
        (polyline (pts (xy 0 0) (xy 0 -1.27) (xy 1.27 -1.27) (xy 0 -2.54) (xy -1.27 -1.27) (xy 0 -1.27))
          (stroke (width 0) (type default)) (fill (type none))))
      (symbol "GND_1_1"
        (pin power_in line (at 0 0 270) (length 0) (hide yes) (name "GND" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))))
    (symbol "power:VCC" (power) (pin_names (offset 0))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "#PWR" (at 0 -3.81 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Value" "VCC" (at 0 3.81 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "VCC_0_1"
        (polyline (pts (xy -0.762 1.27) (xy 0 2.54)) (stroke (width 0) (type default)) (fill (type none)))
        (polyline (pts (xy 0 0) (xy 0 2.54)) (stroke (width 0) (type default)) (fill (type none)))
        (polyline (pts (xy 0 2.54) (xy 0.762 1.27)) (stroke (width 0) (type default)) (fill (type none))))
      (symbol "VCC_1_1"
        (pin power_in line (at 0 0 90) (length 0) (hide yes) (name "VCC" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))))
    (symbol "power:REF" (power) (pin_names (offset 0))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "#PWR" (at 0 -3.81 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Value" "REF" (at 0 3.048 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "REF_0_1"
        (circle (center 0 1.27) (radius 0.762) (stroke (width 0.254) (type default)) (fill (type none)))
        (polyline (pts (xy 0 0) (xy 0 0.508)) (stroke (width 0.254) (type default)) (fill (type none))))
      (symbol "REF_1_1"
        (pin power_in line (at 0 0 90) (length 0) (hide yes) (name "REF" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))))"""


# ---------------------------------------------------------------------------
# A*-gitter og router (med tekst-spærring)
# ---------------------------------------------------------------------------

class RoutingGrid:
    def __init__(self) -> None:
        self.blocked: Set[Tuple[int, int]] = set()
        self.near: Set[Tuple[int, int]] = set()
        self.pins: Dict[Tuple[int, int], str] = {}
        self.wires: Dict[Tuple[int, int], Dict[str, Set[str]]] = {}
        self.points: Dict[Tuple[int, int], Set[str]] = {}

    def block_rect_mm(self, x0: float, y0: float, x1: float, y1: float, margin: float = 0.0, mark_near: bool = True) -> None:
        gx0 = math.ceil((x0 - margin) / GRID_MM - 1e-6)
        gy0 = math.ceil((y0 - margin) / GRID_MM - 1e-6)
        gx1 = math.floor((x1 + margin) / GRID_MM + 1e-6)
        gy1 = math.floor((y1 + margin) / GRID_MM + 1e-6)
        for x in range(gx0, gx1 + 1):
            for y in range(gy0, gy1 + 1):
                self.blocked.add((x, y))
        if mark_near:
            for x in range(gx0 - 1, gx1 + 2):
                self.near.add((x, gy0 - 1))
                self.near.add((x, gy1 + 1))
            for y in range(gy0 - 1, gy1 + 2):
                self.near.add((gx0 - 1, y))
                self.near.add((gx1 + 1, y))

    def add_path(self, net: str, path: List[Tuple[int, int]]) -> None:
        for i, c in enumerate(path):
            axes = self.wires.setdefault(c, {}).setdefault(net, set())
            if i > 0:
                axes.add(AXIS[(c[0] - path[i - 1][0], c[1] - path[i - 1][1])])
            if i < len(path) - 1:
                axes.add(AXIS[(path[i + 1][0] - c[0], path[i + 1][1] - c[1])])
            if i == 0 or i == len(path) - 1:
                self.points.setdefault(c, set()).add(net)
            else:
                a = (c[0] - path[i - 1][0], c[1] - path[i - 1][1])
                b = (path[i + 1][0] - c[0], path[i + 1][1] - c[1])
                if a != b:
                    self.points.setdefault(c, set()).add(net)


def astar_route(
    grid: RoutingGrid,
    net: str,
    start: Tuple[int, int],
    start_dir: Optional[Tuple[int, int]],
    goals: Set[Tuple[int, int]],
    bounds: Tuple[int, int, int, int],
    pin_out_dir: Dict[Tuple[int, int], Tuple[int, int]],
) -> Optional[List[Tuple[int, int]]]:
    if not goals:
        return None
    mx0 = min(c[0] for c in goals)
    mx1 = max(c[0] for c in goals)
    my0 = min(c[1] for c in goals)
    my1 = max(c[1] for c in goals)

    def heur(c: Tuple[int, int]) -> int:
        dx = mx0 - c[0] if c[0] < mx0 else (c[0] - mx1 if c[0] > mx1 else 0)
        dy = my0 - c[1] if c[1] < my0 else (c[1] - my1 if c[1] > my1 else 0)
        return dx + dy

    open_heap = []
    best_g = {}
    parent = {}
    cnt = 0

    for d in ([start_dir] if start_dir else DIRS):
        st = (start, None, d)
        best_g[st] = 0.0
        heapq.heappush(open_heap, (heur(start), cnt, 0.0, st))
        cnt += 1

    while open_heap:
        _, _, g_cost, st = heapq.heappop(open_heap)
        if best_g.get(st, math.inf) < g_cost:
            continue
        c, arr_dir, forced_dir = st
        if arr_dir is not None and c in goals:
            path = [c]
            cur = st
            while cur in parent:
                cur = parent[cur]
                path.append(cur[0])
            return path[::-1]

        crossing = c in grid.wires and net not in grid.wires[c] and arr_dir is not None
        for d in DIRS:
            if forced_dir and d != forced_dir:
                continue
            if crossing and d != arr_dir:
                continue
            if arr_dir is not None and d == (-arr_dir[0], -arr_dir[1]):
                continue
            nxt = (c[0] + d[0], c[1] + d[1])
            if not (bounds[0] <= nxt[0] <= bounds[2] and bounds[1] <= nxt[1] <= bounds[3]):
                continue

            step_cost = C_STEP
            if nxt in grid.pins:
                if nxt not in goals or grid.pins[nxt] != net:
                    continue
                ud = pin_out_dir.get(nxt)
                if ud is not None and d != (-ud[0], -ud[1]):
                    continue
            elif nxt in grid.blocked:
                continue

            foreign = {k: v for k, v in grid.wires.get(nxt, {}).items() if k != net}
            if foreign:
                if nxt in goals:
                    continue
                if any(nxt in grid.points and k in grid.points[nxt] for k in foreign):
                    continue
                if any(AXIS[d] in axes for axes in foreign.values()):
                    continue
                step_cost += C_CROSS

            if arr_dir is not None and d != arr_dir:
                step_cost += C_BEND
            if nxt in grid.near:
                step_cost += C_NEAR

            ng = g_cost + step_cost
            nst = (nxt, d, None)
            if ng < best_g.get(nst, math.inf):
                best_g[nst] = ng
                parent[nst] = st
                heapq.heappush(open_heap, (ng + heur(nxt), cnt, ng, nst))
                cnt += 1
    return None


# ---------------------------------------------------------------------------
# Universal Pro KiCad 10 Schematic Builder
# ---------------------------------------------------------------------------

class UniversalProBuilder:
    def __init__(self, project_name: str, max_per_col: int = 3, use_global_labels: bool = False) -> None:
        self.project_name = project_name
        self.max_per_col = max(1, int(max_per_col))
        self.paper = "A3"
        self.use_global_labels = use_global_labels
        self.root_uuid = new_uuid()
        self.extra_lib_symbols: Dict[str, str] = {}
        self.subckt_pin_cache: Dict[str, List[Tuple[str, float, float, Tuple[int, int]]]] = {}
        self.placed: List[PlacedComp] = []
        self.blocks: List[List[PlacedComp]] = []
        self.block_frames: List[Tuple[float, float, float, float, str]] = []
        self.grid = RoutingGrid()
        self.pin_out_dir: Dict[Tuple[int, int], Tuple[int, int]] = {}
        self.paths_by_net: Dict[str, List[List[Tuple[int, int]]]] = {}
        self.segments_by_net: Dict[str, List[Tuple[Tuple[int, int], Tuple[int, int]]]] = {}
        self.junctions: List[Tuple[int, int]] = []
        self.net_labels: List[Tuple[str, float, float, int]] = []
        self.gnd_positions: List[Tuple[int, int]] = []
        self.vcc_positions: List[Tuple[int, int, str]] = []
        self.ref_positions: List[Tuple[int, int, str, Tuple[int, int]]] = []
        self.texts: List[Tuple[str, float, float, float]] = []
        self.fallback_notes: List[str] = []
        self.generated_uuids: Set[str] = {self.root_uuid}
        self.pwr_counter = 1

    def _uid(self) -> str:
        u = new_uuid()
        self.generated_uuids.add(u)
        return u

    def _ensure_subckt_lib(self, num_pins: int, pin_names: Optional[List[str]] = None):
        lib_id = f"Generic:SUBCKT_{num_pins}P"
        if lib_id not in self.extra_lib_symbols:
            sexpr, offsets = _make_generic_subckt_symbol(lib_id, num_pins, pin_names=pin_names)
            self.extra_lib_symbols[lib_id] = sexpr
            self.subckt_pin_cache[lib_id] = offsets
        return lib_id, self.subckt_pin_cache[lib_id]

    @staticmethod
    def _pav(desired: List[float], heights: List[float], weights: List[float]) -> List[float]:
        """Pool Adjacent Violators til lodret justering uden overlap."""
        off = [0.0]
        for h in heights[:-1]:
            off.append(off[-1] + h)
        z = [d - o for d, o in zip(desired, off)]
        blocks = []
        for zi, wi in zip(z, weights):
            blocks.append([zi * wi, wi, 1])
            while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
                s, ww, n = blocks.pop()
                blocks[-1][0] += s
                blocks[-1][1] += ww
                blocks[-1][2] += n
        y = []
        for s, ww, n in blocks:
            y += [s / ww] * n
        return [yi + oi for yi, oi in zip(y, off)]

    def _build_placed_comps(self, result: ParseResult) -> None:
        for comp in result.components:
            t = comp.comp_type
            extra: Dict[str, str] = {}
            if t in ("R", "C", "L"):
                is_shunt = is_power_node(comp.nodes[0]) or is_power_node(comp.nodes[1])
                lib_id = {"R": "Device:R", "C": "Device:C", "L": "Device:L"}[t]
                if is_shunt:
                    angle = 0
                    p1, p2 = (0, -3), (0, 3)
                    d1, d2 = (0, -1), (0, 1)
                    if is_gnd_node(comp.nodes[0]) and not is_gnd_node(comp.nodes[1]):
                        pins = [PlacedPin("1", comp.nodes[1], p1, d1), PlacedPin("2", comp.nodes[0], p2, d2)]
                    elif is_vcc_node(comp.nodes[1]) and not is_vcc_node(comp.nodes[0]):
                        pins = [PlacedPin("1", comp.nodes[1], p1, d1), PlacedPin("2", comp.nodes[0], p2, d2)]
                    else:
                        pins = [PlacedPin("1", comp.nodes[0], p1, d1), PlacedPin("2", comp.nodes[1], p2, d2)]
                    bbox = (-2.0, -3.2, 2.0, 3.2)
                    ref_off, val_off = (5.08, -1.27), (5.08, 1.27)
                else:
                    angle = 90
                    pins = [
                        PlacedPin("1", comp.nodes[0], (-3, 0), (-1, 0)),
                        PlacedPin("2", comp.nodes[1], (3, 0), (1, 0)),
                    ]
                    bbox = (-3.2, -2.0, 3.2, 2.0)
                    ref_off, val_off = (0.0, -4.445), (0.0, 4.445)
                self.placed.append(PlacedComp(comp, lib_id, comp.value, angle, pins, bbox, ref_off, val_off, extra))

            elif t == "D":
                pins = [
                    PlacedPin("1", comp.nodes[1], (-3, 0), (-1, 0)),
                    PlacedPin("2", comp.nodes[0], (3, 0), (1, 0)),
                ]
                self.placed.append(PlacedComp(comp, "Device:D", comp.value, 0, pins, (-2.5, -2.0, 2.5, 2.0), (0.0, -3.175), (0.0, 3.175), extra))

            elif is_lamp_comp(comp):
                pins = [
                    PlacedPin("1", comp.nodes[0], (0, -4), (0, -1)),
                    PlacedPin("2", comp.nodes[1], (0, 4), (0, 1)),
                ]
                extra["Spice_Model"] = comp.value
                self.placed.append(PlacedComp(comp, "Custom:Lamp", "Lamp", 0, pins, (-3.2, -3.2, 3.2, 3.2), (6.35, -1.27), (6.35, 1.27), extra))

            elif t in ("V", "I", "B"):
                lib_id = {"V": "Simulation_SPICE:VDC", "I": "Simulation_SPICE:IDC", "B": "Simulation_SPICE:BSRC"}[t]
                if is_gnd_node(comp.nodes[0]) and not is_gnd_node(comp.nodes[1]):
                    # Sæt GND nederst og signalnet øverst for pænere routing i Blok 3
                    pins = [
                        PlacedPin("1", comp.nodes[1], (0, -4), (0, -1)),
                        PlacedPin("2", comp.nodes[0], (0, 4), (0, 1)),
                    ]
                else:
                    pins = [
                        PlacedPin("1", comp.nodes[0], (0, -4), (0, -1)),
                        PlacedPin("2", comp.nodes[1], (0, 4), (0, 1)),
                    ]
                if t == "B":
                    disp = "B_EXPR"
                    extra["Spice_Model"] = comp.value
                    bbox_b = (-3.2, -3.2, 3.2, 3.2)
                    ref_off_b, val_off_b = (6.35, -1.27), (6.35, 1.27)
                else:
                    disp = comp.value
                    bbox_b = (-3.0, -3.0, 3.0, 3.0)
                    ref_off_b, val_off_b = (5.08, -1.27), (5.08, 1.27)
                self.placed.append(PlacedComp(comp, lib_id, disp, 0, pins, bbox_b, ref_off_b, val_off_b, extra))

            elif is_opamp_comp(comp):
                pins = [
                    PlacedPin("1", comp.nodes[0], (-6, -2), (-1, 0)),
                    PlacedPin("2", comp.nodes[1], (-6, 2), (-1, 0)),
                    PlacedPin("3", comp.nodes[2], (0, -4), (0, -1)),
                    PlacedPin("4", comp.nodes[3], (0, 4), (0, 1)),
                    PlacedPin("5", comp.nodes[4], (6, 0), (1, 0)),
                ]
                self.placed.append(PlacedComp(comp, "Custom:OPAMP_5P", comp.value, 0, pins, (-5.5, -5.5, 5.5, 5.5), (-6.35, -7.62), (7.62, 6.35), extra, is_opamp=True))

            else:
                num_pins = max(len(comp.nodes), 1)
                pin_names = None
                if t == "X":
                    sc = result.subckts.get(comp.value.lower())
                    if sc and len(sc.pins) == num_pins:
                        pin_names = sc.pins
                lib_id, offsets = self._ensure_subckt_lib(num_pins, pin_names=pin_names)
                pins = []
                for idx, (pnum, dx, dy, out_d) in enumerate(offsets):
                    if idx < len(comp.nodes):
                        pins.append(PlacedPin(pnum, comp.nodes[idx], (to_g(dx), to_g(dy)), out_d))
                rows = max((num_pins + 1) // 2, 1)
                hh = snap((rows * 2.54) / 2.0 + 1.27, GRID_MM)
                self.placed.append(PlacedComp(comp, lib_id, comp.value, 0, pins, (-8.0, -hh, 8.0, hh), (0.0, -(hh + 1.905)), (0.0, hh + 1.905), extra))

    def _partition_blocks(self) -> None:
        """Deler komponenterne op i: Forsyning (kun power-net) + sammenhængende signalblokke."""
        power_only: List[PlacedComp] = []
        signal_pcs: List[PlacedComp] = []
        for pc in self.placed:
            sig_pins = [p for p in pc.pins if not is_power_node(p.node)]
            if not sig_pins:
                power_only.append(pc)
            else:
                signal_pcs.append(pc)

        node_to_pcs: Dict[str, List[PlacedComp]] = {}
        for pc in signal_pcs:
            for p in pc.pins:
                if not is_power_node(p.node):
                    node_to_pcs.setdefault(p.node, []).append(pc)

        adj: Dict[int, Set[int]] = {id(pc): set() for pc in signal_pcs}
        for pcs in node_to_pcs.values():
            for a in pcs:
                for b in pcs:
                    if a is not b:
                        adj[id(a)].add(id(b))

        id_map = {id(pc): pc for pc in signal_pcs}
        visited: Set[int] = set()
        comps_blocks: List[List[PlacedComp]] = []
        for pc in signal_pcs:
            if id(pc) in visited:
                continue
            grp = []
            q = [id(pc)]
            visited.add(id(pc))
            while q:
                cur = q.pop(0)
                grp.append(id_map[cur])
                for nxt in adj[cur]:
                    if nxt not in visited:
                        visited.add(nxt)
                        q.append(nxt)
            comps_blocks.append(grp)

        # Sorter så største signalblok kommer først
        comps_blocks.sort(key=lambda g: -len(g))
        self.blocks = []
        if power_only:
            self.blocks.append(power_only)
        self.blocks.extend(comps_blocks)

    def _layout_block(self, pcs: List[PlacedComp], x_start_g: int, y_start_g: int) -> Tuple[int, int, int, int]:
        """Lagdelt layout med barycenter-sortering + PAV-justering for én blok."""
        node_to_pcs: Dict[str, List[PlacedComp]] = {}
        for pc in pcs:
            for p in pc.pins:
                if not is_power_node(p.node):
                    node_to_pcs.setdefault(p.node, []).append(pc)

        adj: Dict[int, Set[int]] = {id(pc): set() for pc in pcs}
        for grp in node_to_pcs.values():
            for a in grp:
                for b in grp:
                    if a is not b:
                        adj[id(a)].add(id(b))

        # BFS-lag
        sources = [pc for pc in pcs if pc.comp.comp_type in ("V", "I", "B")] or [pc for pc in pcs if pc.is_opamp] or pcs[:1]
        layer_map: Dict[int, int] = {}
        q = []
        for s in sources:
            layer_map[id(s)] = 0
            q.append(id(s))
        while q:
            cur = q.pop(0)
            for nxt in adj[cur]:
                if nxt not in layer_map:
                    layer_map[nxt] = layer_map[cur] + 1
                    q.append(nxt)
        for pc in pcs:
            if id(pc) not in layer_map:
                layer_map[id(pc)] = 0

        raw_cols: Dict[int, List[PlacedComp]] = {}
        for pc in pcs:
            raw_cols.setdefault(layer_map[id(pc)], []).append(pc)

        # Del kolonner med mere end max_per_col op
        cols: List[List[PlacedComp]] = []
        for c in sorted(raw_cols):
            cp = sorted(raw_cols[c], key=lambda p: (0 if p.is_opamp else 1, p.comp.ref))
            for i in range(0, len(cp), self.max_per_col):
                cols.append(cp[i:i + self.max_per_col])

        # Barycenter-sortering (2 gennemløb frem og tilbage)
        order: Dict[int, int] = {id(pc): i for col in cols for i, pc in enumerate(col)}
        for pass_i in range(4):
            idxs = range(len(cols)) if pass_i % 2 == 0 else range(len(cols) - 1, -1, -1)
            for ci in idxs:
                ref_ids = {id(p) for p in cols[ci - 1]} if (pass_i % 2 == 0 and ci > 0) else (
                    {id(p) for p in cols[ci + 1]} if (pass_i % 2 == 1 and ci + 1 < len(cols)) else set()
                )
                if not ref_ids:
                    continue

                def bary(pc: PlacedComp) -> float:
                    nb = [order[nid] for nid in adj[id(pc)] if nid in ref_ids]
                    return sum(nb) / len(nb) if nb else float(order[id(pc)])

                cols[ci].sort(key=lambda p: (bary(p), order[id(p)]))
                for i, p in enumerate(cols[ci]):
                    order[id(p)] = i

        # X-placering og start-Y (mere luft til power-symboler og labels)
        col_gap_g = 28
        row_h_g = 26.0
        x_g = x_start_g
        for ci, col in enumerate(cols):
            for ri, pc in enumerate(col):
                pc.layer = ci
                pc.ox = x_g
                pc.oy = int(round(y_start_g + ri * row_h_g))
                for pin in pc.pins:
                    pin.abs_g = (pc.ox + pin.rel_g[0], pc.oy + pin.rel_g[1])
            x_g += col_gap_g

        # Iterativ median-justering med PAV (fra build_schematic_2.py) så forbundne ben flugter
        for pass_i in range(8):
            idxs = range(len(cols)) if pass_i % 2 == 0 else range(len(cols) - 1, -1, -1)
            for ci in idxs:
                col = cols[ci]
                desired, heights, weights = [], [], []
                for pc in col:
                    cands = []
                    for pin in pc.pins:
                        if is_power_node(pin.node):
                            continue
                        for other in node_to_pcs.get(pin.node, []):
                            if other is pc or other.layer == ci:
                                continue
                            for opin in other.pins:
                                if opin.node == pin.node:
                                    cands.append(float(other.oy + opin.rel_g[1] - pin.rel_g[1]))
                    if cands:
                        cands.sort()
                        desired.append(cands[len(cands) // 2])
                        weights.append(float(len(cands)))
                    else:
                        desired.append(float(pc.oy))
                        weights.append(0.1)
                    heights.append(26.0 if pc.is_opamp else 24.0)
                ys = self._pav(desired, heights, weights)
                prev_min = None
                for pc, yv, hv in zip(col, ys, heights):
                    yt = int(round(yv))
                    if prev_min is not None and yt < prev_min:
                        yt = prev_min
                    pc.oy = yt
                    for pin in pc.pins:
                        pin.abs_g = (pc.ox + pin.rel_g[0], pc.oy + pin.rel_g[1])
                    prev_min = yt + int(round(hv))

        min_x = min(pc.ox for pc in pcs) - 18
        max_x = max(pc.ox for pc in pcs) + 20
        min_y = min(pc.oy for pc in pcs) - 16
        max_y = max(pc.oy for pc in pcs) + 16
        return min_x, min_y, max_x, max_y

    def _layout_all_blocks(self) -> None:
        self._partition_blocks()
        x_cur = 24
        y_top = 34
        max_y_all = y_top
        for bi, grp in enumerate(self.blocks):
            is_pwr_blk = all(all(is_power_node(p.node) for p in pc.pins) for pc in grp)
            title = "Blok: Forsyning" if is_pwr_blk else f"Blok {bi + 1}: Signalkredsløb ({len(grp)} komp.)"
            x0, y0, x1, y1 = self._layout_block(grp, x_cur + 10, y_top + 10)
            self.block_frames.append((to_mm(x0), to_mm(y0), to_mm(x1), to_mm(y1), title))
            x_cur = x1 + 10
            max_y_all = max(max_y_all, y1)

        total_w = to_mm(x_cur + 12)
        total_h = to_mm(max_y_all + 20)
        if total_w > 594 or total_h > 420:
            self.paper = "A1"
        elif total_w > 440 or total_h > 310:
            self.paper = "A2"
        else:
            self.paper = "A3"

    def _auto_orient_2pin_comps(self) -> None:
        """
        Vælger automatisk 0, 90, 180 eller 270 grader for 2-benede ikke-power komponenter
        (R, C, L, D samt B-kilder der ikke sidder på GND/VCC/REF) ud fra hvor de forbundne
        nabo-ben fysisk ligger på skærmen.
        """
        net_map: Dict[str, List[Tuple[PlacedComp, PlacedPin]]] = {}
        for pc in self.placed:
            for p in pc.pins:
                if not is_power_node(p.node):
                    net_map.setdefault(p.node, []).append((pc, p))

        for pc in self.placed:
            if pc.comp.comp_type not in ("R", "C", "L", "D", "B") or len(pc.pins) != 2:
                continue
            if is_power_node(pc.pins[0].node) or is_power_node(pc.pins[1].node):
                continue

            def avg_neighbor(pin: PlacedPin) -> Optional[Tuple[float, float]]:
                pts = [
                    (float(op.abs_g[0]), float(op.abs_g[1]))
                    for opc, op in net_map.get(pin.node, [])
                    if opc is not pc
                ]
                if not pts:
                    return None
                return (sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts))

            p0, p1 = avg_neighbor(pc.pins[0]), avg_neighbor(pc.pins[1])
            if not p0 or not p1:
                continue

            dx = p1[0] - p0[0]
            dy = p1[1] - p0[1]

            if pc.comp.comp_type in ("R", "C", "L"):
                if abs(dy) > abs(dx):
                    if dy >= 0:
                        pc.angle = 0
                        pc.pins[0].rel_g, pc.pins[0].out_dir = (0, -3), (0, -1)
                        pc.pins[1].rel_g, pc.pins[1].out_dir = (0, 3), (0, 1)
                    else:
                        pc.angle = 180
                        pc.pins[0].rel_g, pc.pins[0].out_dir = (0, 3), (0, 1)
                        pc.pins[1].rel_g, pc.pins[1].out_dir = (0, -3), (0, -1)
                    pc.body_bbox_mm = (-2.0, -3.2, 2.0, 3.2)
                    pc.ref_offset, pc.val_offset = (5.08, -1.27), (5.08, 1.27)
                else:
                    if dx >= 0:
                        pc.angle = 90
                        pc.pins[0].rel_g, pc.pins[0].out_dir = (-3, 0), (-1, 0)
                        pc.pins[1].rel_g, pc.pins[1].out_dir = (3, 0), (1, 0)
                    else:
                        pc.angle = 270
                        pc.pins[0].rel_g, pc.pins[0].out_dir = (3, 0), (1, 0)
                        pc.pins[1].rel_g, pc.pins[1].out_dir = (-3, 0), (-1, 0)
                    pc.body_bbox_mm = (-3.2, -2.0, 3.2, 2.0)
                    pc.ref_offset, pc.val_offset = (0.0, -4.445), (0.0, 4.445)

            elif pc.comp.comp_type == "D":
                # Device:D standard (angle=0): pin 1 (K) ved (-3,0), pin 2 (A) ved (3,0)
                if abs(dy) > abs(dx):
                    if dy >= 0:
                        pc.angle = 270
                        pc.pins[0].rel_g, pc.pins[0].out_dir = (0, -3), (0, -1)
                        pc.pins[1].rel_g, pc.pins[1].out_dir = (0, 3), (0, 1)
                    else:
                        pc.angle = 90
                        pc.pins[0].rel_g, pc.pins[0].out_dir = (0, 3), (0, 1)
                        pc.pins[1].rel_g, pc.pins[1].out_dir = (0, -3), (0, -1)
                    pc.body_bbox_mm = (-2.0, -2.5, 2.0, 2.5)
                    pc.ref_offset, pc.val_offset = (5.08, -1.27), (5.08, 1.27)
                else:
                    if dx >= 0:
                        pc.angle = 0
                        pc.pins[0].rel_g, pc.pins[0].out_dir = (-3, 0), (-1, 0)
                        pc.pins[1].rel_g, pc.pins[1].out_dir = (3, 0), (1, 0)
                    else:
                        pc.angle = 180
                        pc.pins[0].rel_g, pc.pins[0].out_dir = (3, 0), (1, 0)
                        pc.pins[1].rel_g, pc.pins[1].out_dir = (-3, 0), (-1, 0)
                    pc.body_bbox_mm = (-2.5, -2.0, 2.5, 2.0)
                    pc.ref_offset, pc.val_offset = (0.0, -4.445), (0.0, 4.445)

            elif pc.comp.comp_type == "B":
                # B-kilder (BSRC og Lamp): standard (angle=0) har pin 1 ved (0,-4), pin 2 ved (0,4)
                if abs(dy) > abs(dx):
                    if dy >= 0:
                        pc.angle = 0
                        pc.pins[0].rel_g, pc.pins[0].out_dir = (0, -4), (0, -1)
                        pc.pins[1].rel_g, pc.pins[1].out_dir = (0, 4), (0, 1)
                    else:
                        pc.angle = 180
                        pc.pins[0].rel_g, pc.pins[0].out_dir = (0, 4), (0, 1)
                        pc.pins[1].rel_g, pc.pins[1].out_dir = (0, -4), (0, -1)
                    pc.body_bbox_mm = (-3.2, -3.2, 3.2, 3.2)
                    pc.ref_offset, pc.val_offset = (6.35, -1.27), (6.35, 1.27)
                else:
                    if dx >= 0:
                        pc.angle = 90
                        pc.pins[0].rel_g, pc.pins[0].out_dir = (-4, 0), (-1, 0)
                        pc.pins[1].rel_g, pc.pins[1].out_dir = (4, 0), (1, 0)
                    else:
                        pc.angle = 270
                        pc.pins[0].rel_g, pc.pins[0].out_dir = (4, 0), (1, 0)
                        pc.pins[1].rel_g, pc.pins[1].out_dir = (-4, 0), (-1, 0)
                    pc.body_bbox_mm = (-3.2, -3.2, 3.2, 3.2)
                    pc.ref_offset, pc.val_offset = (0.0, -5.08), (0.0, 5.08)

            for pin in pc.pins:
                pin.abs_g = (pc.ox + pin.rel_g[0], pc.oy + pin.rel_g[1])

    def _register_obstacles(self) -> None:
        for pc in self.placed:
            ox_mm, oy_mm = to_mm(pc.ox), to_mm(pc.oy)
            x0, y0, x1, y1 = pc.body_bbox_mm
            self.grid.block_rect_mm(ox_mm + x0, oy_mm + y0, ox_mm + x1, oy_mm + y1, margin=0.5)
            # Spær også Reference- og Value-teksters bbox så wires ikke krydser tekst
            for txt, (dx, dy) in ((pc.comp.ref, pc.ref_offset), (pc.display_value, pc.val_offset)):
                w = est_text_w(txt)
                self.grid.block_rect_mm(ox_mm + dx - w / 2, oy_mm + dy - 0.9, ox_mm + dx + w / 2, oy_mm + dy + 0.9, margin=0.6, mark_near=False)
        for pc in self.placed:
            for pin in pc.pins:
                self.grid.blocked.discard(pin.abs_g)
                self.grid.pins[pin.abs_g] = pin.node
                self.pin_out_dir[pin.abs_g] = pin.out_dir

    def _place_power_symbols(self) -> None:
        for pc in self.placed:
            for pin in pc.pins:
                px, py = pin.abs_g
                dx, dy = pin.out_dir
                if is_gnd_node(pin.node):
                    gx, gy = px + dx * 2, py + dy * 2
                    path = [(px, py), (px + dx, py + dy), (gx, gy)]
                    self.grid.add_path("GND", path)
                    self.paths_by_net.setdefault("GND", []).append(path)
                    self.gnd_positions.append((gx, gy))
                    self.grid.blocked.add((gx, gy + 1))
                elif is_vcc_node(pin.node):
                    vx, vy = px + dx * 2, py + dy * 2
                    path = [(px, py), (px + dx, py + dy), (vx, vy)]
                    self.grid.add_path(pin.node, path)
                    self.paths_by_net.setdefault(pin.node, []).append(path)
                    self.vcc_positions.append((vx, vy, pin.node))
                    self.grid.blocked.add((vx, vy - 1))
                elif is_ref_node(pin.node):
                    rx, ry = px + dx * 2, py + dy * 2
                    path = [(px, py), (px + dx, py + dy), (rx, ry)]
                    self.grid.add_path(pin.node, path)
                    self.paths_by_net.setdefault(pin.node, []).append(path)
                    self.ref_positions.append((rx, ry, pin.node, (dx, dy)))
                    self.grid.blocked.add((rx + dx, ry + dy))

    def _route_all_nets(self) -> None:
        net_pins: Dict[str, List[PlacedPin]] = {}
        for pc in self.placed:
            for pin in pc.pins:
                if not is_power_node(pin.node):
                    net_pins.setdefault(pin.node, []).append(pin)

        max_x = max(pc.ox for pc in self.placed) + 28
        max_y = max(pc.oy for pc in self.placed) + 28
        bounds = (4, 10, max_x, max_y)

        ordered_nets = sorted(
            net_pins.items(),
            key=lambda kv: (len(kv[1]), max(p.abs_g[0] for p in kv[1]) - min(p.abs_g[0] for p in kv[1])),
        )

        for net, pins in ordered_nets:
            if len(pins) < 2:
                continue
            tree: Set[Tuple[int, int]] = {pins[0].abs_g}
            remaining = list(pins[1:])
            while remaining:
                p = min(remaining, key=lambda pp: min(abs(pp.abs_g[0] - c[0]) + abs(pp.abs_g[1] - c[1]) for c in tree))
                remaining.remove(p)
                path = astar_route(self.grid, net, p.abs_g, p.out_dir, tree, bounds, self.pin_out_dir)
                if path is None:
                    path = astar_route(self.grid, net, p.abs_g, None, tree, bounds, self.pin_out_dir)
                if path is None:
                    self.fallback_notes.append(f"Net '{net}' ved pin {p.number} faldt tilbage til label.")
                    ex, ey = p.abs_g[0] + p.out_dir[0] * 2, p.abs_g[1] + p.out_dir[1] * 2
                    stub = [p.abs_g, (ex, ey)]
                    self.grid.add_path(net, stub)
                    self.paths_by_net.setdefault(net, []).append(stub)
                    ang = 180 if p.out_dir[0] < 0 else 0
                    self.net_labels.append((net, to_mm(ex), to_mm(ey), ang))
                    continue
                self.grid.add_path(net, path)
                self.paths_by_net.setdefault(net, []).append(path)
                tree |= set(path)

    def _split_segments_and_junctions(self) -> None:
        def on_seg(p, a, b):
            if a[0] == b[0] == p[0]:
                return min(a[1], b[1]) < p[1] < max(a[1], b[1])
            if a[1] == b[1] == p[1]:
                return min(a[0], b[0]) < p[0] < max(a[0], b[0])
            return False

        for net, paths in self.paths_by_net.items():
            segs = []
            for path in paths:
                if len(path) < 2:
                    continue
                a = path[0]
                for i in range(1, len(path)):
                    if i == len(path) - 1 or (path[i + 1][0] - path[i][0], path[i + 1][1] - path[i][1]) != (
                        path[i][0] - path[i - 1][0],
                        path[i][1] - path[i - 1][1],
                    ):
                        segs.append((a, path[i]))
                        a = path[i]

            changed = True
            while changed:
                changed = False
                endpoints = {pt for s in segs for pt in s} | {c for c, nn in self.grid.pins.items() if nn == net}
                new_segs = []
                for a, b in segs:
                    split = False
                    for pt in endpoints:
                        if pt != a and pt != b and on_seg(pt, a, b):
                            new_segs += [(a, pt), (pt, b)]
                            split = changed = True
                            break
                    if not split:
                        new_segs.append((a, b))
                segs = list(dict.fromkeys(tuple(sorted(s)) for s in new_segs))

            self.segments_by_net[net] = segs
            deg: Dict[Tuple[int, int], int] = {}
            for a, b in segs:
                deg[a] = deg.get(a, 0) + 1
                deg[b] = deg.get(b, 0) + 1
            for pt, d in deg.items():
                if d + (1 if pt in self.grid.pins else 0) >= 3:
                    self.junctions.append(pt)

    def _add_net_name_labels(self) -> None:
        for net, segs in self.segments_by_net.items():
            if is_power_node(net) or not segs:
                continue
            horiz = [s for s in segs if s[0][1] == s[1][1]]
            target = max(horiz, key=lambda s: abs(s[0][0] - s[1][0])) if horiz else segs[0]
            x_mid = to_mm((target[0][0] + target[1][0]) // 2)
            y_mid = to_mm((target[0][1] + target[1][1]) // 2)
            self.net_labels.append((net, x_mid, y_mid, 0))

    def build(self, result: ParseResult) -> None:
        self.texts.append((result.title, 20.32, 15.24, 2.54))
        self.texts.append(
            (
                f"Komponenter: {len(result.components)} | Blokke: auto | "
                f"Barycenter + PAV + Tekst-spærring + A*-routed",
                20.32, 20.32, 1.4,
            )
        )
        self._build_placed_comps(result)
        self._layout_all_blocks()
        self._auto_orient_2pin_comps()
        self._register_obstacles()
        self._place_power_symbols()
        self._route_all_nets()
        self._split_segments_and_junctions()
        self._add_net_name_labels()
        # Indsæt ngspice/SPICE-direktiver inkl. .subckt-modeller nederst til venstre
        sim_lines: List[str] = []
        for sc in result.subckts.values():
            sim_lines.append(f".subckt {sc.name} {' '.join(sc.pins)}")
            sim_lines.extend(sc.body_lines)
            sim_lines.append(f".ends {sc.name}")
        for d in result.directives:
            if not d.lower().startswith((".subckt", ".ends", ".end", ".backanno")):
                sim_lines.append(d)
        if sim_lines:
            max_y = max((bf[3] for bf in self.block_frames), default=120.0) + 10.16
            self.texts.append(("SPICE / ngspice direktiver & subckts:", 20.32, max_y, 1.8))
            for idx, line in enumerate(sim_lines):
                self.texts.append((line, 20.32, max_y + 4.5 + idx * 3.2, 1.27))

    def render(self) -> str:
        header = (
            '(kicad_sch (version 20250114) (generator "eeschema") (generator_version "10.0")\n'
            f'  (uuid "{self.root_uuid}")\n'
            f'  (paper "{self.paper}")\n'
            '  (title_block\n'
            f'    (title "{esc(self.project_name)}")\n'
            '    (comment 1 "Genereret fra SPICE til KiCad 10 (Universal PRO)")\n'
            '  )\n'
        )
        all_syms = build_base_lib_symbols()
        if self.extra_lib_symbols:
            all_syms += "\n" + "\n".join(self.extra_lib_symbols.values())
        body = [f"  (lib_symbols\n{all_syms}\n  )"]

        for x0, y0, x1, y1, btitle in self.block_frames:
            body.append(
                f'  (rectangle (start {fmt_num(x0)} {fmt_num(y0)}) (end {fmt_num(x1)} {fmt_num(y1)})\n'
                f'    (stroke (width 0.254) (type dash))\n'
                f'    (fill (type none))\n'
                f'    (uuid "{self._uid()}"))'
            )
            body.append(
                f'  (text "{esc(btitle)}" (exclude_from_sim no)\n'
                f'    (at {fmt_num(x0 + 2.54)} {fmt_num(y0 + 3.81)} 0)\n'
                f'    (effects (font (size 1.8 1.8) (thickness 0.36) (bold yes)) (justify left bottom))\n'
                f'    (uuid "{self._uid()}"))'
            )

        for txt, x, y, sz in self.texts:
            body.append(
                f'  (text "{esc(txt)}" (exclude_from_sim no)\n'
                f'    (at {fmt_num(x)} {fmt_num(y)} 0)\n'
                f'    (effects (font (size {fmt_num(sz)} {fmt_num(sz)})) (justify left))\n'
                f'    (uuid "{self._uid()}"))'
            )

        for pt in sorted(set(self.junctions)):
            body.append(
                f'  (junction (at {fmt_num(to_mm(pt[0]))} {fmt_num(to_mm(pt[1]))}) (diameter 0) (color 0 0 0 0)\n'
                f'    (uuid "{self._uid()}"))'
            )

        for net in sorted(self.segments_by_net):
            for a, b in self.segments_by_net[net]:
                body.append(
                    f'  (wire (pts (xy {fmt_num(to_mm(a[0]))} {fmt_num(to_mm(a[1]))}) '
                    f'(xy {fmt_num(to_mm(b[0]))} {fmt_num(to_mm(b[1]))}))\n'
                    f'    (stroke (width 0) (type default))\n'
                    f'    (uuid "{self._uid()}"))'
                )

        tag = "global_label" if self.use_global_labels else "label"
        shape = " (shape input)" if self.use_global_labels else ""
        for net, x, y, ang in self.net_labels:
            just = "right bottom" if ang == 180 else "left bottom"
            body.append(
                f'  ({tag} "{esc(net)}"{shape} (at {fmt_num(x)} {fmt_num(y)} {ang})\n'
                f'    (effects (font (size 1.27 1.27)) (justify {just}))\n'
                f'    (uuid "{self._uid()}"))'
            )

        for pc in self.placed:
            x, y = to_mm(pc.ox), to_mm(pc.oy)
            rx, ry = x + pc.ref_offset[0], y + pc.ref_offset[1]
            vx, vy = x + pc.val_offset[0], y + pc.val_offset[1]
            txt_ang = 0
            props = [
                f'    (property "Reference" "{esc(pc.comp.ref)}" (at {fmt_num(rx)} {fmt_num(ry)} {txt_ang}) (do_not_autoplace yes) (effects (font (size 1.27 1.27))))',
                f'    (property "Value" "{esc(pc.display_value)}" (at {fmt_num(vx)} {fmt_num(vy)} {txt_ang}) (do_not_autoplace yes) (effects (font (size 1.27 1.27))))',
                f'    (property "Footprint" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) (hide yes)))',
                f'    (property "Datasheet" "~" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) (hide yes)))',
            ]
            for pk, pv in pc.extra_props.items():
                props.append(
                    f'    (property "{esc(pk)}" "{esc(pv)}" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.0 1.0)) (hide yes)))'
                )
            pins_sexpr = [f'    (pin "{esc(p.number)}" (uuid "{self._uid()}"))' for p in pc.pins]
            body.append(
                f'  (symbol (lib_id "{esc(pc.lib_id)}") (at {fmt_num(x)} {fmt_num(y)} {pc.angle}) (unit 1)\n'
                f'    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
                f'    (uuid "{self._uid()}")\n'
                + "\n".join(props) + "\n"
                + "\n".join(pins_sexpr) + "\n"
                f'    (instances (project "{esc(self.project_name)}" (path "/{self.root_uuid}" (reference "{esc(pc.comp.ref)}") (unit 1)))))'
            )

        for gx, gy in self.gnd_positions:
            x, y = to_mm(gx), to_mm(gy)
            ref = f"#PWR{self.pwr_counter:03d}"
            self.pwr_counter += 1
            body.append(
                f'  (symbol (lib_id "power:GND") (at {fmt_num(x)} {fmt_num(y)} 0) (unit 1)\n'
                f'    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
                f'    (uuid "{self._uid()}")\n'
                f'    (property "Reference" "{ref}" (at {fmt_num(x)} {fmt_num(y + 6.35)} 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
                f'    (property "Value" "GND" (at {fmt_num(x)} {fmt_num(y + 3.81)} 0) (effects (font (size 1.27 1.27))))\n'
                f'    (property "Footprint" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
                f'    (property "Datasheet" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
                f'    (pin "1" (uuid "{self._uid()}"))\n'
                f'    (instances (project "{esc(self.project_name)}" (path "/{self.root_uuid}" (reference "{ref}") (unit 1)))))'
            )

        for vx, vy, net_name in self.vcc_positions:
            x, y = to_mm(vx), to_mm(vy)
            ref = f"#PWR{self.pwr_counter:03d}"
            self.pwr_counter += 1
            body.append(
                f'  (symbol (lib_id "power:VCC") (at {fmt_num(x)} {fmt_num(y)} 0) (unit 1)\n'
                f'    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
                f'    (uuid "{self._uid()}")\n'
                f'    (property "Reference" "{ref}" (at {fmt_num(x)} {fmt_num(y - 3.81)} 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
                f'    (property "Value" "{esc(net_name)}" (at {fmt_num(x)} {fmt_num(y - 3.81)} 0) (effects (font (size 1.27 1.27))))\n'
                f'    (property "Footprint" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
                f'    (property "Datasheet" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
                f'    (pin "1" (uuid "{self._uid()}"))\n'
                f'    (instances (project "{esc(self.project_name)}" (path "/{self.root_uuid}" (reference "{ref}") (unit 1)))))'
            )

        for rx, ry, net_name, (dx, dy) in self.ref_positions:
            x, y = to_mm(rx), to_mm(ry)
            ref = f"#PWR{self.pwr_counter:03d}"
            self.pwr_counter += 1
            # power:REF er tegnet opad (0, -1). Rotér så cirklen peger væk fra komponenten.
            rot_map = {(0, -1): 0, (0, 1): 180, (-1, 0): 90, (1, 0): 270}
            ang = rot_map.get((dx, dy), 0)
            vx, vy = x + dx * 4.5, y + dy * 4.5
            just_str = " (justify left)" if dx > 0 else (" (justify right)" if dx < 0 else "")
            body.append(
                f'  (symbol (lib_id "power:REF") (at {fmt_num(x)} {fmt_num(y)} {ang}) (unit 1)\n'
                f'    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
                f'    (uuid "{self._uid()}")\n'
                f'    (property "Reference" "{ref}" (at {fmt_num(vx)} {fmt_num(vy)} 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
                f'    (property "Value" "{esc(net_name)}" (at {fmt_num(vx)} {fmt_num(vy)} 0) (effects (font (size 1.27 1.27)){just_str}))\n'
                f'    (property "Footprint" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
                f'    (property "Datasheet" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
                f'    (pin "1" (uuid "{self._uid()}"))\n'
                f'    (instances (project "{esc(self.project_name)}" (path "/{self.root_uuid}" (reference "{ref}") (unit 1)))))'
            )

        footer = '\n  (sheet_instances\n    (path "/" (page "1")))\n)\n'
        return header + "\n" + "\n".join(body) + footer


# ---------------------------------------------------------------------------
# Selvtest af S-expression
# ---------------------------------------------------------------------------

def validate_kicad_sexpr(sexpr: str) -> List[str]:
    errors: List[str] = []
    depth = 0
    in_str = False
    escaped = False
    for i, ch in enumerate(sexpr):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_str:
            escaped = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                errors.append(f"Uventet lukkeparentes ')' ved tegn {i}.")
                break
    if in_str:
        errors.append("Uafsluttet tekststreng.")
    if depth != 0:
        errors.append(f"Ubalancerede parenteser (slutdybde = {depth}).")

    uuids = re.findall(r'\(uuid "([0-9a-fA-F-]{36})"\)', sexpr)
    if len(uuids) != len(set(uuids)):
        errors.append("Dublerede UUID'er fundet.")

    for ft in re.findall(r'\(fill\s+\(type\s+([^\s\)]+)\)\)', sexpr):
        if ft not in VALID_FILL_TYPES:
            errors.append(f"Ugyldig fill-type '{ft}'.")

    valid_justify = {"left", "right", "top", "bottom", "mirror"}
    for jblock in re.findall(r'\(justify\s+([^\)]+)\)', sexpr):
        for tok in jblock.split():
            if tok not in valid_justify:
                errors.append(f"Ugyldig justify-værdi '{tok}' (KiCad 10 forventer en af: {sorted(valid_justify)}).")

    for req in ("(kicad_sch", "(lib_symbols", "(sheet_instances"):
        if req not in sexpr:
            errors.append(f"Manglende obligatorisk blok: {req}")
    return errors


# ---------------------------------------------------------------------------
# PySide6 GUI
# ---------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Universal SPICE -> KiCad 10 Schematic Generator (PRO v8)")
        self.resize(820, 600)
        self.parse_result: Optional[ParseResult] = None

        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)

        grp_file = QGroupBox("1. Vælg SPICE-fil (.cir, .net, .sp, .lib, .sub, .txt)")
        f_lay = QHBoxLayout(grp_file)
        self.ed_in = QLineEdit()
        btn_in = QPushButton("Åbn SPICE-fil...")
        btn_in.clicked.connect(self.on_open_spice)
        f_lay.addWidget(self.ed_in, 1)
        f_lay.addWidget(btn_in)
        layout.addWidget(grp_file)

        grp_cfg = QGroupBox("2. Layout- og eksportindstillinger")
        c_lay = QHBoxLayout(grp_cfg)
        c_lay.addWidget(QLabel("Maks. komponenter pr. kolonne:"))
        self.sp_max_col = QSpinBox()
        self.sp_max_col.setRange(1, 10)
        self.sp_max_col.setValue(3)
        c_lay.addWidget(self.sp_max_col)
        self.chk_global = QCheckBox("Brug global_label til netnavne")
        c_lay.addWidget(self.chk_global)
        c_lay.addStretch(1)
        layout.addWidget(grp_cfg)

        self.log = QTextEdit()
        self.log.setReadOnly(True)
        layout.addWidget(self.log, 1)

        btn_save = QPushButton("Generer Universal PRO KiCad 10 Schematic (.kicad_sch)...")
        btn_save.setMinimumHeight(40)
        btn_save.clicked.connect(self.on_save_kicad)
        layout.addWidget(btn_save)

    def on_open_spice(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Hent SPICE-fil", "", "SPICE (*.cir *.net *.sp *.sub *.lib *.txt);;Alle filer (*.*)"
        )
        if not path:
            return
        self.ed_in.setText(path)
        self.log.clear()
        try:
            res = parse_spice_file(path)
            self.parse_result = res
            self.log.append(f"Indlæst: {path}")
            self.log.append(f"Komponenter: {len(res.components)} | Unikke knuder: {len(res.unique_nodes)}")
            for w in res.warnings:
                self.log.append(f"  [!] {w}")
        except Exception as exc:
            QMessageBox.critical(self, "Læsefejl", str(exc))

    def on_save_kicad(self) -> None:
        if not self.parse_result or not self.parse_result.components:
            QMessageBox.warning(self, "Ingen data", "Åbn først en gyldig SPICE-fil.")
            return
        default_out = os.path.splitext(self.ed_in.text())[0] + "_pro_v8.kicad_sch"
        out_path, _ = QFileDialog.getSaveFileName(
            self, "Gem KiCad 10 Schematic", default_out, "KiCad 10 Schematic (*.kicad_sch)"
        )
        if not out_path:
            return
        try:
            proj = os.path.splitext(os.path.basename(out_path))[0]
            builder = UniversalProBuilder(
                proj,
                max_per_col=self.sp_max_col.value(),
                use_global_labels=self.chk_global.isChecked(),
            )
            builder.build(self.parse_result)
            sexpr = builder.render()
            errors = validate_kicad_sexpr(sexpr)
            if errors:
                QMessageBox.critical(self, "Valideringsfejl", "\n".join(errors))
                return
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(sexpr)
            segs = sum(len(s) for s in builder.segments_by_net.values())
            self.log.append(f"\n[OK] Gemt: {out_path}")
            self.log.append(
                f"     Ark: {builder.paper} | Blokke: {len(builder.block_frames)} | Wires: {segs} "
                f"| Junctions: {len(set(builder.junctions))} | Fallbacks: {len(builder.fallback_notes)}"
            )
            for note in builder.fallback_notes:
                self.log.append(f"  [!] {note}")
            QMessageBox.information(self, "Færdig", f"Universal PRO KiCad 10 schematic gemt:\n{out_path}")
        except Exception as exc:
            QMessageBox.critical(self, "Fejl ved generering", str(exc))


def main() -> None:
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
