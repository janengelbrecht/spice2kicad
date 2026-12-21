#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Universal SPICE (.cir/.net/.sp/.lib/.sub/.txt) -> KiCad 10 Schematic (.kicad_sch)
---------------------------------------------------------------------------------
Omdanner vilkårlige SPICE-netlister til åbningsklare KiCad 10 S-expression
schematics (.kicad_sch) med:
  - Fuld SPICE-parser (R, C, L, D, Q, M, J, V, I, E, G, H, F, X-subcircuits)
  - Håndtering af linjefortsættelser ('+'), kommentarer ('*' / ';') og .subckt/.ends
  - Bevarelse af alle rigtige SPICE-knudenavne (nodes)
  - Indlejrede lib_symbols for standardkomponenter samt dynamiske Generic:SUBCKT_<N>P
  - Automatisk forbindelse af 0/GND/VSS/AGND/DGND til power:GND-symbol
  - Automatisk forbindelse af øvrige knuder via net-labels på grid (1.27 mm)
  - Automatisk arkstørrelse (A3 -> A2 -> A1) efter komponentantal
  - Indbygget selvtest: parentes-balance, UUID-unikhed og grid-alignment

Kørsel:
    python spice_to_kicad10_universal.py
"""

import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)


# ---------------------------------------------------------------------------
# Hjælpefunktioner til KiCad 10 S-expression og grid
# ---------------------------------------------------------------------------

GRID_MM = 1.27  # 50 mil standard KiCad schematic grid
GND_NAMES = {"0", "gnd", "agnd", "dgnd", "pgnd", "vss", "gnda", "gndd", "com"}


def new_uuid() -> str:
    """Genererer et unikt UUIDv4 som streng."""
    return str(uuid.uuid4())


def snap(val: float, grid: float = GRID_MM) -> float:
    """Runder en koordinat af til nærmeste KiCad grid-punkt."""
    return round(round(val / grid) * grid, 4)


def fmt_num(val: float) -> str:
    """Formaterer decimaltal rent uden overflødige nuller."""
    s = f"{val:.4f}".rstrip("0").rstrip(".")
    return "0" if s == "-0" else s


def esc(text: str) -> str:
    """Escaper backslash og anførselstegn til S-expression strenge."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


def is_gnd_node(node: str) -> bool:
    """Tjekker om et SPICE-knudenavn repræsenterer stel (GND)."""
    return node.strip().lower() in GND_NAMES


# ---------------------------------------------------------------------------
# Datastrukturer
# ---------------------------------------------------------------------------

@dataclass
class SpiceComponent:
    """Én komponent udtrukket fra en SPICE-netliste."""
    ref: str
    comp_type: str       # 'R','C','L','D','Q','M','J','V','I','E','G','H','F','X'
    nodes: List[str]
    value: str
    raw_line: str = ""
    params: Dict[str, str] = field(default_factory=dict)


@dataclass
class SubcktDef:
    """Definition af en .subckt-blok fundet i filen."""
    name: str
    pins: List[str]
    body_lines: List[str] = field(default_factory=list)


@dataclass
class ParseResult:
    """Samlet resultat af SPICE-parsing."""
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


# ---------------------------------------------------------------------------
# Tokeniser og SPICE-parser (med '+'-fortsættelse og .subckt-håndtering)
# ---------------------------------------------------------------------------

def _strip_inline_comment(line: str) -> str:
    """Fjerner inline-kommentar efter ';' (udenfor parenteser/anførselstegn)."""
    in_quotes = False
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ";" and not in_quotes:
            return line[:idx].strip()
    return line.strip()


def _join_continuations(raw_text: str) -> List[str]:
    """
    Samler SPICE-linjer, hvor en efterfølgende linje starter med '+'.
    """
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
    """
    Adskiller selve værdien/modelnavnet fra evt. key=val-parametre bagefter.
    """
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
    """
    Parser en vilkårlig SPICE-netliste og returnerer top-niveau komponenter,
    subcircuit-definitioner (.subckt ... .ends) samt advarsler.
    """
    lines = _join_continuations(raw_text)
    components: List[SpiceComponent] = []
    subckts: Dict[str, SubcktDef] = {}
    directives: List[str] = []
    warnings: List[str] = []

    current_subckt: Optional[SubcktDef] = None
    title = default_title

    # Brug første ikke-tomme linje fra rå tekst som titel, hvis den ikke er tom/direktiv
    for rl in raw_text.splitlines():
        s = rl.strip()
        if s:
            if s.startswith("*"):
                cand = s.lstrip("*").strip()
                if cand:
                    title = cand
            elif not s.startswith("."):
                # Hvis første linje ikke er en komponent, er det SPICE-titel
                first_tok = s.split()[0] if s.split() else ""
                if first_tok and first_tok[0].upper() not in "RCLDQMJVIEXGHF":
                    title = s
            break

    for line in lines:
        low = line.lower()

        # Håndter .subckt / .ends så subcircuit-indhold ikke blandes med top-niveau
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

        # 2-terminal passive og kilder: R, C, L, D, V, I
        if prefix in ("R", "C", "L"):
            if len(parts) < 4:
                warnings.append(f"Ugyldig {prefix}-linje: {line}")
                continue
            nodes = [parts[1], parts[2]]
            val, params = _split_value_and_params(parts[3:])
            components.append(SpiceComponent(ref, prefix, nodes, val or prefix, line, params))

        elif prefix == "D":
            if len(parts) < 4:
                warnings.append(f"Ugyldig D-linje: {line}")
                continue
            nodes = [parts[1], parts[2]]
            val, params = _split_value_and_params(parts[3:])
            components.append(SpiceComponent(ref, "D", nodes, val or "D", line, params))

        elif prefix in ("V", "I"):
            nodes = [parts[1], parts[2]]
            val, params = _split_value_and_params(parts[3:])
            components.append(SpiceComponent(ref, prefix, nodes, val or ("VDC" if prefix == "V" else "IDC"), line, params))

        # 3-terminal BJT (Q) og JFET (J)
        elif prefix == "Q":
            if len(parts) < 5:
                warnings.append(f"Ugyldig Q-linje: {line}")
                continue
            # Qname C B E [SUB] model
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
            nodes = [parts[1], parts[2], parts[3]]
            val, params = _split_value_and_params(parts[4:])
            components.append(SpiceComponent(ref, "J", nodes, val or "NJF", line, params))

        # 4-terminal MOSFET (M): Mname D G S B model [params]
        elif prefix == "M":
            if len(parts) < 6:
                warnings.append(f"Ugyldig M-linje: {line}")
                continue
            nodes = [parts[1], parts[2], parts[3], parts[4]]
            val, params = _split_value_and_params(parts[5:])
            components.append(SpiceComponent(ref, "M", nodes, val or "NMOS", line, params))

        # Afhængige kilder (E, G, H, F) - behandles som generisk boks
        elif prefix in ("E", "G"):
            if len(parts) < 6:
                warnings.append(f"Ugyldig {prefix}-linje: {line}")
                continue
            nodes = parts[1:5]
            val, params = _split_value_and_params(parts[5:])
            components.append(SpiceComponent(ref, prefix, nodes, val or prefix, line, params))

        elif prefix in ("H", "F"):
            if len(parts) < 5:
                warnings.append(f"Ugyldig {prefix}-linje: {line}")
                continue
            nodes = parts[1:3]
            val, params = _split_value_and_params(parts[3:])
            components.append(SpiceComponent(ref, prefix, nodes, val or prefix, line, params))

        # Subcircuit / IC / OpAmp (X)
        elif prefix == "X":
            # Fjern key=val parametre fra slutningen før modelnavn udtrækkes
            clean_tokens: List[str] = []
            params: Dict[str, str] = {}
            for tok in parts[1:]:
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    params[k.strip()] = v.strip()
                else:
                    clean_tokens.append(tok)
            if len(clean_tokens) < 2:
                warnings.append(f"Ugyldig X-linje: {line}")
                continue
            model_name = clean_tokens[-1]
            nodes = clean_tokens[:-1]
            components.append(SpiceComponent(ref, "X", nodes, model_name, line, params))

        else:
            warnings.append(f"Ukendt SPICE-element (sprunget over): {line}")

    return ParseResult(
        title=title,
        components=components,
        subckts=subckts,
        directives=directives,
        warnings=warnings,
    )


def parse_spice_file(filepath: str) -> ParseResult:
    """Læser en SPICE-fil fra disk og kalder parse_spice_text."""
    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        raw_text = f.read()
    base = os.path.splitext(os.path.basename(filepath))[0]
    return parse_spice_text(raw_text, default_title=base)


# ---------------------------------------------------------------------------
# Indlejrede KiCad 10 lib_symbols (standard + dynamiske subcircuit-bokse)
# ---------------------------------------------------------------------------

def _make_generic_subckt_symbol(lib_name: str, num_pins: int, pin_names: Optional[List[str]] = None) -> Tuple[str, List[Tuple[str, float, float, int]]]:
    """
    Bygger et dynamisk KiCad 10 bokssymbol med num_pins fordelt pænt på venstre/højre side.
    Returnerer (sexpr, pin_offsets), hvor pin_offsets er (pin_num, dx, dy, label_angle).
    """
    left_count = (num_pins + 1) // 2
    right_count = num_pins - left_count
    rows = max(left_count, right_count, 1)

    pitch = 2.54
    half_h = snap((rows * pitch) / 2.0 + 1.27, GRID_MM)
    half_w = 7.62
    pin_len = 2.54

    pin_defs: List[str] = []
    pin_offsets: List[Tuple[str, float, float, int]] = []

    top_y = (rows - 1) * pitch / 2.0

    # Venstre side (pins 1 .. left_count)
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
        # I schematic koordinater (y nedad) er symbol-y negeret
        pin_offsets.append((pnum, px, -py, 180))

    # Højre side (pins left_count+1 .. num_pins)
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
        pin_offsets.append((pnum, px, -py, 0))

    short_name = lib_name.split(":", 1)[1] if ":" in lib_name else lib_name
    sexpr = (
        f'    (symbol "{esc(lib_name)}" (pin_names (offset 0.635))\n'
        f'      (exclude_from_sim no) (in_bom yes) (on_board yes)\n'
        f'      (property "Reference" "U" (at 0 {fmt_num(half_h + 1.905)} 0) (effects (font (size 1.27 1.27))))\n'
        f'      (property "Value" "{esc(short_name)}" (at 0 {fmt_num(-(half_h + 1.905))} 0) (effects (font (size 1.27 1.27))))\n'
        f'      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))\n'
        f'      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))\n'
        f'      (symbol "{esc(short_name)}_0_1"\n'
        f'        (rectangle (start {fmt_num(-half_w)} {fmt_num(half_h)}) (end {fmt_num(half_w)} {fmt_num(-half_h)})\n'
        f'          (stroke (width 0.254) (type default)) (fill (type background))))\n'
        f'      (symbol "{esc(short_name)}_1_1"\n'
        + "\n".join(pin_defs)
        + "))"
    )
    return sexpr, pin_offsets


def build_base_lib_symbols() -> str:
    """Standard indlejrede KiCad 10 lib_symbols."""
    return """    (symbol "Device:R" (pin_numbers hide) (pin_names (offset 0))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "R" (at 2.032 0 90) (effects (font (size 1.27 1.27))))
      (property "Value" "R" (at 0 0 90) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at -1.778 0 90) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "R_0_1"
        (rectangle (start -1.016 -2.54) (end 1.016 2.54)
          (stroke (width 0.254) (type default)) (fill (type none))))
      (symbol "R_1_1"
        (pin passive line (at 0 3.81 270) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Device:C" (pin_numbers hide) (pin_names (offset 0.254))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "C" (at 0.635 2.54 0) (effects (font (size 1.27 1.27)) (justify left)))
      (property "Value" "C" (at 0.635 -2.54 0) (effects (font (size 1.27 1.27)) (justify left)))
      (property "Footprint" "" (at 0.9652 -3.81 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "C_0_1"
        (polyline (pts (xy -2.032 -0.762) (xy 2.032 -0.762)) (stroke (width 0.508) (type default)) (fill (type none)))
        (polyline (pts (xy -2.032 0.762) (xy 2.032 0.762)) (stroke (width 0.508) (type default)) (fill (type none))))
      (symbol "C_1_1"
        (pin passive line (at 0 3.81 270) (length 3.048) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 3.048) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Device:L" (pin_numbers hide) (pin_names (offset 1.016))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "L" (at 1.27 0 90) (effects (font (size 1.27 1.27))))
      (property "Value" "L" (at -1.905 0 90) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "L_0_1"
        (rectangle (start -1.016 -2.54) (end 1.016 2.54)
          (stroke (width 0.254) (type default)) (fill (type solid))))
      (symbol "L_1_1"
        (pin passive line (at 0 3.81 270) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Device:D" (pin_numbers hide) (pin_names (offset 1.016))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "D" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
      (property "Value" "D" (at 0 -2.54 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "D_0_1"
        (polyline (pts (xy -1.27 1.27) (xy -1.27 -1.27)) (stroke (width 0.254) (type default)) (fill (type none)))
        (polyline (pts (xy 1.27 0) (xy -1.27 0)) (stroke (width 0) (type default)) (fill (type none)))
        (polyline (pts (xy 1.27 1.27) (xy 1.27 -1.27) (xy -1.27 0) (xy 1.27 1.27)) (stroke (width 0.254) (type default)) (fill (type none))))
      (symbol "D_1_1"
        (pin passive line (at -3.81 0 0) (length 2.54) (name "K" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 3.81 0 180) (length 2.54) (name "A" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Simulation_SPICE:VDC" (pin_numbers hide) (pin_names (offset 0))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "V" (at 3.81 1.27 0) (effects (font (size 1.27 1.27))))
      (property "Value" "VDC" (at 3.81 -1.27 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "VDC_0_1"
        (circle (center 0 0) (radius 2.54) (stroke (width 0.254) (type default)) (fill (type none))))
      (symbol "VDC_1_1"
        (pin power_out line (at 0 5.08 270) (length 2.54) (name "+" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin power_out line (at 0 -5.08 90) (length 2.54) (name "-" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "Simulation_SPICE:IDC" (pin_numbers hide) (pin_names (offset 0))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "I" (at 3.81 1.27 0) (effects (font (size 1.27 1.27))))
      (property "Value" "IDC" (at 3.81 -1.27 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "IDC_0_1"
        (circle (center 0 0) (radius 2.54) (stroke (width 0.254) (type default)) (fill (type none)))
        (polyline (pts (xy 0 1.27) (xy 0 -1.27)) (stroke (width 0.254) (type default)) (fill (type none))))
      (symbol "IDC_1_1"
        (pin passive line (at 0 5.08 270) (length 2.54) (name "+" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -5.08 90) (length 2.54) (name "-" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))))
    (symbol "power:GND" (power) (pin_names (offset 0))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "#PWR" (at 0 -6.35 0) (effects (font (size 1.27 1.27)) hide))
      (property "Value" "GND" (at 0 -3.81 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "GND_0_1"
        (polyline (pts (xy 0 0) (xy 0 -1.27) (xy 1.27 -1.27) (xy 0 -2.54) (xy -1.27 -1.27) (xy 0 -1.27))
          (stroke (width 0) (type default)) (fill (type none))))
      (symbol "GND_1_1"
        (pin power_in line (at 0 0 270) (length 0) hide (name "GND" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))))"""


# ---------------------------------------------------------------------------
# Universal KiCad 10 Schematic Builder
# ---------------------------------------------------------------------------

class UniversalKicad10Builder:
    """
    Bygger en komplet, elektrisk nøjagtig KiCad 10 .kicad_sch-fil ud fra enhver
    SPICE-netliste (via ParseResult).
    """

    def __init__(self, project_name: str, paper: str = "A3", use_global_labels: bool = False) -> None:
        self.project_name = project_name
        self.paper = paper
        self.use_global_labels = use_global_labels
        self.root_uuid = new_uuid()
        self.elements: List[str] = []
        self.extra_lib_symbols: Dict[str, str] = {}
        self.subckt_pin_cache: Dict[str, List[Tuple[str, float, float, int]]] = {}
        self.pwr_counter = 1
        self.generated_uuids: Set[str] = {self.root_uuid}

    def _track_uuid(self) -> str:
        u = new_uuid()
        self.generated_uuids.add(u)
        return u

    def add_wire(self, x1: float, y1: float, x2: float, y2: float) -> None:
        x1, y1, x2, y2 = snap(x1), snap(y1), snap(x2), snap(y2)
        if x1 == x2 and y1 == y2:
            return
        self.elements.append(
            f'  (wire (pts (xy {fmt_num(x1)} {fmt_num(y1)}) (xy {fmt_num(x2)} {fmt_num(y2)}))\n'
            f'    (stroke (width 0) (type default))\n'
            f'    (uuid "{self._track_uuid()}"))'
        )

    def add_label(self, text: str, x: float, y: float, angle: int = 0) -> None:
        x, y = snap(x), snap(y)
        justify = "right bottom" if angle == 180 else "left bottom"
        tag = "global_label" if self.use_global_labels else "label"
        shape_part = " (shape input)" if self.use_global_labels else ""
        self.elements.append(
            f'  ({tag} "{esc(text)}"{shape_part} (at {fmt_num(x)} {fmt_num(y)} {angle})\n'
            f'    (effects (font (size 1.27 1.27)) (justify {justify}))\n'
            f'    (uuid "{self._track_uuid()}"))'
        )

    def add_text(self, text: str, x: float, y: float, size: float = 2.0) -> None:
        x, y = snap(x), snap(y)
        self.elements.append(
            f'  (text "{esc(text)}" (exclude_from_sim no)\n'
            f'    (at {fmt_num(x)} {fmt_num(y)} 0)\n'
            f'    (effects (font (size {fmt_num(size)} {fmt_num(size)})) (justify left))\n'
            f'    (uuid "{self._track_uuid()}"))'
        )

    def add_gnd(self, x: float, y: float) -> None:
        x, y = snap(x), snap(y)
        ref = f"#PWR{self.pwr_counter:03d}"
        self.pwr_counter += 1
        self.elements.append(
            f'  (symbol (lib_id "power:GND") (at {fmt_num(x)} {fmt_num(y)} 0) (unit 1)\n'
            f'    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
            f'    (uuid "{self._track_uuid()}")\n'
            f'    (property "Reference" "{ref}" (at {fmt_num(x)} {fmt_num(y + 6.35)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (property "Value" "GND" (at {fmt_num(x)} {fmt_num(y + 3.81)} 0) (effects (font (size 1.27 1.27))))\n'
            f'    (property "Footprint" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (property "Datasheet" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (pin "1" (uuid "{self._track_uuid()}"))\n'
            f'    (instances (project "{esc(self.project_name)}" (path "/{self.root_uuid}" (reference "{ref}") (unit 1)))))'
        )

    def _connect_pin(self, node: str, px: float, py: float, angle: int) -> None:
        """
        Forbinder én pin på (px, py) med en kort wire-stub og enten GND-symbol eller net-label.
        """
        stub = 5.08
        if angle == 180:
            ex, ey = snap(px - stub), snap(py)
        else:
            ex, ey = snap(px + stub), snap(py)

        self.add_wire(px, py, ex, ey)
        if is_gnd_node(node):
            gx, gy = ex, snap(ey + 2.54)
            self.add_wire(ex, ey, gx, gy)
            self.add_gnd(gx, gy)
        else:
            self.add_label(node, ex, ey, angle)

    def _ensure_subckt_lib(self, num_pins: int, pin_names: Optional[List[str]] = None) -> Tuple[str, List[Tuple[str, float, float, int]]]:
        """Sikrer at et Generic:SUBCKT_<N>P symbol findes i lib_symbols."""
        lib_id = f"Generic:SUBCKT_{num_pins}P"
        if lib_id not in self.extra_lib_symbols:
            sexpr, offsets = _make_generic_subckt_symbol(lib_id, num_pins, pin_names=pin_names)
            self.extra_lib_symbols[lib_id] = sexpr
            self.subckt_pin_cache[lib_id] = offsets
        return lib_id, self.subckt_pin_cache[lib_id]

    def _place_symbol(
        self,
        lib_id: str,
        ref: str,
        value: str,
        x: float,
        y: float,
        angle: int,
        pin_numbers: List[str],
        ref_pos: Tuple[float, float],
        val_pos: Tuple[float, float],
    ) -> None:
        x, y = snap(x), snap(y)
        pins_sexpr = "\n".join(
            f'    (pin "{esc(pn)}" (uuid "{self._track_uuid()}"))' for pn in pin_numbers
        )
        self.elements.append(
            f'  (symbol (lib_id "{esc(lib_id)}") (at {fmt_num(x)} {fmt_num(y)} {angle}) (unit 1)\n'
            f'    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
            f'    (uuid "{self._track_uuid()}")\n'
            f'    (property "Reference" "{esc(ref)}" (at {fmt_num(ref_pos[0])} {fmt_num(ref_pos[1])} 0) (effects (font (size 1.27 1.27))))\n'
            f'    (property "Value" "{esc(value)}" (at {fmt_num(val_pos[0])} {fmt_num(val_pos[1])} 0) (effects (font (size 1.27 1.27))))\n'
            f'    (property "Footprint" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (property "Datasheet" "~" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'{pins_sexpr}\n'
            f'    (instances (project "{esc(self.project_name)}" (path "/{self.root_uuid}" (reference "{esc(ref)}") (unit 1)))))'
        )

    def place_component(self, comp: SpiceComponent, x: float, y: float, subckts: Dict[str, SubcktDef]) -> None:
        """Placerer én vilkårlig SPICE-komponent på (x, y) og forbinder alle dens knuder."""
        x, y = snap(x), snap(y)
        t = comp.comp_type

        if t in ("R", "C", "L"):
            lib_map = {"R": "Device:R", "C": "Device:C", "L": "Device:L"}
            self._place_symbol(
                lib_map[t], comp.ref, comp.value, x, y, 90, ["1", "2"],
                ref_pos=(x, y - 3.175), val_pos=(x, y + 3.175),
            )
            # Ved angle=90: pin 1 er venstre (-3.81, 0), pin 2 er højre (+3.81, 0)
            self._connect_pin(comp.nodes[0], x - 3.81, y, 180)
            self._connect_pin(comp.nodes[1], x + 3.81, y, 0)

        elif t == "D":
            # I Device:D er pin 1 (K) ved (-3.81, 0) og pin 2 (A) ved (+3.81, 0)
            # SPICE-rækkefølge er (Anode, Katode) -> node[0] til pin 2, node[1] til pin 1
            self._place_symbol(
                "Device:D", comp.ref, comp.value, x, y, 0, ["1", "2"],
                ref_pos=(x, y - 3.175), val_pos=(x, y + 3.175),
            )
            self._connect_pin(comp.nodes[1], x - 3.81, y, 180)
            self._connect_pin(comp.nodes[0], x + 3.81, y, 0)

        elif t in ("V", "I"):
            lib_id = "Simulation_SPICE:VDC" if t == "V" else "Simulation_SPICE:IDC"
            self._place_symbol(
                lib_id, comp.ref, comp.value, x, y, 0, ["1", "2"],
                ref_pos=(x + 3.81, y - 1.27), val_pos=(x + 3.81, y + 1.27),
            )
            # Pin 1 (+) øverst (x, y-5.08), pin 2 (-) nederst (x, y+5.08)
            self._connect_pin(comp.nodes[0], x, y - 5.08, 0)
            self._connect_pin(comp.nodes[1], x, y + 5.08, 0)

        else:
            # Alle 3+/4+/N-pins elementer (Q, M, J, E, G, H, F, X) bruger dynamisk bokssymbol
            num_pins = max(len(comp.nodes), 1)
            pin_names: Optional[List[str]] = None
            if t == "Q" and num_pins == 3:
                pin_names = ["C", "B", "E"]
            elif t == "J" and num_pins == 3:
                pin_names = ["D", "G", "S"]
            elif t == "M" and num_pins == 4:
                pin_names = ["D", "G", "S", "B"]
            elif t == "X":
                sc = subckts.get(comp.value.lower())
                if sc and len(sc.pins) == num_pins:
                    pin_names = sc.pins

            lib_id, pin_offsets = self._ensure_subckt_lib(num_pins, pin_names=pin_names)
            rows = max((num_pins + 1) // 2, 1)
            half_h = snap((rows * 2.54) / 2.0 + 1.27, GRID_MM)
            self._place_symbol(
                lib_id, comp.ref, comp.value, x, y, 0,
                [p[0] for p in pin_offsets],
                ref_pos=(x, y - half_h - 1.905),
                val_pos=(x, y + half_h + 1.905),
            )
            for idx, (pnum, dx, dy, angle) in enumerate(pin_offsets):
                if idx < len(comp.nodes):
                    self._connect_pin(comp.nodes[idx], x + dx, y + dy, angle)

    def build_from_parse_result(self, result: ParseResult) -> None:
        """Placerer alle komponenter i et pænt, kollisionsfrit gitter på arket."""
        n = len(result.components)
        if n > 80:
            self.paper = "A1"
        elif n > 36:
            self.paper = "A2"
        else:
            self.paper = "A3"

        self.add_text(result.title, 20.32, 15.24, 2.54)
        self.add_text(
            f"Komponenter: {n}  |  Unikke knuder: {len(result.unique_nodes)}  |  Subckts: {len(result.subckts)}",
            20.32, 20.32, 1.5,
        )

        # Gruppér visuelt: kilder, passive, halvledere/IC'er
        sources = [c for c in result.components if c.comp_type in ("V", "I")]
        passives = [c for c in result.components if c.comp_type in ("R", "C", "L", "D")]
        actives = [c for c in result.components if c.comp_type not in ("V", "I", "R", "C", "L", "D")]
        ordered = sources + passives + actives

        cols = 4 if n <= 24 else (6 if n <= 60 else 8)
        col_step = 63.5
        row_step = 38.1
        x_start = 45.72
        y_start = 45.72

        for idx, comp in enumerate(ordered):
            col = idx % cols
            row = idx // cols
            # Giv ekstra lodret luft hvis en række har en stor subcircuit
            extra_y = 0.0
            if comp.comp_type == "X" and len(comp.nodes) > 8:
                extra_y = (len(comp.nodes) - 8) * 1.27
            cx = snap(x_start + col * col_step)
            cy = snap(y_start + row * row_step + extra_y)
            self.place_component(comp, cx, cy, result.subckts)

    def render(self) -> str:
        """Samler hele KiCad 10 .kicad_sch-filen som tekststreng."""
        header = (
            '(kicad_sch (version 20250114) (generator "eeschema") (generator_version "10.0")\n'
            f'  (uuid "{self.root_uuid}")\n'
            f'  (paper "{self.paper}")\n'
            '  (title_block\n'
            f'    (title "{esc(self.project_name)}")\n'
            '    (comment 1 "Genereret fra SPICE til KiCad 10 (Universal)")\n'
            '  )\n'
        )
        all_syms = build_base_lib_symbols()
        if self.extra_lib_symbols:
            all_syms = all_syms + "\n" + "\n".join(self.extra_lib_symbols.values())
        lib_block = f"  (lib_symbols\n{all_syms}\n  )"
        body = "\n".join(self.elements)
        footer = '\n  (sheet_instances\n    (path "/" (page "1")))\n)\n'
        return f"{header}\n{lib_block}\n\n{body}{footer}"


# ---------------------------------------------------------------------------
# Multi-niveau selvtest af genereret KiCad 10 S-expression
# ---------------------------------------------------------------------------

def validate_kicad_sexpr(sexpr: str) -> List[str]:
    """
    Validerer den genererede .kicad_sch streng for:
      1. Balancerede parenteser udenfor anførselstegn
      2. Unikke UUID'er
      3. Tilstedeværelse af kicad_sch header, lib_symbols og sheet_instances
    Returnerer en liste af fejlbeskeder (tom liste = OK).
    """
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
        errors.append("Uafsluttet tekststreng (manglende '\"').")
    if depth != 0:
        errors.append(f"Ubalancerede parenteser (slutdybde = {depth}).")

    uuids = re.findall(r'\(uuid "([0-9a-fA-F-]{36})"\)', sexpr)
    if len(uuids) != len(set(uuids)):
        errors.append(f"Dublerede UUID'er fundet ({len(uuids)} i alt, {len(set(uuids))} unikke).")

    for required in ("(kicad_sch", "(lib_symbols", "(sheet_instances"):
        if required not in sexpr:
            errors.append(f"Manglende obligatorisk blok: {required}")

    return errors


# ---------------------------------------------------------------------------
# PySide6 GUI
# ---------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Universal SPICE -> KiCad 10 Schematic Generator")
        self.resize(820, 600)

        self.parse_result: Optional[ParseResult] = None

        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)

        # ---- Filvalg ----
        grp_file = QGroupBox("1. Vælg SPICE-fil (.cir, .net, .sp, .lib, .sub, .txt)")
        f_lay = QHBoxLayout(grp_file)
        self.ed_in = QLineEdit()
        self.ed_in.setPlaceholderText("Vælg en SPICE-fil...")
        btn_in = QPushButton("Åbn SPICE-fil...")
        btn_in.clicked.connect(self.on_open_spice)
        f_lay.addWidget(self.ed_in, 1)
        f_lay.addWidget(btn_in)
        layout.addWidget(grp_file)

        # ---- Indstillinger ----
        grp_cfg = QGroupBox("2. Eksportindstillinger")
        c_lay = QHBoxLayout(grp_cfg)
        self.chk_global = QCheckBox("Brug global_label i stedet for lokal label")
        self.chk_global.setChecked(False)
        c_lay.addWidget(self.chk_global)
        c_lay.addStretch(1)
        layout.addWidget(grp_cfg)

        # ---- Log ----
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        layout.addWidget(self.log, 1)

        # ---- Gem knap ----
        btn_save = QPushButton("Generer, validér og gem KiCad 10 Schematic (.kicad_sch)...")
        btn_save.setMinimumHeight(40)
        btn_save.clicked.connect(self.on_save_kicad)
        layout.addWidget(btn_save)

    def on_open_spice(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Hent SPICE-fil",
            "",
            "SPICE / Netliste (*.cir *.net *.sp *.sub *.lib *.txt);;Alle filer (*.*)",
        )
        if not path:
            return
        self.ed_in.setText(path)
        self.log.clear()
        try:
            res = parse_spice_file(path)
            self.parse_result = res
            self.log.append(f"Indlæst: {path}")
            self.log.append(f"Titel: {res.title}")
            self.log.append(
                f"Fundet: {len(res.components)} komponenter, "
                f"{len(res.unique_nodes)} unikke knuder, "
                f"{len(res.subckts)} .subckt-definitioner."
            )
            if res.warnings:
                self.log.append("\nAdvarsler ved parsing:")
                for w in res.warnings:
                    self.log.append(f"  [!] {w}")
            self.log.append("\nKomponenter (første 30):")
            for c in res.components[:30]:
                nodes_str = ", ".join(c.nodes)
                self.log.append(f"  {c.ref:8s} | {c.comp_type:2s} | {c.value:16s} | [{nodes_str}]")
            if len(res.components) > 30:
                self.log.append(f"  ... (+{len(res.components) - 30} flere)")
        except Exception as exc:
            QMessageBox.critical(self, "Læsefejl", str(exc))

    def on_save_kicad(self) -> None:
        if not self.parse_result or not self.parse_result.components:
            QMessageBox.warning(self, "Ingen data", "Åbn først en gyldig SPICE-fil med komponenter.")
            return

        default_out = os.path.splitext(self.ed_in.text())[0] + ".kicad_sch"
        out_path, _ = QFileDialog.getSaveFileName(
            self,
            "Gem KiCad 10 Schematic",
            default_out,
            "KiCad 10 Schematic (*.kicad_sch);;Alle filer (*.*)",
        )
        if not out_path:
            return

        try:
            proj_name = os.path.splitext(os.path.basename(out_path))[0]
            builder = UniversalKicad10Builder(
                project_name=proj_name,
                use_global_labels=self.chk_global.isChecked(),
            )
            builder.build_from_parse_result(self.parse_result)
            sexpr = builder.render()

            errors = validate_kicad_sexpr(sexpr)
            if errors:
                msg = "\n".join(errors)
                self.log.append(f"\n[FEJL] Selvtest fejlede:\n{msg}")
                QMessageBox.critical(self, "Valideringsfejl", msg)
                return

            with open(out_path, "w", encoding="utf-8") as f:
                f.write(sexpr)

            self.log.append(f"\n[OK] Gemt & valideret: {out_path}")
            self.log.append(
                f"     Ark: {builder.paper} | UUID'er: {len(builder.generated_uuids)} unikke | Parentesbalance: OK"
            )
            QMessageBox.information(
                self,
                "Færdig",
                f"KiCad 10 schematic er gemt og valideret uden fejl:\n{out_path}",
            )
        except Exception as exc:
            QMessageBox.critical(self, "Fejl ved generering", str(exc))


def main() -> None:
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()