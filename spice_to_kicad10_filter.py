#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SPICE (.cir) -> KiCad 10 Schematic Generator (1. til 10. orden)
----------------------------------------------------------------
Understøttede topologier:
  - Sallen-Key Low-Pass  (SK_LP)   1. - 10. orden
  - Sallen-Key High-Pass (SK_HP)   1. - 10. orden
  - Multiple Feedback LP (MFB_LP)  1. - 10. orden
  - Multiple Feedback HP (MFB_HP)  1. - 10. orden
  - Multiple Feedback BP (MFB_BP)  2. - 10. orden (lige orden, 1-5 trin)

Genererer ægte KiCad 10 S-expression (.kicad_sch) med rigtige wires,
junction-prikker, indlejrede lib_symbols og pænt ingeniør-layout i rækker.
"""

import os                                               # Håndtering af filstier og filnavne
import sys                                              # Systemargumenter og afslutningskode
import uuid                                             # Generering af unikke UUIDv4-strenge til KiCad
from dataclasses import dataclass, field                # Dataklasser til komponent- og trin-data
from typing import Dict, List, Tuple                    # Typetipning

from PySide6.QtCore import Qt                           # Qt-konstanter
from PySide6.QtWidgets import (                         # PySide6 GUI-elementer
    QApplication,
    QComboBox,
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
# Hjælpefunktioner til KiCad 10 S-expression formatering
# ---------------------------------------------------------------------------

def new_uuid() -> str:
    """Returnerer et unikt UUIDv4 som streng."""
    return str(uuid.uuid4())                            # KiCad kræver unikke UUID'er på alle objekter


def snap(val: float, grid: float = 1.27) -> float:
    """Runder en koordinat af til nærmeste KiCad grid-punkt (1.27 mm = 50 mil)."""
    return round(round(val / grid) * grid, 4)           # Sikrer at alle pins og wires rammer grid præcist


def fmt_num(val: float) -> str:
    """Formaterer decimaltal uden unødige nuller."""
    s = f"{val:.4f}".rstrip("0").rstrip(".")            # Fjern efterfølgende nuller og evt. punktum
    return s if s != "-0" else "0"                      # Undgå negativt nul


def esc(text: str) -> str:
    """Escaper anførselstegn og backslashes til KiCad S-expression strenge."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


# ---------------------------------------------------------------------------
# Datastrukturer
# ---------------------------------------------------------------------------

@dataclass
class SpiceComponent:
    """Én komponent udtrukket fra en SPICE .cir-fil."""
    ref: str                                            # Reference fx R1, C2, XU1
    comp_type: str                                      # 'R', 'C' eller 'OPAMP'
    nodes: List[str]                                    # Forbundne knudenavne i SPICE
    value: str                                          # Komponentværdi fx 10k, 100n, TL072


@dataclass
class FilterStage:
    """Beskriver ét enkelt trin (1. orden eller 2. orden) i kaskaden."""
    stage_index: int                                    # 1-baseret trinnummer
    stage_type: str                                     # 'RC_LP', 'RC_HP', 'SK_LP', 'SK_HP', 'MFB_LP', 'MFB_HP', 'MFB_BP'
    opamp_ref: str = "U1"                               # Opamp reference hvis 2. ordens trin
    opamp_value: str = "TL071"                          # Opamp modelnavn
    values: Dict[str, str] = field(default_factory=dict)  # Rolle -> værdi (fx 'R1': '10k')
    refs: Dict[str, str] = field(default_factory=dict)    # Rolle -> ref (fx 'R1': 'R1')


# ---------------------------------------------------------------------------
# SPICE .cir parser
# ---------------------------------------------------------------------------

def parse_cir_file(filepath: str) -> Tuple[List[SpiceComponent], str]:
    """
    Læser en SPICE-fil (.cir, .net, .sp, .txt, .lib, .sub, .asc, .qsch)
    og udtrækker R-, C- og opamp (X)-elementer i rækkefølge.
    """
    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        raw_text = f.read()                             # Indlæs hele filen med fejl-tolerant encoding

    components: List[SpiceComponent] = []               # Liste til fundne komponenter
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()                         # Fjern whitespace omkring linjen
        if not line or line.startswith("*") or line.startswith(".") or line.startswith(";"):
            continue                                    # Spring kommentarer og SPICE-directives over

        if ";" in line:
            line = line.split(";", 1)[0].strip()        # Fjern inline-kommentar efter semikolon

        parts = line.split()                            # Split elementlinjen på mellemrum
        if len(parts) < 4:
            continue                                    # Gyldig R/C/X-linje kræver mindst 4 tokens

        ref = parts[0]                                  # Første token er reference
        prefix = ref[0].upper()                         # Type afgøres af første bogstav

        if prefix == "R":
            components.append(SpiceComponent(ref, "R", [parts[1], parts[2]], parts[3]))
        elif prefix == "C":
            components.append(SpiceComponent(ref, "C", [parts[1], parts[2]], parts[3]))
        elif prefix == "X":
            value = parts[-1]                           # Sidste token i X-linje er modelnavn
            nodes = parts[1:-1]                         # Alt imellem ref og modelnavn er knuder
            components.append(SpiceComponent(ref, "OPAMP", nodes, value))

    return components, raw_text


def detect_topology_and_order(
    components: List[SpiceComponent],
    raw_text: str,
    forced_topo: str = "AUTO",
    forced_order: int = 0,
) -> Tuple[str, int, str]:
    """
    Estimerer filtertopologi og filterorden (1..10) ud fra filindhold og antal komponenter.
    Returnerer (topology, order, diagnose_note).
    """
    resistors = [c for c in components if c.comp_type == "R"]
    capacitors = [c for c in components if c.comp_type == "C"]
    opamps = [c for c in components if c.comp_type == "OPAMP"]
    lower = raw_text.lower()

    # Bestem topologi
    if forced_topo != "AUTO":
        topo = forced_topo
    else:
        has_sk = "sallen" in lower or "sk_" in lower or "sk-" in lower
        has_mfb = "mfb" in lower or "multiple" in lower or "rauch" in lower
        has_bp = "bp" in lower or "bandpass" in lower or "band-pass" in lower or "båndpas" in lower
        has_hp = "hp" in lower or "highpass" in lower or "high-pass" in lower or "højpas" in lower

        if has_mfb and has_bp:
            topo = "MFB_BP"
        elif has_mfb and has_hp:
            topo = "MFB_HP"
        elif has_mfb:
            topo = "MFB_LP"
        elif has_sk and has_hp:
            topo = "SK_HP"
        elif has_sk:
            topo = "SK_LP"
        elif len(opamps) > 0 and len(resistors) >= 3 * len(opamps):
            topo = "MFB_BP" if has_bp else "MFB_LP"
        elif len(opamps) > 0 and len(capacitors) >= 3 * len(opamps):
            topo = "MFB_HP"
        elif has_hp:
            topo = "SK_HP"
        else:
            topo = "SK_LP"

    # Bestem orden (1..10)
    if forced_order > 0:
        order = forced_order
    else:
        # Hvis der findes opamps, giver hver opamp et 2. ordens trin
        if len(opamps) > 0:
            base_order = len(opamps) * 2
            # Tjek om der er et ekstra RC-trin (ulige orden)
            if topo in ("SK_LP", "SK_HP"):
                extra = (len(resistors) == len(opamps) * 2 + 1) and (len(capacitors) == len(opamps) * 2 + 1)
                order = base_order + 1 if extra else base_order
            elif topo == "MFB_LP":
                extra = (len(resistors) == len(opamps) * 3 + 1) and (len(capacitors) == len(opamps) * 2 + 1)
                order = base_order + 1 if extra else base_order
            elif topo == "MFB_HP":
                extra = (len(capacitors) == len(opamps) * 3 + 1) and (len(resistors) == len(opamps) * 2 + 1)
                order = base_order + 1 if extra else base_order
            else:
                order = base_order
        else:
            # Ingen opamps fundet: estimér ud fra antal modstande/kondensatorer
            order = max(1, min(10, len(capacitors)))

    # Klem orden til 1..10 (MFB_BP skal være lige: 2..10)
    order = max(1, min(10, order))
    if topo == "MFB_BP" and order % 2 == 1:
        order = min(10, order + 1)

    note = (
        f"Topologi: {topo} | Orden: {order}. orden "
        f"(fundet {len(resistors)} R, {len(capacitors)} C, {len(opamps)} opamp i filen)."
    )
    return topo, order, note


def build_stages(
    components: List[SpiceComponent],
    topo: str,
    order: int,
) -> List[FilterStage]:
    """
    Opbygger en liste af FilterStage-objekter (1. orden RC + kaskadekoblede 2. ordens trin)
    og fordeler de fundne R-, C- og opamp-komponenter fortløbende fra SPICE-filen.
    """
    resistors = [c for c in components if c.comp_type == "R"]
    capacitors = [c for c in components if c.comp_type == "C"]
    opamps = [c for c in components if c.comp_type == "OPAMP"]

    r_idx = 0                                           # Løbende indeks i modstandslisten
    c_idx = 0                                           # Løbende indeks i kondensatorlisten
    u_idx = 0                                           # Løbende indeks i opamp-listen

    def next_r(default_val: str = "10k") -> Tuple[str, str]:
        nonlocal r_idx
        if r_idx < len(resistors):
            item = resistors[r_idx]
            r_idx += 1
            return item.ref, item.value
        r_idx += 1
        return f"R{r_idx}", default_val

    def next_c(default_val: str = "10n") -> Tuple[str, str]:
        nonlocal c_idx
        if c_idx < len(capacitors):
            item = capacitors[c_idx]
            c_idx += 1
            return item.ref, item.value
        c_idx += 1
        return f"C{c_idx}", default_val

    def next_u(default_val: str = "TL071") -> Tuple[str, str]:
        nonlocal u_idx
        if u_idx < len(opamps):
            item = opamps[u_idx]
            u_idx += 1
            return item.ref.lstrip("X") if item.ref.upper().startswith("XU") else f"U{u_idx}", item.value
        u_idx += 1
        return f"U{u_idx}", default_val

    stages: List[FilterStage] = []
    stage_num = 1

    # Hvis ulige orden, indsæt et 1. ordens passivt RC-trin først
    if order % 2 == 1 and topo != "MFB_BP":
        r_ref, r_val = next_r()
        c_ref, c_val = next_c()
        rc_type = "RC_HP" if topo in ("SK_HP", "MFB_HP") else "RC_LP"
        stages.append(FilterStage(
            stage_index=stage_num,
            stage_type=rc_type,
            values={"R1": r_val, "C1": c_val},
            refs={"R1": r_ref, "C1": c_ref},
        ))
        stage_num += 1

    # Tilføj N//2 kaskadekoblede 2. ordens trin
    num_2nd = order // 2
    for _ in range(num_2nd):
        u_ref, u_val = next_u()
        if topo in ("SK_LP", "SK_HP"):
            r1_ref, r1_val = next_r()
            r2_ref, r2_val = next_r()
            c1_ref, c1_val = next_c()
            c2_ref, c2_val = next_c()
            stages.append(FilterStage(
                stage_index=stage_num,
                stage_type=topo,
                opamp_ref=u_ref,
                opamp_value=u_val,
                values={"R1": r1_val, "R2": r2_val, "C1": c1_val, "C2": c2_val},
                refs={"R1": r1_ref, "R2": r2_ref, "C1": c1_ref, "C2": c2_ref},
            ))
        elif topo == "MFB_LP":
            r1_ref, r1_val = next_r()
            r2_ref, r2_val = next_r()
            r3_ref, r3_val = next_r()
            c1_ref, c1_val = next_c()
            c2_ref, c2_val = next_c()
            stages.append(FilterStage(
                stage_index=stage_num,
                stage_type=topo,
                opamp_ref=u_ref,
                opamp_value=u_val,
                values={"R1": r1_val, "R2": r2_val, "R3": r3_val, "C1": c1_val, "C2": c2_val},
                refs={"R1": r1_ref, "R2": r2_ref, "R3": r3_ref, "C1": c1_ref, "C2": c2_ref},
            ))
        elif topo == "MFB_HP":
            r1_ref, r1_val = next_r()
            r2_ref, r2_val = next_r()
            c1_ref, c1_val = next_c()
            c2_ref, c2_val = next_c()
            c3_ref, c3_val = next_c()
            stages.append(FilterStage(
                stage_index=stage_num,
                stage_type=topo,
                opamp_ref=u_ref,
                opamp_value=u_val,
                values={"R1": r1_val, "R2": r2_val, "C1": c1_val, "C2": c2_val, "C3": c3_val},
                refs={"R1": r1_ref, "R2": r2_ref, "C1": c1_ref, "C2": c2_ref, "C3": c3_ref},
            ))
        elif topo == "MFB_BP":
            r1_ref, r1_val = next_r()
            r2_ref, r2_val = next_r()
            r3_ref, r3_val = next_r()
            c1_ref, c1_val = next_c()
            c2_ref, c2_val = next_c()
            stages.append(FilterStage(
                stage_index=stage_num,
                stage_type=topo,
                opamp_ref=u_ref,
                opamp_value=u_val,
                values={"R1": r1_val, "R2": r2_val, "R3": r3_val, "C1": c1_val, "C2": c2_val},
                refs={"R1": r1_ref, "R2": r2_ref, "R3": r3_ref, "C1": c1_ref, "C2": c2_ref},
            ))
        stage_num += 1

    return stages


# ---------------------------------------------------------------------------
# Indlejrede KiCad 10 lib_symbols
# ---------------------------------------------------------------------------

def build_lib_symbols_sexpr() -> str:
    """Returnerer (lib_symbols ...) så .kicad_sch åbner direkte uden eksterne libs."""
    return """  (lib_symbols
    (symbol "Device:R" (pin_numbers hide) (pin_names (offset 0))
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
        (pin power_in line (at 0 0 270) (length 0) hide (name "GND" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))))
    (symbol "Custom:OPAMP" (pin_names (offset 0.127))
      (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "U" (at 0 7.62 0) (effects (font (size 1.27 1.27))))
      (property "Value" "OPAMP" (at 0 -7.62 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "OPAMP_0_1"
        (polyline (pts (xy -5.08 5.08) (xy 5.08 0) (xy -5.08 -5.08) (xy -5.08 5.08))
          (stroke (width 0.254) (type default)) (fill (type background))))
      (symbol "OPAMP_1_1"
        (pin input line (at -7.62 2.54 0) (length 2.54) (name "+" (effects (font (size 1.27 1.27)))) (number "3" (effects (font (size 1.27 1.27)))))
        (pin input line (at -7.62 -2.54 0) (length 2.54) (name "-" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
        (pin output line (at 7.62 0 180) (length 2.54) (name "~" (effects (font (size 1.27 1.27)))) (number "6" (effects (font (size 1.27 1.27)))))))
  )"""


# ---------------------------------------------------------------------------
# KiCad 10 Kaskade Schematic Builder (1. - 10. orden)
# ---------------------------------------------------------------------------

class Kicad10CascadeBuilder:
    """Tegner kaskadekoblede 1.–10. ordens filtre med rigtige wires på A3/A4 ark."""

    def __init__(self, project_name: str, paper: str = "A3") -> None:
        self.project_name = project_name
        self.paper = paper
        self.root_uuid = new_uuid()
        self.elements: List[str] = []
        self.pwr_counter = 1

    def add_wire(self, x1: float, y1: float, x2: float, y2: float) -> None:
        """Tilføjer en enkelt ret wire mellem to grid-punkter."""
        x1, y1, x2, y2 = snap(x1), snap(y1), snap(x2), snap(y2)
        if x1 == x2 and y1 == y2:
            return
        self.elements.append(
            f'  (wire (pts (xy {fmt_num(x1)} {fmt_num(y1)}) (xy {fmt_num(x2)} {fmt_num(y2)}))\n'
            f'    (stroke (width 0) (type default))\n'
            f'    (uuid "{new_uuid()}"))'
        )

    def add_poly(self, pts: List[Tuple[float, float]]) -> None:
        """Tegner en sammenhængende række wires."""
        for i in range(len(pts) - 1):
            self.add_wire(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1])

    def add_junction(self, x: float, y: float) -> None:
        """Tilføjer en junction-prik hvor 3+ wires mødes."""
        x, y = snap(x), snap(y)
        self.elements.append(
            f'  (junction (at {fmt_num(x)} {fmt_num(y)}) (diameter 0) (color 0 0 0 0)\n'
            f'    (uuid "{new_uuid()}"))'
        )

    def add_label(self, text: str, x: float, y: float, angle: int = 0) -> None:
        """Tilføjer en global net-label (bruges kun til VIN, VOUT og evt. rækkeskift)."""
        x, y = snap(x), snap(y)
        justify = "right bottom" if angle == 180 else "left bottom"
        self.elements.append(
            f'  (global_label "{esc(text)}" (shape input) (at {fmt_num(x)} {fmt_num(y)} {angle})\n'
            f'    (effects (font (size 1.27 1.27)) (justify {justify}))\n'
            f'    (uuid "{new_uuid()}"))'
        )

    def add_text(self, text: str, x: float, y: float, size: float = 2.54) -> None:
        """Tilføjer tekstlabel på diagrammet."""
        x, y = snap(x), snap(y)
        self.elements.append(
            f'  (text "{esc(text)}" (exclude_from_sim no)\n'
            f'    (at {fmt_num(x)} {fmt_num(y)} 0)\n'
            f'    (effects (font (size {fmt_num(size)} {fmt_num(size)})) (justify left))\n'
            f'    (uuid "{new_uuid()}"))'
        )

    def add_r(self, ref: str, value: str, x: float, y: float, angle: int = 90) -> None:
        """Placerer modstand (angle=90 vandret, angle=0 lodret)."""
        x, y = snap(x), snap(y)
        rx, ry = (x, y - 2.54) if angle == 90 else (x + 2.54, y - 1.27)
        vx, vy = (x, y + 2.54) if angle == 90 else (x + 2.54, y + 1.27)
        self.elements.append(
            f'  (symbol (lib_id "Device:R") (at {fmt_num(x)} {fmt_num(y)} {angle}) (unit 1)\n'
            f'    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
            f'    (uuid "{new_uuid()}")\n'
            f'    (property "Reference" "{esc(ref)}" (at {fmt_num(rx)} {fmt_num(ry)} 0) (effects (font (size 1.27 1.27))))\n'
            f'    (property "Value" "{esc(value)}" (at {fmt_num(vx)} {fmt_num(vy)} 0) (effects (font (size 1.27 1.27))))\n'
            f'    (property "Footprint" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (property "Datasheet" "~" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (pin "1" (uuid "{new_uuid()}"))\n'
            f'    (pin "2" (uuid "{new_uuid()}"))\n'
            f'    (instances (project "{esc(self.project_name)}" (path "/{self.root_uuid}" (reference "{esc(ref)}") (unit 1)))))'
        )

    def add_c(self, ref: str, value: str, x: float, y: float, angle: int = 0) -> None:
        """Placerer kondensator (angle=90 vandret, angle=0 lodret)."""
        x, y = snap(x), snap(y)
        rx, ry = (x, y - 3.175) if angle == 90 else (x + 2.54, y - 1.27)
        vx, vy = (x, y + 3.175) if angle == 90 else (x + 2.54, y + 1.27)
        self.elements.append(
            f'  (symbol (lib_id "Device:C") (at {fmt_num(x)} {fmt_num(y)} {angle}) (unit 1)\n'
            f'    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
            f'    (uuid "{new_uuid()}")\n'
            f'    (property "Reference" "{esc(ref)}" (at {fmt_num(rx)} {fmt_num(ry)} 0) (effects (font (size 1.27 1.27))))\n'
            f'    (property "Value" "{esc(value)}" (at {fmt_num(vx)} {fmt_num(vy)} 0) (effects (font (size 1.27 1.27))))\n'
            f'    (property "Footprint" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (property "Datasheet" "~" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (pin "1" (uuid "{new_uuid()}"))\n'
            f'    (pin "2" (uuid "{new_uuid()}"))\n'
            f'    (instances (project "{esc(self.project_name)}" (path "/{self.root_uuid}" (reference "{esc(ref)}") (unit 1)))))'
        )

    def add_opamp(self, ref: str, value: str, x: float, y: float) -> None:
        """Placerer opamp med pin3(+)=(x-7.62,y-2.54), pin2(-)=(x-7.62,y+2.54), out=(x+7.62,y)."""
        x, y = snap(x), snap(y)
        self.elements.append(
            f'  (symbol (lib_id "Custom:OPAMP") (at {fmt_num(x)} {fmt_num(y)} 0) (unit 1)\n'
            f'    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
            f'    (uuid "{new_uuid()}")\n'
            f'    (property "Reference" "{esc(ref)}" (at {fmt_num(x)} {fmt_num(y - 6.35)} 0) (effects (font (size 1.27 1.27))))\n'
            f'    (property "Value" "{esc(value)}" (at {fmt_num(x)} {fmt_num(y + 6.35)} 0) (effects (font (size 1.27 1.27))))\n'
            f'    (property "Footprint" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (property "Datasheet" "~" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (pin "3" (uuid "{new_uuid()}"))\n'
            f'    (pin "2" (uuid "{new_uuid()}"))\n'
            f'    (pin "6" (uuid "{new_uuid()}"))\n'
            f'    (instances (project "{esc(self.project_name)}" (path "/{self.root_uuid}" (reference "{esc(ref)}") (unit 1)))))'
        )

    def add_gnd(self, x: float, y: float) -> None:
        """Placerer et GND-symbol."""
        x, y = snap(x), snap(y)
        ref = f"#PWR{self.pwr_counter:02d}"
        self.pwr_counter += 1
        self.elements.append(
            f'  (symbol (lib_id "power:GND") (at {fmt_num(x)} {fmt_num(y)} 0) (unit 1)\n'
            f'    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
            f'    (uuid "{new_uuid()}")\n'
            f'    (property "Reference" "{ref}" (at {fmt_num(x)} {fmt_num(y + 6.35)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (property "Value" "GND" (at {fmt_num(x)} {fmt_num(y + 3.81)} 0) (effects (font (size 1.27 1.27))))\n'
            f'    (property "Footprint" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (property "Datasheet" "" (at {fmt_num(x)} {fmt_num(y)} 0) (effects (font (size 1.27 1.27)) hide))\n'
            f'    (pin "1" (uuid "{new_uuid()}"))\n'
            f'    (instances (project "{esc(self.project_name)}" (path "/{self.root_uuid}" (reference "{ref}") (unit 1)))))'
        )

    # ------------------------------------------------------------------
    # Tegn et enkelt trin fra (x_in, y_base) og returnér (x_out, y_out)
    # ------------------------------------------------------------------

    def draw_stage(self, st: FilterStage, x_in: float, y_base: float) -> Tuple[float, float]:
        """Tegner ét trin (1. orden RC eller 2. orden SK/MFB) og returnerer udgangskoordinaten."""
        t = st.stage_type
        self.add_text(f"Trin {st.stage_index}: {t}", x_in + 2.54, y_base - 35.56, 1.5)

        # ---- 1. ordens passivt RC LP / HP ----
        if t in ("RC_LP", "RC_HP"):
            ser_x = x_in + 12.7
            shunt_x = x_in + 24.13
            x_out = x_in + 33.02
            self.add_wire(x_in, y_base, ser_x - 3.81, y_base)
            if t == "RC_LP":
                self.add_r(st.refs["R1"], st.values["R1"], ser_x, y_base, angle=90)
                self.add_wire(ser_x + 3.81, y_base, shunt_x, y_base)
                self.add_junction(shunt_x, y_base)
                self.add_wire(shunt_x, y_base, shunt_x, y_base + 7.62)
                self.add_c(st.refs["C1"], st.values["C1"], shunt_x, y_base + 11.43, angle=0)
            else:
                self.add_c(st.refs["C1"], st.values["C1"], ser_x, y_base, angle=90)
                self.add_wire(ser_x + 3.81, y_base, shunt_x, y_base)
                self.add_junction(shunt_x, y_base)
                self.add_wire(shunt_x, y_base, shunt_x, y_base + 7.62)
                self.add_r(st.refs["R1"], st.values["R1"], shunt_x, y_base + 11.43, angle=0)
            self.add_wire(shunt_x, y_base + 15.24, shunt_x, y_base + 19.05)
            self.add_gnd(shunt_x, y_base + 19.05)
            self.add_wire(shunt_x, y_base, x_out, y_base)
            return x_out, y_base

        # ---- 2. ordens Sallen-Key LP / HP ----
        if t in ("SK_LP", "SK_HP"):
            op_x = x_in + 60.96
            op_y = y_base + 2.54                        # Så (+) pin sidder præcis på y_base
            self.add_opamp(st.opamp_ref, st.opamp_value, op_x, op_y)

            c1x, c2x = x_in + 12.7, x_in + 35.56
            node_a = x_in + 24.13
            node_b = x_in + 46.99
            out_x = op_x + 7.62
            tap_x = out_x + 6.35
            x_out = tap_x + 7.62

            self.add_wire(x_in, y_base, c1x - 3.81, y_base)
            if t == "SK_LP":
                self.add_r(st.refs["R1"], st.values["R1"], c1x, y_base, 90)
                self.add_wire(c1x + 3.81, y_base, node_a, y_base)
                self.add_junction(node_a, y_base)
                self.add_wire(node_a, y_base, c2x - 3.81, y_base)
                self.add_r(st.refs["R2"], st.values["R2"], c2x, y_base, 90)
                self.add_wire(c2x + 3.81, y_base, node_b, y_base)
                self.add_junction(node_b, y_base)
                self.add_wire(node_b, y_base, op_x - 7.62, y_base)

                # C2 til GND
                self.add_wire(node_b, y_base, node_b, y_base + 7.62)
                self.add_c(st.refs["C2"], st.values["C2"], node_b, y_base + 11.43, 0)
                self.add_wire(node_b, y_base + 15.24, node_b, y_base + 19.05)
                self.add_gnd(node_b, y_base + 19.05)

                # C1 tilbagekobling over toppen
                y_fb = y_base - 15.24
                self.add_poly([(node_a, y_base), (node_a, y_fb), (c2x - 3.81, y_fb)])
                self.add_c(st.refs["C1"], st.values["C1"], c2x, y_fb, 90)
                self.add_poly([(c2x + 3.81, y_fb), (tap_x, y_fb), (tap_x, op_y)])
            else:
                self.add_c(st.refs["C1"], st.values["C1"], c1x, y_base, 90)
                self.add_wire(c1x + 3.81, y_base, node_a, y_base)
                self.add_junction(node_a, y_base)
                self.add_wire(node_a, y_base, c2x - 3.81, y_base)
                self.add_c(st.refs["C2"], st.values["C2"], c2x, y_base, 90)
                self.add_wire(c2x + 3.81, y_base, node_b, y_base)
                self.add_junction(node_b, y_base)
                self.add_wire(node_b, y_base, op_x - 7.62, y_base)

                # R2 til GND
                self.add_wire(node_b, y_base, node_b, y_base + 7.62)
                self.add_r(st.refs["R2"], st.values["R2"], node_b, y_base + 11.43, 0)
                self.add_wire(node_b, y_base + 15.24, node_b, y_base + 19.05)
                self.add_gnd(node_b, y_base + 19.05)

                # R1 tilbagekobling over toppen
                y_fb = y_base - 15.24
                self.add_poly([(node_a, y_base), (node_a, y_fb), (c2x - 3.81, y_fb)])
                self.add_r(st.refs["R1"], st.values["R1"], c2x, y_fb, 90)
                self.add_poly([(c2x + 3.81, y_fb), (tap_x, y_fb), (tap_x, op_y)])

            self.add_junction(tap_x, op_y)
            # Unity-gain buffer under opamp
            y_inv_fb = op_y + 11.43
            self.add_poly([
                (op_x - 7.62, op_y + 2.54),
                (op_x - 10.16, op_y + 2.54),
                (op_x - 10.16, y_inv_fb),
                (tap_x, y_inv_fb),
                (tap_x, op_y),
            ])
            self.add_wire(out_x, op_y, x_out, op_y)
            return x_out, op_y

        # ---- 2. ordens Multiple Feedback LP / HP / BP ----
        op_x = x_in + 66.04
        op_y = y_base - 2.54                            # Så (-) pin sidder på y_base
        self.add_opamp(st.opamp_ref, st.opamp_value, op_x, op_y)

        # (+) pin til GND
        y_pos = op_y - 2.54
        self.add_poly([
            (op_x - 7.62, y_pos),
            (op_x - 10.16, y_pos),
            (op_x - 10.16, y_pos - 6.35),
            (op_x - 12.7, y_pos - 6.35),
        ])
        self.add_gnd(op_x - 12.7, y_pos - 6.35)

        e1x, e2x = x_in + 12.7, x_in + 36.83
        node_a = x_in + 24.13
        node_b = x_in + 49.53
        out_x = op_x + 7.62
        tap_x = out_x + 6.35
        x_out = tap_x + 7.62

        self.add_wire(x_in, y_base, e1x - 3.81, y_base)
        y_fb1 = y_base - 17.78
        y_fb2 = y_base - 27.94

        if t == "MFB_LP":
            self.add_r(st.refs["R1"], st.values["R1"], e1x, y_base, 90)
            self.add_wire(e1x + 3.81, y_base, node_a, y_base)
            self.add_junction(node_a, y_base)
            self.add_wire(node_a, y_base, e2x - 3.81, y_base)
            self.add_r(st.refs["R2"], st.values["R2"], e2x, y_base, 90)
            self.add_wire(e2x + 3.81, y_base, node_b, y_base)
            self.add_junction(node_b, y_base)
            self.add_wire(node_b, y_base, op_x - 7.62, y_base)

            # C1 til GND
            self.add_wire(node_a, y_base, node_a, y_base + 7.62)
            self.add_c(st.refs["C1"], st.values["C1"], node_a, y_base + 11.43, 0)
            self.add_wire(node_a, y_base + 15.24, node_a, y_base + 19.05)
            self.add_gnd(node_a, y_base + 19.05)

            # R3 + C2 tilbagekobling
            self.add_poly([(node_a, y_base), (node_a, y_fb1), (e2x - 3.81, y_fb1)])
            self.add_r(st.refs["R3"], st.values["R3"], e2x, y_fb1, 90)
            self.add_poly([(e2x + 3.81, y_fb1), (tap_x, y_fb1), (tap_x, op_y)])
            self.add_poly([(node_b, y_base), (node_b, y_fb2), (op_x - 3.81, y_fb2)])
            self.add_c(st.refs["C2"], st.values["C2"], op_x, y_fb2, 90)
            self.add_poly([(op_x + 3.81, y_fb2), (tap_x, y_fb2), (tap_x, y_fb1)])
        elif t == "MFB_HP":
            self.add_c(st.refs["C1"], st.values["C1"], e1x, y_base, 90)
            self.add_wire(e1x + 3.81, y_base, node_a, y_base)
            self.add_junction(node_a, y_base)
            self.add_wire(node_a, y_base, e2x - 3.81, y_base)
            self.add_c(st.refs["C2"], st.values["C2"], e2x, y_base, 90)
            self.add_wire(e2x + 3.81, y_base, node_b, y_base)
            self.add_junction(node_b, y_base)
            self.add_wire(node_b, y_base, op_x - 7.62, y_base)

            # R1 til GND
            self.add_wire(node_a, y_base, node_a, y_base + 7.62)
            self.add_r(st.refs["R1"], st.values["R1"], node_a, y_base + 11.43, 0)
            self.add_wire(node_a, y_base + 15.24, node_a, y_base + 19.05)
            self.add_gnd(node_a, y_base + 19.05)

            # C3 + R2 tilbagekobling
            self.add_poly([(node_a, y_base), (node_a, y_fb1), (e2x - 3.81, y_fb1)])
            self.add_c(st.refs["C3"], st.values["C3"], e2x, y_fb1, 90)
            self.add_poly([(e2x + 3.81, y_fb1), (tap_x, y_fb1), (tap_x, op_y)])
            self.add_poly([(node_b, y_base), (node_b, y_fb2), (op_x - 3.81, y_fb2)])
            self.add_r(st.refs["R2"], st.values["R2"], op_x, y_fb2, 90)
            self.add_poly([(op_x + 3.81, y_fb2), (tap_x, y_fb2), (tap_x, y_fb1)])
        else:  # MFB_BP
            self.add_r(st.refs["R1"], st.values["R1"], e1x, y_base, 90)
            self.add_wire(e1x + 3.81, y_base, node_a, y_base)
            self.add_junction(node_a, y_base)
            self.add_wire(node_a, y_base, e2x - 3.81, y_base)
            self.add_c(st.refs["C1"], st.values["C1"], e2x, y_base, 90)
            self.add_wire(e2x + 3.81, y_base, node_b, y_base)
            self.add_junction(node_b, y_base)
            self.add_wire(node_b, y_base, op_x - 7.62, y_base)

            # R2 til GND
            self.add_wire(node_a, y_base, node_a, y_base + 7.62)
            self.add_r(st.refs["R2"], st.values["R2"], node_a, y_base + 11.43, 0)
            self.add_wire(node_a, y_base + 15.24, node_a, y_base + 19.05)
            self.add_gnd(node_a, y_base + 19.05)

            # C2 + R3 tilbagekobling
            self.add_poly([(node_a, y_base), (node_a, y_fb1), (e2x - 3.81, y_fb1)])
            self.add_c(st.refs["C2"], st.values["C2"], e2x, y_fb1, 90)
            self.add_poly([(e2x + 3.81, y_fb1), (tap_x, y_fb1), (tap_x, op_y)])
            self.add_poly([(node_b, y_base), (node_b, y_fb2), (op_x - 3.81, y_fb2)])
            self.add_r(st.refs["R3"], st.values["R3"], op_x, y_fb2, 90)
            self.add_poly([(op_x + 3.81, y_fb2), (tap_x, y_fb2), (tap_x, y_fb1)])

        self.add_junction(tap_x, op_y)
        self.add_junction(tap_x, y_fb1)
        self.add_wire(out_x, op_y, x_out, op_y)
        return x_out, op_y

    def build_cascade(self, stages: List[FilterStage], title: str) -> None:
        """
        Placerer alle trin pænt i rækker (op til 3-4 trin pr. række) med
        rigtige wires mellem hvert trin og pænt linjeskift ved 6.-10. orden.
        """
        self.add_text(title, 25.4, 20.32, 2.54)

        max_per_row = 3                                 # Giver masser af luft på A3-ark
        x_start = 35.56
        y_row_base = 88.9
        row_spacing = 83.82

        cur_x = x_start
        cur_y = y_row_base
        prev_out: Tuple[float, float] = (cur_x - 10.16, cur_y)

        # Indgangslabel VIN
        self.add_label("VIN", prev_out[0], prev_out[1], 180)
        self.add_wire(prev_out[0], prev_out[1], cur_x, cur_y)

        for i, st in enumerate(stages):
            if i > 0 and i % max_per_row == 0:
                # Linjeskift til næste række med rigtig forbindelses-label
                net_name = f"STAGE_{i}_OUT"
                self.add_label(net_name, prev_out[0], prev_out[1], 0)
                cur_x = x_start
                cur_y += row_spacing
                self.add_label(net_name, cur_x - 10.16, cur_y, 180)
                self.add_wire(cur_x - 10.16, cur_y, cur_x, cur_y)
            elif i > 0:
                # Rigtig wire direkte mellem forrige trins udgang og dette trins indgang
                self.add_poly([
                    prev_out,
                    (prev_out[0] + 5.08, prev_out[1]),
                    (prev_out[0] + 5.08, cur_y),
                    (cur_x, cur_y),
                ])

            out_x, out_y = self.draw_stage(st, cur_x, cur_y)
            prev_out = (out_x, out_y)
            cur_x = out_x + 10.16

        # Udgangslabel VOUT
        self.add_wire(prev_out[0], prev_out[1], prev_out[0] + 10.16, prev_out[1])
        self.add_label("VOUT", prev_out[0] + 10.16, prev_out[1], 0)

    def render(self) -> str:
        """Samler hele KiCad 10 .kicad_sch-filen som tekststreng."""
        header = (
            '(kicad_sch (version 20250114) (generator "eeschema") (generator_version "10.0")\n'
            f'  (uuid "{self.root_uuid}")\n'
            f'  (paper "{self.paper}")\n'
            '  (title_block\n'
            f'    (title "{esc(self.project_name)}")\n'
            '    (comment 1 "Genereret fra SPICE (.cir) til KiCad 10 (1.-10. orden)")\n'
            '  )\n'
        )
        lib_syms = build_lib_symbols_sexpr()
        body = "\n".join(self.elements)
        footer = '\n  (sheet_instances\n    (path "/" (page "1")))\n)\n'
        return f"{header}\n{lib_syms}\n\n{body}{footer}"


# ---------------------------------------------------------------------------
# PySide6 GUI
# ---------------------------------------------------------------------------

class MainWindow(QMainWindow):
    """Hovedvindue med fildialoger til SPICE (.cir) og KiCad 10 (.kicad_sch)."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("SPICE (.cir) -> KiCad 10 Filter Generator (1.-10. orden)")
        self.resize(780, 560)

        self.components: List[SpiceComponent] = []
        self.raw_text: str = ""

        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)

        # ---- Filvalg ----
        grp_file = QGroupBox("1. Vælg SPICE-fil (.cir)")
        f_lay = QHBoxLayout(grp_file)
        self.ed_in = QLineEdit()
        self.ed_in.setPlaceholderText("Vælg en SPICE .cir/.net/.sp fil...")
        btn_in = QPushButton("Åbn SPICE-fil...")
        btn_in.clicked.connect(self.on_open_spice)
        f_lay.addWidget(self.ed_in, 1)
        f_lay.addWidget(btn_in)
        layout.addWidget(grp_file)

        # ---- Topologi og orden ----
        grp_cfg = QGroupBox("2. Filterindstillinger (Auto eller manuel overstyring)")
        c_lay = QHBoxLayout(grp_cfg)

        c_lay.addWidget(QLabel("Topologi:"))
        self.cb_topo = QComboBox()
        self.cb_topo.addItem("Auto-genkend fra .cir", "AUTO")
        self.cb_topo.addItem("Sallen-Key Low-Pass (SK_LP)", "SK_LP")
        self.cb_topo.addItem("Sallen-Key High-Pass (SK_HP)", "SK_HP")
        self.cb_topo.addItem("Multiple Feedback Low-Pass (MFB_LP)", "MFB_LP")
        self.cb_topo.addItem("Multiple Feedback High-Pass (MFB_HP)", "MFB_HP")
        self.cb_topo.addItem("Multiple Feedback Band-Pass (MFB_BP)", "MFB_BP")
        c_lay.addWidget(self.cb_topo, 1)

        c_lay.addWidget(QLabel("Orden (0 = Auto):"))
        self.sp_order = QSpinBox()
        self.sp_order.setRange(0, 10)
        self.sp_order.setValue(0)
        c_lay.addWidget(self.sp_order)
        layout.addWidget(grp_cfg)

        # ---- Log / Forhåndsvisning ----
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        layout.addWidget(self.log, 1)

        # ---- Gem KiCad 10 ----
        btn_save = QPushButton("Gem KiCad 10 Schematic (.kicad_sch)...")
        btn_save.setMinimumHeight(40)
        btn_save.clicked.connect(self.on_save_kicad)
        layout.addWidget(btn_save)

    def on_open_spice(self) -> None:
        """Åbner fildialog for SPICE-filer (alle formater)."""
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Hent SPICE-fil",
            "",
            "SPICE / Netliste (*.cir *.net *.sp *.sub *.lib *.txt *.asc *.qsch);;Alle filer (*.*)",
        )
        if not path:
            return
        self.ed_in.setText(path)
        try:
            self.components, self.raw_text = parse_cir_file(path)
            topo, order, note = detect_topology_and_order(
                self.components, self.raw_text, self.cb_topo.currentData(), self.sp_order.value()
            )
            self.log.append(f"Indlæst: {path}")
            self.log.append(note)
            for c in self.components[:20]:
                self.log.append(f"  {c.ref:6s} | {c.comp_type:5s} | {c.value}")
            if len(self.components) > 20:
                self.log.append(f"  ... (+{len(self.components) - 20} flere komponenter)")
            self.log.append("")
        except Exception as exc:
            QMessageBox.critical(self, "Læsefejl", str(exc))

    def on_save_kicad(self) -> None:
        """Genererer og gemmer en KiCad 10 .kicad_sch-fil."""
        if not self.components:
            QMessageBox.warning(self, "Ingen fil", "Åbn først en SPICE (.cir) fil.")
            return

        out_path, _ = QFileDialog.getSaveFileName(
            self,
            "Gem KiCad 10 Schematic",
            os.path.splitext(self.ed_in.text())[0] + ".kicad_sch",
            "KiCad 10 Schematic (*.kicad_sch);;Alle filer (*.*)",
        )
        if not out_path:
            return

        try:
            topo, order, note = detect_topology_and_order(
                self.components, self.raw_text, self.cb_topo.currentData(), self.sp_order.value()
            )
            stages = build_stages(self.components, topo, order)
            proj_name = os.path.splitext(os.path.basename(out_path))[0]
            builder = Kicad10CascadeBuilder(project_name=proj_name, paper="A3")
            title = f"{topo} - {order}. ordens aktivt filter ({len(stages)} trin)"
            builder.build_cascade(stages, title)
            sexpr = builder.render()

            with open(out_path, "w", encoding="utf-8") as f:
                f.write(sexpr)

            self.log.append(f"Gemt KiCad 10 diagram: {out_path}")
            self.log.append(f"  {note} | {len(stages)} trin genereret.\n")
            QMessageBox.information(self, "Færdig", f"KiCad 10 schematic gemt:\n{out_path}")
        except Exception as exc:
            QMessageBox.critical(self, "Fejl ved generering", str(exc))


def main() -> None:
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()