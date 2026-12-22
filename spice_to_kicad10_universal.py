#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Universel SPICE-netliste -> KiCad 10-skematik (.kicad_sch)
===========================================================

Omsætter en vilkårlig SPICE-netliste (LTspice, ngspice, PSpice: .cir/.net/.sp/
.lib/.sub/.txt) til et ERC-rent KiCad 10-diagram med ægte, ortogonale wires.

Arkitektur (hvert trin er en selvstændig, deterministisk funktion):

  1. SPICE-parser
     Robust tokenisering (parenteser, {udtryk}, "a = b"), linjefortsættelser,
     indlejrede .subckt, .model-typer, .control-blokke og alle elementtyper:
     R C L K D Q M J Z V I B E F G H S W T X samt ukendte typer (generisk).
     Knudenavne normaliseres (SPICE er versalufølsom; "0" -> GND).

  2. Symbolbibliotek
     Symboler hentes direkte fra brugerens KiCad-standardbiblioteker
     (Device, Simulation_SPICE, power). Ben-koordinater, benretninger og
     symbolets afgrænsning udledes af selve symboldefinitionen – intet er
     hardcodet. Mangler biblioteket, bruges indlejrede reservesymboler med
     identisk ben-geometri, og typer uden standardsymbol får et genereret,
     gitterkorrekt boks-symbol.

  3. Koordinattransformation
     Lokale symbolkoordinater (y opad) -> globale skemakoordinater (y nedad)
     via 2D-rotationsmatrix og spejling. Alle ben-endepunkter valideres mod
     1,27 mm-gitteret, så en wire altid rammer benet eksakt.

  4. Placering
     Blokopdeling efter signalnet, lagdelt venstre->højre-placering med
     barycentersortering, automatisk orientering (forsyning op, stel ned,
     signalben mod naboerne) og PAV-justering, så forbundne ben flugter.

  5. Routing
     A* på 1,27 mm-gitter med strafpoint for knæk, krydsninger og nærhed;
     wires må aldrig løbe gennem symboler, tekst, fremmede ben eller fremmede
     knudepunkter. Rip-up & reroute ved fejl.

  6. Segmenter og junctions
     Alle stier normaliseres til enhedskanter og samles til maksimale lige
     segmenter, der brydes ved ben, knæk, T-kryds, labels og power-symboler.
     Junctions indsættes præcis hvor >= 3 forbindelser mødes.

  7. Verifikation
     Uafhængig KiCad-lignende forbindelsesanalyse af det færdige diagram:
     hver SPICE-knude skal være præcis ét net, ingen kortslutninger, ingen
     løse wire-ender, ingen uforbundne ben. Valgfrit: kicad-cli ERC.

Kørsel:
    GUI:  python spice_to_kicad10_universal.py
    CLI:  python spice_to_kicad10_universal.py kreds.cir -o kreds.kicad_sch --erc
"""

from __future__ import annotations

import argparse
import heapq
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# Konstanter
# ---------------------------------------------------------------------------

GRID_MM = 1.27                    # KiCad-standardgitter (50 mil)
KICAD_SCH_VERSION = "20260306"    # filformat-version skrevet af KiCad 10
KICAD_GENERATOR_VERSION = "10.0"

# A*-omkostninger
C_STEP = 1.0      # ét gittertrin
C_BEND = 3.0      # ét 90-graders knæk
C_CROSS = 8.0     # krydsning af fremmed wire
C_NEAR = 0.4      # trin lige op ad et symbol
C_HUG = 2.0       # trin parallelt med en fremmed wire i 1,27 mm afstand (læsbarhed)
ASTAR_MAX_EXPANSIONS = 400_000

DIRS: List[Tuple[int, int]] = [(1, 0), (-1, 0), (0, 1), (0, -1)]
AXIS = {(1, 0): "h", (-1, 0): "h", (0, 1): "v", (0, -1): "v"}

GND_NAMES = {"0", "gnd", "agnd", "dgnd", "pgnd", "vss", "gnda", "gndd", "com", "gnd!", "ground"}
POS_NAMES = {"vcc", "vdd", "v+", "avcc", "dvcc", "avdd", "dvdd", "vbat", "vin_supply", "vpp", "vcc!", "vdd!"}
NEG_NAMES = {"vee", "v-", "avee", "vneg"}
REF_NAMES = {"vref", "vgnd", "vmid", "agnd_ref", "vcm", "vbias"}
POS_RE = re.compile(r"^\+?\d+(?:[.,]\d+)?v\d*$", re.IGNORECASE)   # 5V, +12V, 3V3
NEG_RE = re.compile(r"^-\d+(?:[.,]\d+)?v\d*$", re.IGNORECASE)     # -5V, -15V
AUTO_NET_RE = re.compile(r"^(?:n\d+|net\d+|\d+|_net\d+)$", re.IGNORECASE)

VALID_FILL_TYPES = {"none", "outline", "hatch", "reverse_hatch", "cross_hatch", "color", "background"}
PAPER_SIZES = [("A4", 297.0, 210.0), ("A3", 420.0, 297.0), ("A2", 594.0, 420.0),
               ("A1", 841.0, 594.0), ("A0", 1189.0, 841.0)]

GridPt = Tuple[int, int]
BBox = Tuple[float, float, float, float]


# ---------------------------------------------------------------------------
# Små hjælpefunktioner
# ---------------------------------------------------------------------------

def new_uuid() -> str:
    """Returnerer en ny tilfældig UUID4 som tekst."""
    return str(uuid.uuid4())


def snap(val: float, grid: float = GRID_MM) -> float:
    """Afrunder en mm-værdi til nærmeste gitterpunkt."""
    return round(round(val / grid) * grid, 4)


def to_g(mm_val: float) -> int:
    """mm -> heltallige gitterenheder (afrundet)."""
    return int(round(mm_val / GRID_MM))


def exact_g(mm_val: float, what: str = "") -> int:
    """mm -> gitterenheder; fejler hvis værdien ikke ligger præcist på gitteret."""
    g = int(round(mm_val / GRID_MM))
    if abs(g * GRID_MM - mm_val) > 1e-3:
        raise ValueError(f"Koordinat {mm_val} mm ligger ikke på 1,27 mm-gitteret ({what}).")
    return g


def to_mm(g_val: int) -> float:
    """Gitterenheder -> mm (4 decimaler, ingen -0)."""
    return round(g_val * GRID_MM, 4) + 0.0


def fmt_num(val: float) -> str:
    """Formaterer et tal kompakt til S-expression (højst 4 decimaler)."""
    s = f"{val:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def esc(text: str) -> str:
    """Escaper en tekst til en S-expression-streng."""
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def est_text_w(text: str, h: float = 1.27) -> float:
    """Konservativt skøn over en teksts bredde i mm (KiCad-standardfont)."""
    return len(text) * h * 0.85 + 0.6


def is_number(tok: str) -> bool:
    """Sand hvis et token er et SPICE-tal (inkl. SI-suffiks som 10k, 4u7, 1meg)."""
    return bool(re.match(r"^[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?([a-zµ]+\d*)?$", tok, re.IGNORECASE))


def rot_point(x: float, y: float, angle: int, mirror_x: bool = False, mirror_y: bool = False) -> Tuple[float, float]:
    """
    Transformerer et lokalt symbolpunkt (KiCad-bibliotek: y peger OP) til en
    forskydning i skemaet (y peger NED).

    KiCad roterer mod uret i bibliotekets koordinatsystem og vender derefter
    y-aksen. Spejling anvendes efter rotationen ((mirror x) vender y, (mirror y)
    vender x), præcis som eeschema gør det.
    """
    a = math.radians(angle % 360)
    c, s = round(math.cos(a)), round(math.sin(a))  # kun multipla af 90 grader
    rx = x * c - y * s
    ry = x * s + y * c
    sx, sy = rx, -ry
    if mirror_y:
        sx = -sx
    if mirror_x:
        sy = -sy
    return sx + 0.0, sy + 0.0


def rot_dir(dx: float, dy: float, angle: int) -> Tuple[int, int]:
    """Transformerer en lokal retningsvektor (y op) til en skemaretning (y ned)."""
    sx, sy = rot_point(dx, dy, angle)
    return int(round(sx)), int(round(sy))


def bbox_transform(bb: BBox, angle: int) -> BBox:
    """Transformerer en lokal afgrænsningsboks (y op) til skemaets akser (y ned)."""
    pts = [rot_point(x, y, angle) for x in (bb[0], bb[2]) for y in (bb[1], bb[3])]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def expand_path(points: Sequence[GridPt]) -> List[GridPt]:
    """Udfylder en polylinje af ortogonale knækpunkter til enhedstrin."""
    out: List[GridPt] = [points[0]]
    for a, b in zip(points, points[1:]):
        if a[0] != b[0] and a[1] != b[1]:
            raise ValueError(f"Ikke-ortogonal stibid {a}->{b}")
        dx = (b[0] > a[0]) - (b[0] < a[0])
        dy = (b[1] > a[1]) - (b[1] < a[1])
        cur = a
        while cur != b:
            cur = (cur[0] + dx, cur[1] + dy)
            out.append(cur)
    return out


def path_to_segments(path: Sequence[GridPt]) -> List[Tuple[GridPt, GridPt]]:
    """Opdeler en enhedstrin-sti i lige segmenter (brudt ved knæk)."""
    segs: List[Tuple[GridPt, GridPt]] = []
    if len(path) < 2:
        return segs
    start = path[0]
    for i in range(1, len(path) - 1):
        d1 = (path[i][0] - path[i - 1][0], path[i][1] - path[i - 1][1])
        d2 = (path[i + 1][0] - path[i][0], path[i + 1][1] - path[i][1])
        if d1 != d2:
            segs.append((start, path[i]))
            start = path[i]
    segs.append((start, path[-1]))
    return segs


# ---------------------------------------------------------------------------
# Netklassifikation
# ---------------------------------------------------------------------------

def base_net_kind(node: str) -> str:
    """
    Klassificerer et net ud fra navnet:
      'gnd' (stel), 'pos' (positiv forsyning), 'neg' (negativ forsyning),
      'ref' (referencespænding) eller 'sig' (almindeligt signal).
    """
    n = node.strip().lower()
    if n in GND_NAMES:
        return "gnd"
    if n in NEG_NAMES or NEG_RE.match(n):
        return "neg"
    if n in POS_NAMES or POS_RE.match(n):
        return "pos"
    if n in REF_NAMES:
        return "ref"
    return "sig"


def is_gnd_node(node: str) -> bool:
    """Sand hvis knuden er stel."""
    return base_net_kind(node) == "gnd"


# ---------------------------------------------------------------------------
# Datastrukturer
# ---------------------------------------------------------------------------

@dataclass
class SpiceComponent:
    """Ét SPICE-element på topniveau."""
    ref: str
    comp_type: str            # første bogstav (versal) eller '?' for ukendt
    nodes: List[str]
    value: str
    raw_line: str = ""
    params: Dict[str, str] = field(default_factory=dict)
    pin_names: List[str] = field(default_factory=list)   # valgfrie navne til generiske symboler


@dataclass
class SubcktDef:
    """En .subckt-definition."""
    name: str
    pins: List[str]
    body_lines: List[str] = field(default_factory=list)


@dataclass
class ParseResult:
    """Resultatet af en SPICE-parsing."""
    title: str
    components: List[SpiceComponent]
    subckts: Dict[str, SubcktDef]
    models: Dict[str, str]                 # modelnavn (små bogstaver) -> type (versaler)
    directives: List[str]
    couplings: List[Tuple[str, List[str], str]]   # (K-ref, induktorer, koblingsfaktor)
    warnings: List[str]

    @property
    def unique_nodes(self) -> Set[str]:
        """Alle knuder brugt af komponenterne."""
        return {n for c in self.components for n in c.nodes}


@dataclass
class LibPin:
    """Et ben i et biblioteks-symbol (lokale koordinater, y opad)."""
    number: str
    name: str
    etype: str
    x: float
    y: float
    angle: int        # retning fra benets spids ind mod symbolkroppen
    length: float


@dataclass
class LibSymbol:
    """Et analyseret symbol klar til indlejring i lib_symbols."""
    lib_id: str
    sexpr: str
    pins: List[LibPin]
    body_bbox: BBox                  # kun grafik (lokal, y op)
    full_bbox: BBox                  # grafik + ben (lokal, y op)
    ref_at: Tuple[float, float]
    val_at: Tuple[float, float]
    is_power: bool
    from_kicad_lib: bool


@dataclass
class PlacedPin:
    """Et placeret ben med beregnet relativ og absolut gitterposition."""
    number: str
    node: str
    lib_pin: LibPin
    rel_g: GridPt = (0, 0)
    out_dir: GridPt = (0, 0)
    abs_g: GridPt = (0, 0)


@dataclass
class PlacedComp:
    """En placeret komponent."""
    comp: SpiceComponent
    sym: LibSymbol
    display_value: str
    pins: List[PlacedPin]
    extra_props: Dict[str, str] = field(default_factory=dict)
    orientable: bool = True
    is_opamp: bool = False
    angle: int = 0
    ox: int = 0
    oy: int = 0
    layer: int = 0
    block_id: int = 0
    body_rel: BBox = (0.0, 0.0, 0.0, 0.0)     # skemaakser (y ned), mm relativt til origo
    full_rel: BBox = (0.0, 0.0, 0.0, 0.0)
    ref_rel: Tuple[float, float] = (0.0, 0.0)
    val_rel: Tuple[float, float] = (0.0, 0.0)

    @property
    def lib_id(self) -> str:
        return self.sym.lib_id

    def apply_orientation(self, angle: int) -> None:
        """Sætter rotationen og genberegner alle ben-positioner via rotationsmatricen."""
        self.angle = angle % 360
        for pin in self.pins:
            lp = pin.lib_pin
            sx, sy = rot_point(lp.x, lp.y, self.angle)
            pin.rel_g = (exact_g(sx, f"{self.comp.ref}.{pin.number}"), exact_g(sy, f"{self.comp.ref}.{pin.number}"))
            out_ang = math.radians((lp.angle + 180) % 360)
            pin.out_dir = rot_dir(round(math.cos(out_ang)), round(math.sin(out_ang)), self.angle)
        self.body_rel = bbox_transform(self.sym.body_bbox, self.angle)
        self.full_rel = bbox_transform(self.sym.full_bbox, self.angle)
        self.update_abs()

    def update_abs(self) -> None:
        """Opdaterer de absolutte ben-positioner efter flytning."""
        for pin in self.pins:
            pin.abs_g = (self.ox + pin.rel_g[0], self.oy + pin.rel_g[1])


# ---------------------------------------------------------------------------
# SPICE-parser
# ---------------------------------------------------------------------------

def _strip_inline_comment(line: str) -> str:
    """Fjerner ';' og '$ '-kommentarer uden for anførselstegn."""
    in_quotes = False
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif not in_quotes and (ch == ";" or (ch == "$" and (idx + 1 == len(line) or line[idx + 1] in " \t"))):
            return line[:idx].rstrip()
    return line.rstrip()


def _join_continuations(raw_text: str) -> List[str]:
    """Samler '+'-fortsættelseslinjer og fjerner kommentarer og tomme linjer."""
    logical: List[str] = []
    for raw in raw_text.splitlines()[1:] if raw_text else []:
        cleaned = _strip_inline_comment(raw.strip())
        if not cleaned or cleaned.startswith("*"):
            continue
        if cleaned.startswith("+"):
            if logical:
                logical[-1] += " " + cleaned[1:].strip()
        else:
            logical.append(cleaned)
    return logical


def _spice_tokens(line: str) -> List[str]:
    """
    Tokeniserer en SPICE-linje. Indhold i (), {} og "" holdes samlet, og
    'navn = værdi' samles til ét token 'navn=værdi'.
    """
    toks: List[str] = []
    cur: List[str] = []
    depth = 0
    in_q = False
    for ch in line:
        if ch == '"':
            in_q = not in_q
        if not in_q:
            if ch in "({":
                depth += 1
            elif ch in ")}":
                depth = max(0, depth - 1)
        if ch in " \t," and depth == 0 and not in_q:
            if cur:
                toks.append("".join(cur))
                cur = []
            continue
        cur.append(ch)
    if cur:
        toks.append("".join(cur))
    merged: List[str] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        if t == "=" and merged and i + 1 < len(toks):
            merged[-1] = merged[-1] + "=" + toks[i + 1]
            i += 2
            continue
        if t.endswith("=") and t != "=" and i + 1 < len(toks):
            merged.append(t + toks[i + 1])
            i += 2
            continue
        if t.startswith("=") and t != "=" and merged:
            merged[-1] = merged[-1] + t
            i += 1
            continue
        merged.append(t)
        i += 1
    return merged


def _is_param(tok: str) -> bool:
    """Sand hvis tokenet er en 'navn=værdi'-parameter (ikke et udtryk i parentes)."""
    return "=" in tok and not tok.startswith(("(", "{")) and re.match(r"^[A-Za-z_][\w.]*=", tok) is not None


def _split_params(tokens: Sequence[str]) -> Tuple[List[str], Dict[str, str]]:
    """Skiller positionelle tokens fra 'navn=værdi'-parametre."""
    pos: List[str] = []
    params: Dict[str, str] = {}
    for t in tokens:
        if _is_param(t):
            k, v = t.split("=", 1)
            params[k.strip()] = v.strip()
        else:
            pos.append(t)
    return pos, params


def parse_spice_text(raw_text: str, default_title: str = "SPICE-skematik") -> ParseResult:
    """Parser en komplet SPICE-netliste til komponenter, modeller og direktiver."""
    components: List[SpiceComponent] = []
    subckts: Dict[str, SubcktDef] = {}
    models: Dict[str, str] = {}
    directives: List[str] = []
    couplings: List[Tuple[str, List[str], str]] = []
    warnings: List[str] = []

    # SPICE-konvention: første linje er altid titlen.
    first = next((ln.strip() for ln in raw_text.splitlines() if ln.strip()), "")
    title = first.lstrip("*").strip() or default_title
    body_text = raw_text
    if raw_text.splitlines() and raw_text.splitlines()[0].strip() == "":
        # Første linje tom: behandl teksten, som om titlen er tom.
        body_text = raw_text
    lines = _join_continuations(body_text)

    # Første gennemløb: .model-typer (bruges til NPN/PNP- og NMOS/PMOS-valg).
    for line in lines:
        if line.lower().startswith(".model"):
            m = re.match(r"\.model\s+(\S+)\s+([A-Za-z_]+)", line, re.IGNORECASE)
            if m:
                models[m.group(1).lower()] = m.group(2).upper()

    sub_stack: List[SubcktDef] = []
    in_control = False

    for line in lines:
        low = line.lower()

        if in_control:
            directives.append(line)
            if low.startswith(".endc"):
                in_control = False
            continue
        if low.startswith(".control"):
            in_control = True
            directives.append(line)
            continue

        if low.startswith(".subckt"):
            toks = _spice_tokens(line)
            if len(toks) >= 2:
                pins, _ = _split_params([t for t in toks[2:] if t.lower() not in ("params:",)])
                sc = SubcktDef(toks[1], pins)
                if not sub_stack:
                    subckts[toks[1].lower()] = sc
                else:
                    sub_stack[-1].body_lines.append(line)
                sub_stack.append(sc)
            continue
        if low.startswith(".ends"):
            if sub_stack:
                sub_stack.pop()
                if sub_stack:
                    sub_stack[-1].body_lines.append(line)
            continue
        if sub_stack:
            sub_stack[-1].body_lines.append(line)
            continue
        if low.startswith(".end") and not low.startswith(".ends"):
            break
        if line.startswith("."):
            directives.append(line)
            continue

        comp = _parse_element(line, models, subckts, warnings, couplings)
        if comp is not None:
            components.append(comp)

    # SPICE er versalufølsom: saml knuder der kun adskiller sig i store/små bogstaver.
    canon: Dict[str, str] = {}
    for c in components:
        fixed: List[str] = []
        for n in c.nodes:
            key = n.lower()
            if base_net_kind(n) == "gnd" and key in ("0", "gnd", "gnd!", "ground"):
                canon.setdefault(key, "GND")
            canon.setdefault(key, n)
            fixed.append(canon[key])
        c.nodes = fixed

    # Bennavne fra .subckt-definitionen (op-amp-klassifikation og navne på generiske symboler).
    for c in components:
        if c.comp_type == "X" and not c.pin_names:
            sc = subckts.get(c.value.lower())
            if sc and len(sc.pins) == len(c.nodes):
                c.pin_names = list(sc.pins)

    # Dubletter af referencebetegnelser giver ERC-fejl i KiCad: omdøb deterministisk.
    seen: Dict[str, int] = {}
    for c in components:
        k = c.ref.upper()
        if k in seen:
            seen[k] += 1
            new_ref = f"{c.ref}_{seen[k]}"
            warnings.append(f"Dubleret reference '{c.ref}' omdøbt til '{new_ref}'.")
            c.ref = new_ref
        else:
            seen[k] = 1

    # Knuder med kun én forbindelse er næsten altid en fejl i netlisten (KiCad-ERC advarer også).
    counts: Dict[str, int] = defaultdict(int)
    for c in components:
        for n in set(c.nodes):
            counts[n] += 1
    for n, k in sorted(counts.items()):
        if k == 1 and base_net_kind(n) == "sig":
            warnings.append(f"Knude '{n}' har kun én forbindelse (tegnes med stub og label).")

    return ParseResult(title, components, subckts, models, directives, couplings, warnings)


def _parse_element(
    line: str,
    models: Dict[str, str],
    subckts: Dict[str, SubcktDef],
    warnings: List[str],
    couplings: List[Tuple[str, List[str], str]],
) -> Optional[SpiceComponent]:
    """Parser én elementlinje. Returnerer None for K-koblinger og ugyldige linjer."""
    toks = _spice_tokens(line)
    if len(toks) < 2:
        warnings.append(f"Sprunget over (for få tokens): {line}")
        return None
    ref = toks[0]
    p = ref[0].upper()
    rest = toks[1:]
    pos, params = _split_params(rest)

    def need(n: int) -> bool:
        if len(pos) < n:
            warnings.append(f"Ugyldig {p}-linje (mangler knuder): {line}")
            return False
        return True

    def joined(items: Sequence[str]) -> str:
        return " ".join(items).strip()

    if p in ("R", "C", "L"):
        if not need(2):
            return None
        val = joined(pos[2:])
        if not val:
            val = params.get(p, params.get(p.lower(), params.get("value", p)))
        return SpiceComponent(ref, p, pos[:2], val, line, params)

    if p == "K":
        inds = [t for t in pos if t[:1].upper() == "L"]
        k_val = next((t for t in pos if t not in inds), "1")
        couplings.append((ref, inds, k_val))
        return None

    if p == "D":
        if not need(3):
            return None
        return SpiceComponent(ref, "D", pos[:2], pos[2], line, params)

    if p in ("V", "I"):
        if not need(2):
            return None
        val = joined(rest[2:]) or ("0" if p == "V" else "0")
        return SpiceComponent(ref, p, pos[:2], val, line, {})

    if p == "B":
        if len(rest) < 2:
            warnings.append(f"Ugyldig B-linje: {line}")
            return None
        return SpiceComponent(ref, "B", rest[:2], joined(rest[2:]) or "V=0", line, {})

    if p in ("E", "G"):
        if len(rest) >= 3 and re.match(r"^(value|table|laplace|freq|poly|vol|cur)\b", rest[2], re.IGNORECASE):
            return SpiceComponent(ref, p, rest[:2], joined(rest[2:]), line, {})
        if not need(4):
            return None
        return SpiceComponent(ref, p, pos[:4], joined(pos[4:]) or "1", line, params)

    if p in ("F", "H"):
        if not need(3):
            return None
        return SpiceComponent(ref, p, pos[:2], joined(pos[2:]), line, params)

    if p == "Q":
        if not need(4):
            return None
        n_nodes = 3
        if len(pos) >= 5 and pos[3].lower() not in models:
            if pos[4].lower() in models or not is_number(pos[4]):
                n_nodes = 4
        if len(pos) < n_nodes + 1:
            n_nodes = len(pos) - 1
        return SpiceComponent(ref, "Q", pos[:n_nodes], pos[n_nodes], line, params)

    if p == "M":
        if not need(4):
            return None
        n_nodes = 4 if len(pos) >= 5 and pos[3].lower() not in models else 3
        return SpiceComponent(ref, "M", pos[:n_nodes], pos[n_nodes], line, params)

    if p in ("J", "Z"):
        if not need(4):
            return None
        return SpiceComponent(ref, p, pos[:3], pos[3], line, params)

    if p == "S":
        if not need(5):
            return None
        return SpiceComponent(ref, "S", pos[:4], pos[4], line, params)

    if p == "W":
        if not need(4):
            return None
        return SpiceComponent(ref, "W", pos[:2], joined(pos[2:]), line, params, ["N+", "N-"])

    if p == "T":
        if not need(4):
            return None
        return SpiceComponent(ref, "T", pos[:4], joined(pos[4:]) or "TLINE", line, params)

    if p == "X":
        clean: List[str] = []
        for t in rest:
            if t.lower() == "params:":
                break
            if not _is_param(t):
                clean.append(t)
        if len(clean) < 2:
            warnings.append(f"Ugyldig X-linje: {line}")
            return None
        sc_name = clean[-1]
        nodes = clean[:-1]
        sc = subckts.get(sc_name.lower())
        names = list(sc.pins) if sc and len(sc.pins) == len(nodes) else []
        return SpiceComponent(ref, "X", nodes, sc_name, line, params, names)

    # Ukendt elementtype (O, U, Y, A, N, P ...): behold alle knuder generisk.
    if len(pos) >= 3 and (pos[-1].lower() in models or not is_number(pos[-1])):
        nodes, model = pos[:-1], pos[-1]
    else:
        nodes, model = pos, p
    warnings.append(f"Ukendt elementtype '{p}' – tegnes som generisk symbol: {line}")
    return SpiceComponent(ref, "?", nodes, model, line, params)


def parse_spice_file(filepath: str) -> ParseResult:
    """Læser og parser en SPICE-fil (UTF-8 med tolerant afkodning)."""
    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        raw_text = f.read()
    return parse_spice_text(raw_text, default_title=os.path.splitext(os.path.basename(filepath))[0])


# ---------------------------------------------------------------------------
# Minimal S-expression-parser (til KiCad-biblioteker)
# ---------------------------------------------------------------------------

_SEXPR_TOK = re.compile(r'"(?:[^"\\]|\\.)*"|\(|\)|[^\s()"]+')


def sexpr_parse(text: str) -> list:
    """Parser S-expression-tekst til indlejrede lister; atomer bevares rå (inkl. anførselstegn)."""
    stack: List[list] = [[]]
    for m in _SEXPR_TOK.finditer(text):
        t = m.group(0)
        if t == "(":
            stack.append([])
        elif t == ")":
            node = stack.pop()
            stack[-1].append(node)
        else:
            stack[-1].append(t)
    return stack[0]


def unq(tok) -> str:
    """Fjerner anførselstegn og escapes fra et råt atom."""
    if isinstance(tok, str) and len(tok) >= 2 and tok.startswith('"') and tok.endswith('"'):
        return re.sub(r"\\(.)", lambda m: {"n": "\n"}.get(m.group(1), m.group(1)), tok[1:-1])
    return tok if isinstance(tok, str) else ""


def q(text: str) -> str:
    """Returnerer et korrekt citeret atom."""
    return '"' + esc(text) + '"'


def sexpr_dump(node, indent: int = 2) -> str:
    """Serialiserer indlejrede lister til læsbar S-expression-tekst."""
    if isinstance(node, str):
        return node
    if not any(isinstance(c, list) for c in node):
        return "(" + " ".join(node) + ")"
    pad = "  " * indent
    head = [c for c in node if not isinstance(c, list)]
    parts = ["(" + " ".join(head)]
    for c in node:
        if isinstance(c, list):
            parts.append("\n" + pad + sexpr_dump(c, indent + 1))
    return "".join(parts) + ")"


def _child(node: list, key: str) -> Optional[list]:
    """Første underliste med det givne nøgleord."""
    for c in node:
        if isinstance(c, list) and c and c[0] == key:
            return c
    return None


def _children(node: list, key: str) -> List[list]:
    """Alle underlister med det givne nøgleord."""
    return [c for c in node if isinstance(c, list) and c and c[0] == key]


def _extract_symbol_text(text: str, name: str) -> Optional[str]:
    """Finder teksten for et topniveau-symbol i en .kicad_sym-fil (parentes-matchet)."""
    pat = re.compile(r"\(symbol\s+" + re.escape(q(name)) + r"[\s)]")
    m = pat.search(text)
    if not m:
        return None
    start = m.start()
    depth = 0
    in_str = False
    i = start
    while i < len(text):
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
        i += 1
    return None


# ---------------------------------------------------------------------------
# Reservesymboler (bruges kun hvis KiCads standardbiblioteker ikke findes).
# Ben-geometrien er identisk med KiCad 10-bibliotekerne.
# ---------------------------------------------------------------------------

_PIN = '(pin {t} line (at {x} {y} {a}) (length {l}) (name "{n}" (effects (font (size 1.27 1.27)))) (number "{u}" (effects (font (size 1.27 1.27)))))'


def _fb(name: str, ref: str, graphics: str, pins: List[Tuple], power: bool = False, ref_at="2.54 0", val_at="-2.54 0") -> str:
    """Bygger et kompakt reservesymbol."""
    short = name.split(":", 1)[1]
    pin_txt = " ".join(_PIN.format(t=t, x=x, y=y, a=a, l=l, n=n, u=u) for (u, n, t, x, y, a, l) in pins)
    pw = "(power) " if power else ""
    hide_ref = " (hide yes)" if power else ""
    return (
        f'(symbol "{name}" {pw}(pin_names (offset 0)) (exclude_from_sim no) (in_bom {"no" if power else "yes"}) (on_board yes)'
        f' (property "Reference" "{ref}" (at {ref_at} 0) (effects (font (size 1.27 1.27)){hide_ref}))'
        f' (property "Value" "{short}" (at {val_at} 0) (effects (font (size 1.27 1.27))))'
        f' (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))'
        f' (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))'
        f' (symbol "{short}_0_1" {graphics})'
        f' (symbol "{short}_1_1" {pin_txt}))'
    )


_RECT_V = '(rectangle (start -1.016 -2.54) (end 1.016 2.54) (stroke (width 0.254) (type default)) (fill (type none)))'
FALLBACK_SYMBOLS: Dict[str, str] = {
    "Device:R": _fb("Device:R", "R", _RECT_V, [("1", "~", "passive", 0, 3.81, 270, 1.27), ("2", "~", "passive", 0, -3.81, 90, 1.27)]),
    "Device:L": _fb("Device:L", "L", _RECT_V.replace("none", "outline"), [("1", "1", "passive", 0, 3.81, 270, 1.27), ("2", "2", "passive", 0, -3.81, 90, 1.27)]),
    "Device:C": _fb("Device:C", "C",
                    '(polyline (pts (xy -2.032 -0.762) (xy 2.032 -0.762)) (stroke (width 0.508) (type default)) (fill (type none)))'
                    ' (polyline (pts (xy -2.032 0.762) (xy 2.032 0.762)) (stroke (width 0.508) (type default)) (fill (type none)))',
                    [("1", "~", "passive", 0, 3.81, 270, 3.048), ("2", "~", "passive", 0, -3.81, 90, 3.048)]),
    "Device:D": _fb("Device:D", "D",
                    '(polyline (pts (xy -1.27 1.27) (xy -1.27 -1.27)) (stroke (width 0.254) (type default)) (fill (type none)))'
                    ' (polyline (pts (xy 1.27 1.27) (xy 1.27 -1.27) (xy -1.27 0) (xy 1.27 1.27)) (stroke (width 0.254) (type default)) (fill (type none)))',
                    [("1", "K", "passive", -3.81, 0, 0, 2.54), ("2", "A", "passive", 3.81, 0, 180, 2.54)], ref_at="0 2.54", val_at="0 -2.54"),
    "Device:Lamp": _fb("Device:Lamp", "LA",
                       '(circle (center 0 0) (radius 2.54) (stroke (width 0.254) (type default)) (fill (type none)))'
                       ' (polyline (pts (xy -1.796 -1.796) (xy 1.796 1.796)) (stroke (width 0.254) (type default)) (fill (type none)))'
                       ' (polyline (pts (xy -1.796 1.796) (xy 1.796 -1.796)) (stroke (width 0.254) (type default)) (fill (type none)))',
                       [("1", "-", "passive", 0, -5.08, 90, 2.54), ("2", "+", "passive", 0, 5.08, 270, 2.54)], ref_at="3.81 1.27", val_at="3.81 -1.27"),
    "Simulation_SPICE:VDC": _fb("Simulation_SPICE:VDC", "V",
                                '(circle (center 0 0) (radius 2.54) (stroke (width 0.254) (type default)) (fill (type none)))',
                                [("1", "~", "passive", 0, 5.08, 270, 2.54), ("2", "~", "passive", 0, -5.08, 90, 2.54)], ref_at="3.81 1.27", val_at="3.81 -1.27"),
    "Simulation_SPICE:OPAMP": _fb("Simulation_SPICE:OPAMP", "U",
                                  '(polyline (pts (xy -5.08 5.08) (xy 5.08 0) (xy -5.08 -5.08) (xy -5.08 5.08)) (stroke (width 0.254) (type default)) (fill (type background)))',
                                  [("1", "+", "input", -7.62, 2.54, 0, 2.54), ("2", "-", "input", -7.62, -2.54, 0, 2.54),
                                   ("3", "V+", "power_in", -2.54, 7.62, 270, 3.81), ("4", "V-", "power_in", -2.54, -7.62, 90, 3.81),
                                   ("5", "~", "output", 7.62, 0, 180, 2.54)], ref_at="5.08 5.08", val_at="5.08 -5.08"),
    "power:GND": _fb("power:GND", "#PWR",
                     '(polyline (pts (xy 0 0) (xy 0 -1.27) (xy 1.27 -1.27) (xy 0 -2.54) (xy -1.27 -1.27) (xy 0 -1.27)) (stroke (width 0) (type default)) (fill (type none)))',
                     [("1", "~", "power_in", 0, 0, 270, 0)], power=True, ref_at="0 -6.35", val_at="0 -3.81"),
    "power:VCC": _fb("power:VCC", "#PWR",
                     '(polyline (pts (xy -0.762 1.27) (xy 0 2.54) (xy 0.762 1.27)) (stroke (width 0) (type default)) (fill (type none)))'
                     ' (polyline (pts (xy 0 0) (xy 0 2.54)) (stroke (width 0) (type default)) (fill (type none)))',
                     [("1", "~", "power_in", 0, 0, 90, 0)], power=True, ref_at="0 -3.81", val_at="0 3.81"),
    "power:VEE": _fb("power:VEE", "#PWR",
                     '(polyline (pts (xy -0.762 1.27) (xy 0 2.54) (xy 0.762 1.27)) (stroke (width 0) (type default)) (fill (type none)))'
                     ' (polyline (pts (xy 0 0) (xy 0 2.54)) (stroke (width 0) (type default)) (fill (type none)))',
                     [("1", "~", "power_in", 0, 0, 90, 0)], power=True, ref_at="0 -3.81", val_at="0 3.81"),
    "power:PWR_FLAG": _fb("power:PWR_FLAG", "#FLG",
                          '(polyline (pts (xy 0 0) (xy 0 1.27) (xy -1.016 1.905) (xy 0 2.54) (xy 1.016 1.905) (xy 0 1.27)) (stroke (width 0) (type default)) (fill (type none)))',
                          [("1", "~", "power_out", 0, 0, 90, 0)], power=True, ref_at="0 1.905", val_at="0 3.81"),
}


def make_generic_symbol(lib_id: str, pin_names: List[str]) -> str:
    """
    Genererer et gitterkorrekt boks-symbol med navngivne ben (venstre halvdel
    først, resten til højre). Bruges for typer uden KiCad-standardsymbol.
    """
    n = max(1, len(pin_names))
    left = (n + 1) // 2
    right = n - left
    rows = max(left, right, 1)
    pitch = 2.54
    longest = max((len(x) for x in pin_names), default=1)
    half_w = max(5.08, snap(longest * 0.9 + 1.27, 2.54))
    half_h = snap(rows * pitch / 2.0 + 1.27, 2.54)
    top_y = snap((rows - 1) * pitch / 2.0, GRID_MM)
    pins: List[Tuple] = []
    for i in range(n):
        name = pin_names[i] if i < len(pin_names) else str(i + 1)
        if i < left:
            pins.append((str(i + 1), name, "passive", -(half_w + 2.54), snap(top_y - i * pitch), 0, 2.54))
        else:
            j = i - left
            pins.append((str(i + 1), name, "passive", half_w + 2.54, snap(top_y - j * pitch), 180, 2.54))
    gfx = (f'(rectangle (start {fmt_num(-half_w)} {fmt_num(half_h)}) (end {fmt_num(half_w)} {fmt_num(-half_h)})'
           f' (stroke (width 0.254) (type default)) (fill (type background)))')
    return _fb(lib_id, "U", gfx, pins, ref_at=f"0 {fmt_num(half_h + 1.905)}", val_at=f"0 {fmt_num(-(half_h + 1.905))}")


# ---------------------------------------------------------------------------
# Symbolbibliotek
# ---------------------------------------------------------------------------

def find_kicad_symbol_dir(explicit: Optional[str] = None) -> Optional[str]:
    """Finder KiCads standard-symbolmappe (miljøvariabler, derefter typiske stier)."""
    cands: List[str] = []
    if explicit:
        cands.append(explicit)
    for var in ("KICAD10_SYMBOL_DIR", "KICAD9_SYMBOL_DIR", "KICAD8_SYMBOL_DIR", "KICAD_SYMBOL_DIR"):
        if os.environ.get(var):
            cands.append(os.environ[var])
    for ver in ("10.0", "10.99", "9.0", "8.0"):
        cands.append(rf"C:\Program Files\KiCad\{ver}\share\kicad\symbols")
    cands += ["/usr/share/kicad/symbols", "/usr/local/share/kicad/symbols",
              "/Applications/KiCad/KiCad.app/Contents/SharedSupport/symbols",
              os.path.expanduser("~/.local/share/kicad/symbols")]
    for c in cands:
        if c and os.path.isdir(c) and (os.path.exists(os.path.join(c, "Device.kicad_sym"))
                                       or os.path.isdir(os.path.join(c, "Device.kicad_symdir"))):
            return c
    return None


class SymbolLibrary:
    """Indlæser, flader ud og analyserer symboler fra KiCad-bibliotekerne."""

    def __init__(self, symbol_dir: Optional[str] = None) -> None:
        self.symbol_dir = find_kicad_symbol_dir(symbol_dir)
        self._file_cache: Dict[str, str] = {}
        self._cache: Dict[str, LibSymbol] = {}
        self._custom: Dict[str, str] = {}
        self.warnings: List[str] = []
        self.custom_nick = "spice2kicad"     # biblioteksnavn for genererede symboler

    def custom_ids(self) -> List[str]:
        """Lib-id'er for alle genererede (ikke-standard) symboler."""
        return sorted(self._custom)

    def write_project_library(self, out_dir: str) -> Optional[str]:
        """
        Skriver de genererede symboler til '<nick>.kicad_sym' og registrerer
        biblioteket i projektets sym-lib-table (${KIPRJMOD}), så KiCad finder
        dem og ERC ikke melder 'bibliotek mangler'. Eksisterende tabelposter bevares.
        """
        ids = self.custom_ids()
        if not ids:
            return None
        lib_file = os.path.join(out_dir, f"{self.custom_nick}.kicad_sym")
        parts = [f'(kicad_symbol_lib (version 20251024) (generator "spice_to_kicad10_universal") (generator_version "{KICAD_GENERATOR_VERSION}")']
        for lid in ids:
            node = sexpr_parse(self._custom[lid])[0]
            node[1] = q(lid.split(":", 1)[1])
            parts.append("  " + sexpr_dump(node))
        with open(lib_file, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(parts) + "\n)\n")
        table = os.path.join(out_dir, "sym-lib-table")
        entry = (f'  (lib (name "{self.custom_nick}") (type "KiCad") (uri "${{KIPRJMOD}}/{self.custom_nick}.kicad_sym")'
                 f' (options "") (descr "Genererede symboler fra spice_to_kicad10_universal"))')
        if os.path.exists(table):
            with open(table, "r", encoding="utf-8") as f:
                txt = f.read()
            if f'(name "{self.custom_nick}")' not in txt:
                txt = txt.rstrip().rstrip(")").rstrip() + "\n" + entry + "\n)\n"
                with open(table, "w", encoding="utf-8", newline="\n") as f:
                    f.write(txt)
        else:
            with open(table, "w", encoding="utf-8", newline="\n") as f:
                f.write("(sym_lib_table\n  (version 7)\n" + entry + "\n)\n")
        return lib_file

    # -- rå indlæsning ------------------------------------------------------
    def _lib_text(self, lib: str) -> Optional[str]:
        if not self.symbol_dir:
            return None
        if lib not in self._file_cache:
            path = os.path.join(self.symbol_dir, lib + ".kicad_sym")
            txt = ""
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    txt = f.read()
            self._file_cache[lib] = txt
        return self._file_cache[lib] or None

    def _raw_symbol(self, lib: str, name: str) -> Optional[list]:
        txt = self._lib_text(lib)
        sub = _extract_symbol_text(txt, name) if txt else None
        if sub is None and self.symbol_dir:
            # KiCad 10 kan også gemme biblioteker som mappe med én fil pr. symbol.
            p = os.path.join(self.symbol_dir, lib + ".kicad_symdir", name + ".kicad_sym")
            if os.path.exists(p):
                with open(p, "r", encoding="utf-8") as f:
                    sub = _extract_symbol_text(f.read(), name)
        if sub is None:
            return None
        node = sexpr_parse(sub)[0]
        return self._flatten(lib, node)

    def _flatten(self, lib: str, node: list) -> list:
        """Opløser (extends "Base") til et selvstændigt symbol, som lib_symbols kræver."""
        ext = _child(node, "extends")
        if not ext:
            return node
        base = self._raw_symbol(lib, unq(ext[1]))
        if base is None:
            raise KeyError(f"Basissymbol '{unq(ext[1])}' mangler for '{unq(node[1])}'.")
        name, base_name = unq(node[1]), unq(base[1])
        props = {unq(c[1]): c for c in _children(node, "property")}
        out: list = ["symbol", node[1]]
        for c in base[2:]:
            if isinstance(c, list) and c and c[0] == "property" and unq(c[1]) in props:
                out.append(props.pop(unq(c[1])))
            elif isinstance(c, list) and c and c[0] == "symbol":
                sub_name = unq(c[1])
                if sub_name.startswith(base_name + "_"):
                    sub_name = name + sub_name[len(base_name):]
                out.append(["symbol", q(sub_name)] + c[2:])
            else:
                out.append(c)
        out.extend(props.values())
        return out

    # -- offentlig grænseflade ---------------------------------------------
    def has(self, lib_id: str) -> bool:
        """Sand hvis symbolet findes i KiCad-biblioteket eller som reserve/specialsymbol."""
        try:
            self.get(lib_id)
            return True
        except KeyError:
            return False

    def add_custom(self, lib_id: str, sexpr_text: str) -> None:
        """Registrerer et genereret specialsymbol."""
        self._custom[lib_id] = sexpr_text

    def get(self, lib_id: str) -> LibSymbol:
        """Returnerer et analyseret symbol (KiCad-bibliotek > reserve > specialsymbol)."""
        if lib_id in self._cache:
            return self._cache[lib_id]
        lib, name = lib_id.split(":", 1)
        node: Optional[list] = None
        from_lib = False
        if lib_id not in self._custom:
            node = self._raw_symbol(lib, name)
            from_lib = node is not None
        if node is None:
            text = self._custom.get(lib_id) or FALLBACK_SYMBOLS.get(lib_id)
            if text is None:
                raise KeyError(lib_id)
            node = sexpr_parse(text)[0]
            if lib_id in FALLBACK_SYMBOLS:
                self.warnings.append(f"'{lib_id}' ikke fundet i KiCad-biblioteket – indlejret reservesymbol brugt.")
        sym = self._analyse(lib_id, node, from_lib)
        self._cache[lib_id] = sym
        return sym

    @staticmethod
    def _analyse(lib_id: str, node: list, from_lib: bool) -> LibSymbol:
        """Udtrækker ben, afgrænsning og feltpositioner fra et symbol."""
        pins: List[LibPin] = []
        gx: List[float] = []
        gy: List[float] = []
        px: List[float] = []
        py: List[float] = []

        def nums(lst: list) -> List[float]:
            return [float(v) for v in lst[1:3]]

        for sub in _children(node, "symbol"):
            m = re.search(r"_(\d+)_(\d+)$", unq(sub[1]))
            unit, style = (int(m.group(1)), int(m.group(2))) if m else (1, 1)
            if unit not in (0, 1) or style not in (0, 1):
                continue
            for el in sub:
                if not isinstance(el, list) or not el:
                    continue
                kind = el[0]
                if kind == "pin":
                    at = _child(el, "at")
                    ln = _child(el, "length")
                    nm = _child(el, "name")
                    nu = _child(el, "number")
                    x, y = float(at[1]), float(at[2])
                    a = int(float(at[3])) if len(at) > 3 else 0
                    length = float(ln[1]) if ln else 0.0
                    pins.append(LibPin(unq(nu[1]) if nu else "", unq(nm[1]) if nm else "", el[1], x, y, a, length))
                    px += [x, x + length * math.cos(math.radians(a))]
                    py += [y, y + length * math.sin(math.radians(a))]
                elif kind == "rectangle":
                    for key in ("start", "end"):
                        c = _child(el, key)
                        if c:
                            gx.append(float(c[1]))
                            gy.append(float(c[2]))
                elif kind in ("polyline", "bezier"):
                    pts = _child(el, "pts")
                    for xy in _children(pts or [], "xy"):
                        gx.append(float(xy[1]))
                        gy.append(float(xy[2]))
                elif kind == "circle":
                    c = _child(el, "center")
                    r = _child(el, "radius")
                    if c and r:
                        cx, cy, rr = float(c[1]), float(c[2]), float(r[1])
                        gx += [cx - rr, cx + rr]
                        gy += [cy - rr, cy + rr]
                elif kind == "arc":
                    for key in ("start", "mid", "end"):
                        c = _child(el, key)
                        if c:
                            gx.append(float(c[1]))
                            gy.append(float(c[2]))
        if not gx:
            gx, gy = [0.0], [0.0]
        body = (min(gx), min(gy), max(gx), max(gy))
        allx, ally = gx + px, gy + py
        full = (min(allx), min(ally), max(allx), max(ally))

        def prop_at(name: str) -> Tuple[float, float]:
            for pr in _children(node, "property"):
                if unq(pr[1]) == name:
                    at = _child(pr, "at")
                    if at:
                        return float(at[1]), float(at[2])
            return 0.0, 0.0

        is_power = _child(node, "power") is not None
        emb = list(node)
        emb[1] = q(lib_id)
        return LibSymbol(lib_id, sexpr_dump(emb), pins, body, full, prop_at("Reference"), prop_at("Value"), is_power, from_lib)


# ---------------------------------------------------------------------------
# Symbolvalg og ben-tildeling pr. SPICE-elementtype
# ---------------------------------------------------------------------------

OPAMP_PIN_CLASSES = {
    "in+": {"inp", "in+", "+", "noninv", "inplus", "ip", "+in", "ni", "pos", "vinp", "in_p"},
    "in-": {"inn", "in-", "-", "inv", "inminus", "im", "-in", "neg", "vinn", "in_n"},
    "v+": {"vdd", "vcc", "v+", "vp", "vcc+", "vs+", "vpos", "+v", "vsp", "vplus"},
    "v-": {"vss", "vee", "v-", "vn", "vs-", "vneg", "-v", "gnd", "vsn", "vminus"},
    "out": {"out", "output", "o", "vout", "y", "vo"},
}
OPAMP_NAME_HINTS = ("opamp", "op_amp", "mcp6", "tl07", "tl08", "lm358", "lm324", "ne5532", "opa", "ad8", "lt1", "lmv", "ua741", "741")


def _opamp_order(comp: SpiceComponent) -> Optional[List[int]]:
    """
    Returnerer node-indekser i rækkefølgen [in+, in-, v+, v-, out] hvis
    elementet er en 5-benet op-amp; ellers None.
    """
    if comp.comp_type != "X" or len(comp.nodes) != 5:
        return None
    if comp.pin_names:
        order: Dict[str, int] = {}
        for i, nm in enumerate(comp.pin_names):
            for cls, names in OPAMP_PIN_CLASSES.items():
                if nm.lower() in names and cls not in order:
                    order[cls] = i
                    break
        if len(order) == 5:
            return [order[k] for k in ("in+", "in-", "v+", "v-", "out")]
    if any(h in comp.value.lower() for h in OPAMP_NAME_HINTS):
        return [0, 1, 2, 3, 4]       # LTspice/PSpice-konvention: in+ in- v+ v- out
    return None


def _model_type(models: Dict[str, str], model: str) -> str:
    """Slår en modeltype op (NPN, PNP, NMOS, PMOS, NJF, PJF, VDMOS ...)."""
    return models.get(model.lower(), "")


def select_symbol(comp: SpiceComponent, result: ParseResult, lib: SymbolLibrary) -> Tuple[str, Dict[str, str], Dict[str, str], str, bool, bool]:
    """
    Vælger KiCad-symbol og tildeler hver SPICE-knude til et ben.
    Returnerer (lib_id, {ben_nummer: knude}, ekstra_felter, vist_værdi, kan_roteres, er_opamp).
    """
    t = comp.comp_type
    n = comp.nodes
    extra: Dict[str, str] = {"Spice_Line": comp.raw_line}
    value = comp.value

    def by_names(lib_id: str, pairs: Sequence[Tuple[Sequence[str], str]]) -> Optional[Dict[str, str]]:
        if not lib.has(lib_id):
            return None
        sym = lib.get(lib_id)
        out: Dict[str, str] = {}
        for names, node in pairs:
            pin = next((p for p in sym.pins if p.name.upper() in {x.upper() for x in names} and p.number not in out), None)
            if pin is None:
                return None
            out[pin.number] = node
        return out if len(out) == len(sym.pins) else None

    def by_numbers(lib_id: str, nodes: Sequence[str]) -> Optional[Dict[str, str]]:
        if not lib.has(lib_id):
            return None
        sym = lib.get(lib_id)
        nums = {p.number for p in sym.pins}
        out = {str(i + 1): nd for i, nd in enumerate(nodes)}
        return out if set(out) == nums else None

    def short(v: str, maxlen: int = 28) -> str:
        return v if len(v) <= maxlen else v[: maxlen - 1] + "…"

    mapping: Optional[Dict[str, str]] = None
    lib_id = ""
    orientable = True
    is_opamp = False

    if t == "R":
        lib_id, mapping = "Device:R", by_numbers("Device:R", n)
    elif t == "C":
        lib_id, mapping = "Device:C", by_numbers("Device:C", n)
    elif t == "L":
        lib_id, mapping = "Device:L", by_numbers("Device:L", n)
        for kref, inds, kval in result.couplings:
            if comp.ref.upper() in (i.upper() for i in inds):
                extra["Spice_Coupling"] = f"{kref} {' '.join(inds)} {kval}"
    elif t == "D":
        lib_id, mapping = "Device:D", by_names("Device:D", [(("A",), n[0]), (("K",), n[1])])
    elif t in ("V", "I"):
        kind = value.split("(")[0].split()[-1].upper() if value else "DC"
        prefix = "V" if t == "V" else "I"
        cand = {"SIN": "SIN", "PULSE": "PULSE", "PWL": "PWL", "EXP": "EXP", "SFFM": "SFFM", "AM": "AM"}
        lib_id = f"Simulation_SPICE:{prefix}{cand.get(kind, 'DC')}"
        mapping = by_numbers(lib_id, n)
        if mapping is None:
            lib_id = f"Simulation_SPICE:{prefix}DC"
            mapping = by_numbers(lib_id, n)
        m = re.match(r"^(?:dc\s+)?([+-]?[\d.]+(?:e[+-]?\d+)?[a-z]*)$", value.strip(), re.IGNORECASE)
        if m:
            extra.update({"Sim.Device": prefix, "Sim.Type": "DC", "Sim.Params": f"dc={m.group(1)}", "Sim.Pins": "1=+ 2=-"})
        value = short(value)
    elif t == "B":
        name = (comp.ref + " " + value).lower()
        if any(k in name for k in ("lamp", "bulb", "paere", "pære", "glød")):
            lib_id, mapping = "Device:Lamp", by_names("Device:Lamp", [(("+",), n[0]), (("-",), n[1])])
            value = "Lamp"
        else:
            lib_id, mapping = "Simulation_SPICE:BSOURCE", by_numbers("Simulation_SPICE:BSOURCE", n)
            extra.update({"Sim.Device": "SPICE", "Sim.Params": f'type="B" model="{comp.value}"', "Sim.Pins": "1=N+ 2=N-"})
            value = short(comp.value)
    elif t in ("E", "G"):
        if len(n) == 4:
            lib_id = f"Simulation_SPICE:{t}SOURCE"
            mapping = by_numbers(lib_id, n)
            extra.update({"Sim.Device": "SPICE", "Sim.Params": f'type="{t}" model="{comp.value}"'})
        else:
            lib_id, mapping = "Simulation_SPICE:BSOURCE", by_numbers("Simulation_SPICE:BSOURCE", n)
        value = short(f"{t}: {comp.value}")
    elif t in ("F", "H"):
        lib_id, mapping = "Simulation_SPICE:BSOURCE", by_numbers("Simulation_SPICE:BSOURCE", n)
        value = short(f"{t}: {comp.value}")
    elif t == "Q":
        mt = _model_type(result.models, value)
        pol = "PNP" if (mt in ("PNP", "LPNP") or (not mt and "pnp" in value.lower())) else "NPN"
        if len(n) == 3:
            # Device:Q_NPN/Q_PNP har passive C/E-ben (ERC-kompatible med PWR_FLAG);
            # Simulation_SPICE-varianten (open collector/emitter) er reserve.
            for cand_id in (f"Device:Q_{pol}", f"Simulation_SPICE:{pol}"):
                lib_id = cand_id
                mapping = by_names(lib_id, [(("C",), n[0]), (("B",), n[1]), (("E",), n[2])])
                if mapping:
                    break
        else:
            lib_id = f"Simulation_SPICE:{pol}_Substrate"
            mapping = by_names(lib_id, [(("C",), n[0]), (("B",), n[1]), (("E",), n[2]), (("Substrate", "S"), n[3])])
        orientable = False
    elif t == "M":
        mt = _model_type(result.models, value)
        pchan = mt == "PMOS" or (mt == "VDMOS" and "pchan" in comp.raw_line.lower()) or (not mt and "pmos" in value.lower())
        pol = "PMOS" if pchan else "NMOS"
        if len(n) == 3 or (len(n) == 4 and n[3] == n[2]):
            lib_id = f"Simulation_SPICE:{pol}"
            mapping = by_names(lib_id, [(("D",), n[0]), (("G",), n[1]), (("S",), n[2])])
        else:
            lib_id = f"Simulation_SPICE:{pol}_Substrate"
            mapping = by_names(lib_id, [(("D",), n[0]), (("G",), n[1]), (("S",), n[2]), (("Bulk", "B"), n[3])])
        orientable = False
    elif t == "J":
        mt = _model_type(result.models, value)
        pol = "PJFET" if (mt == "PJF" or (not mt and "pjf" in value.lower())) else "NJFET"
        lib_id = f"Simulation_SPICE:{pol}"
        mapping = by_names(lib_id, [(("D",), n[0]), (("G",), n[1]), (("S",), n[2])])
        orientable = False
    elif t == "S":
        lib_id, mapping = "Simulation_SPICE:SWITCH", by_numbers("Simulation_SPICE:SWITCH", n)
        orientable = False
    elif t == "T":
        lib_id, mapping = "Simulation_SPICE:TLINE", by_numbers("Simulation_SPICE:TLINE", n)
        orientable = False
        value = short(value)
    elif t == "X":
        order = _opamp_order(comp)
        if order is not None:
            lib_id = "Simulation_SPICE:OPAMP"
            mapping = by_numbers(lib_id, [n[i] for i in order])
            orientable = False
            is_opamp = mapping is not None

    if mapping is None:
        # Generisk boks-symbol med korrekt antal navngivne ben.
        names = comp.pin_names or {
            "Z": ["D", "G", "S"], "J": ["D", "G", "S"], "Q": ["C", "B", "E", "S"], "M": ["D", "G", "S", "B"],
            "S": ["N+", "N-", "C+", "C-"], "T": ["A+", "A-", "B+", "B-"], "E": ["N+", "N-", "C+", "C-"],
            "G": ["N+", "N-", "C+", "C-"],
        }.get(t, [])
        names = [names[i] if i < len(names) else str(i + 1) for i in range(len(n))]
        safe = re.sub(r"[^A-Za-z0-9_]", "_", value if t == "X" else t.replace("?", "UNK"))[:24] or "BOX"
        lib_id = f"{lib.custom_nick}:{safe}_{len(n)}P"
        if lib_id not in lib._custom:
            lib.add_custom(lib_id, make_generic_symbol(lib_id, names))
        mapping = {str(i + 1): nd for i, nd in enumerate(n)}
        orientable = False
        value = short(value)
    return lib_id, mapping, extra, value, orientable, is_opamp


# ---------------------------------------------------------------------------
# A*-gitter og router
# ---------------------------------------------------------------------------

class RoutingGrid:
    """Gittertilstand: spærrede celler, ben, wires (pr. net og akse) og knudepunkter."""

    def __init__(self) -> None:
        self.blocked: Set[GridPt] = set()
        self.near: Set[GridPt] = set()
        self.pins: Dict[GridPt, str] = {}
        self.wires: Dict[GridPt, Dict[str, Set[str]]] = {}
        self.points: Dict[GridPt, Set[str]] = {}       # ender/knæk pr. net (må ikke krydses)

    def block_rect_mm(self, x0: float, y0: float, x1: float, y1: float, margin: float = 0.0, mark_near: bool = True) -> None:
        """Spærrer alle gitterpunkter inden for et mm-rektangel (+ margen)."""
        for c in rect_cells(x0 - margin, y0 - margin, x1 + margin, y1 + margin):
            self.blocked.add(c)
        if mark_near:
            gx0, gy0, gx1, gy1 = rect_bounds_g(x0 - margin, y0 - margin, x1 + margin, y1 + margin)
            for x in range(gx0 - 1, gx1 + 2):
                self.near.add((x, gy0 - 1))
                self.near.add((x, gy1 + 1))
            for y in range(gy0 - 1, gy1 + 2):
                self.near.add((gx0 - 1, y))
                self.near.add((gx1 + 1, y))

    def add_path(self, net: str, path: List[GridPt]) -> None:
        """Registrerer en sti (enhedstrin) for et net."""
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

    def snapshot(self):
        """Dyb kopi af hele tilstanden (til rip-up)."""
        return (set(self.blocked), set(self.near), dict(self.pins),
                {c: {n: set(a) for n, a in d.items()} for c, d in self.wires.items()},
                {c: set(s) for c, s in self.points.items()})

    def restore(self, snap_state) -> None:
        """Genskaber en tidligere snapshot."""
        b, nr, p, w, pt = snap_state
        self.blocked, self.near, self.pins = set(b), set(nr), dict(p)
        self.wires = {c: {n: set(a) for n, a in d.items()} for c, d in w.items()}
        self.points = {c: set(s) for c, s in pt.items()}


def rect_bounds_g(x0: float, y0: float, x1: float, y1: float) -> Tuple[int, int, int, int]:
    """Gittergrænser (inklusive) for et mm-rektangel."""
    return (math.ceil(x0 / GRID_MM - 1e-6), math.ceil(y0 / GRID_MM - 1e-6),
            math.floor(x1 / GRID_MM + 1e-6), math.floor(y1 / GRID_MM + 1e-6))


def rect_cells(x0: float, y0: float, x1: float, y1: float) -> List[GridPt]:
    """Alle gitterpunkter inden for et mm-rektangel."""
    gx0, gy0, gx1, gy1 = rect_bounds_g(x0, y0, x1, y1)
    return [(x, y) for x in range(gx0, gx1 + 1) for y in range(gy0, gy1 + 1)]


def astar_route(
    grid: RoutingGrid,
    net: str,
    start: GridPt,
    start_dir: Optional[GridPt],
    goals: Set[GridPt],
    bounds: Tuple[int, int, int, int],
    pin_out_dir: Dict[GridPt, GridPt],
    escape_hard: Optional[Dict[GridPt, str]] = None,
) -> Optional[List[GridPt]]:
    """
    Ortogonal A* fra et ben til et eksisterende træ (goals) for samme net.
    Tilstanden er (celle, ankomstretning), så knæk kan straffes korrekt.
    Regler: ingen passage gennem spærrede celler eller fremmede ben; et ben
    må kun nås fra dets udadgående retning; et andet bens udgangscelle (cellen
    lige ud for benet) må ikke bruges; fremmede wires må kun krydses
    vinkelret og aldrig i deres knudepunkter; ingen knæk på en krydsning.
    """
    if not goals:
        return None
    mx0 = min(c[0] for c in goals)
    mx1 = max(c[0] for c in goals)
    my0 = min(c[1] for c in goals)
    my1 = max(c[1] for c in goals)

    def heur(c: GridPt) -> int:
        dx = mx0 - c[0] if c[0] < mx0 else (c[0] - mx1 if c[0] > mx1 else 0)
        dy = my0 - c[1] if c[1] < my0 else (c[1] - my1 if c[1] > my1 else 0)
        return dx + dy

    open_heap: List = []
    best_g: Dict = {}
    parent: Dict = {}
    cnt = 0
    for d in ([start_dir] if start_dir else DIRS):
        st = (start, None, d)
        best_g[st] = 0.0
        heapq.heappush(open_heap, (heur(start), cnt, 0.0, st))
        cnt += 1

    expansions = 0
    while open_heap:
        _, _, g_cost, st = heapq.heappop(open_heap)
        if best_g.get(st, math.inf) < g_cost:
            continue
        expansions += 1
        if expansions > ASTAR_MAX_EXPANSIONS:
            return None
        c, arr_dir, forced_dir = st
        if arr_dir is not None and c in goals:
            path = [c]
            cur = st
            while cur in parent:
                cur = parent[cur]
                path.append(cur[0])
            return path[::-1]

        crossing = arr_dir is not None and c in grid.wires and any(k != net for k in grid.wires[c])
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
            if escape_hard and escape_hard.get(nxt, net) != net:
                continue                                      # andet bens eneste udgang
            foreign = {k: v for k, v in grid.wires.get(nxt, {}).items() if k != net}
            if foreign:
                if nxt in goals:
                    continue
                if any(k in grid.points.get(nxt, ()) for k in foreign):
                    continue
                if any(AXIS[d] in axes for axes in foreign.values()):
                    continue
                step_cost += C_CROSS
            if arr_dir is not None and d != arr_dir:
                step_cost += C_BEND
            if nxt in grid.near:
                step_cost += C_NEAR
            # Undgå at "kramme" en fremmed wire: parallelt forløb i nabocellen straffes.
            ax = AXIS[d]
            for pd in ((d[1], d[0]), (-d[1], -d[0])):
                nb = grid.wires.get((nxt[0] + pd[0], nxt[1] + pd[1]))
                if nb and any(k != net and ax in axes for k, axes in nb.items()):
                    step_cost += C_HUG
                    break
            ng = g_cost + step_cost
            nst = (nxt, d, None)
            if ng < best_g.get(nst, math.inf):
                best_g[nst] = ng
                parent[nst] = st
                heapq.heappush(open_heap, (ng + heur(nxt), cnt, ng, nst))
                cnt += 1
    return None


# ---------------------------------------------------------------------------
# Skematik-bygger
# ---------------------------------------------------------------------------

@dataclass
class PowerSym:
    """Et placeret power-symbol eller PWR_FLAG."""
    lib_id: str
    pt: GridPt
    net: str
    value: str
    angle: int = 0
    hide_value: bool = False


@dataclass
class NetLabel:
    """En placeret net-label (anker ligger altid på en wire af samme net)."""
    net: str
    pt: GridPt
    angle: int


class UniversalProBuilder:
    """Bygger et KiCad 10-diagram fra et ParseResult."""

    def __init__(self, project_name: str, max_per_col: int = 3, use_global_labels: bool = False,
                 symbol_dir: Optional[str] = None) -> None:
        self.project_name = project_name
        self.max_per_col = max(1, int(max_per_col))
        self.use_global_labels = use_global_labels
        self.lib = SymbolLibrary(symbol_dir)
        self.lib.custom_nick = (re.sub(r"[^A-Za-z0-9_]", "_", project_name) or "proj") + "_spice"
        self.paper = "A3"
        self.root_uuid = new_uuid()
        self.placed: List[PlacedComp] = []
        self.blocks: List[List[PlacedComp]] = []
        self.block_cols: List[List[List[PlacedComp]]] = []
        self.block_frames: List[Tuple[float, float, float, float, str]] = []
        self.force_power_label: Set[str] = set()                 # forsyningsnet der fik label-nødløsning
        self.erc_report: Optional[Dict[str, object]] = None      # kicad-cli ERC (sættes af convert)
        self.truth_report: Optional[Dict[str, object]] = None    # KiCad-netliste + label-revision
        self.grid = RoutingGrid()
        self.pin_out_dir: Dict[GridPt, GridPt] = {}
        self.escape_cells: Dict[GridPt, str] = {}
        self.escape_hard: Dict[GridPt, str] = {}                 # første celle ud for hvert ben (hård spærring)
        self.net_kind: Dict[str, str] = {}
        self.net_pins: Dict[str, List[PlacedPin]] = {}
        self.paths_by_net: Dict[str, List[List[GridPt]]] = {}
        self.segments_by_net: Dict[str, List[Tuple[GridPt, GridPt]]] = {}
        self.junctions: List[GridPt] = []
        self.power_syms: List[PowerSym] = []
        self.flags: List[PowerSym] = []
        self.labels: List[NetLabel] = []
        self.texts: List[Tuple[str, float, float, float]] = []
        self.fallback_notes: List[str] = []
        self.verification_errors: List[str] = []
        self.verification_warnings: List[str] = []
        self.generated_uuids: Set[str] = {self.root_uuid}
        self.force_label_nets: Set[str] = set()

    def _uid(self) -> str:
        u = new_uuid()
        self.generated_uuids.add(u)
        return u

    # ------------------------------------------------------------------
    # 1. Komponenter og netklasser
    # ------------------------------------------------------------------
    def _build_placed_comps(self, result: ParseResult) -> None:
        """Vælger symbol og opretter ben for hver komponent."""
        for comp in result.components:
            lib_id, mapping, extra, disp, orientable, is_opamp = select_symbol(comp, result, self.lib)
            sym = self.lib.get(lib_id)
            pins = [PlacedPin(lp.number, mapping[lp.number], lp) for lp in sym.pins]
            pc = PlacedComp(comp, sym, disp, pins, extra, orientable, is_opamp)
            pc.apply_orientation(0)
            self.placed.append(pc)
        for pc in self.placed:
            for p in pc.pins:
                self.net_pins.setdefault(p.node, []).append(p)

    def _classify_nets(self) -> None:
        """
        Bestemmer hvordan hvert net tegnes:
          gnd/pos/neg/ref -> power-symboler ved hvert ben (+ én PWR_FLAG),
          sig             -> ægte A*-routede wires,
          lbl             -> korte stubbe med net-labels (forsyningsnet der drives
                             af et udgangsben, f.eks. en bufret virtuel stel, og
                             som derfor ikke må have power-symbol/PWR_FLAG).
        Signalnet der forsyner et power_in-ben opgraderes til forsyningsnet.
        """
        for net, pins in self.net_pins.items():
            kind = base_net_kind(net)
            types = {p.lib_pin.etype for p in pins}
            if kind == "sig" and "power_in" in types:
                names = {p.lib_pin.name.upper() for p in pins if p.lib_pin.etype == "power_in"}
                kind = "neg" if names & {"V-", "VSS", "VEE", "VNEG"} else "pos"
            if kind in ("pos", "neg", "ref", "gnd") and types & {"output", "tri_state", "power_out"}:
                kind = "lbl"
            self.net_kind[net] = kind

    def _is_routed(self, node: str) -> bool:
        return self.net_kind.get(node, "sig") == "sig"

    # ------------------------------------------------------------------
    # 2. Blokke og placering
    # ------------------------------------------------------------------
    def _partition_blocks(self) -> None:
        """Forsyningsblok (kun forsyningsnet) + sammenhængende signalblokke (størst først)."""
        power_only = [pc for pc in self.placed if not any(self._is_routed(p.node) for p in pc.pins)]
        signal_pcs = [pc for pc in self.placed if pc not in power_only]
        adj = self._adjacency(signal_pcs)
        id_map = {id(pc): pc for pc in signal_pcs}
        visited: Set[int] = set()
        groups: List[List[PlacedComp]] = []
        for pc in signal_pcs:
            if id(pc) in visited:
                continue
            grp: List[PlacedComp] = []
            queue = [id(pc)]
            visited.add(id(pc))
            while queue:
                cur = queue.pop(0)
                grp.append(id_map[cur])
                for nxt in sorted(adj[cur], key=lambda i: id_map[i].comp.ref):
                    if nxt not in visited:
                        visited.add(nxt)
                        queue.append(nxt)
            groups.append(grp)
        groups.sort(key=lambda g: -len(g))
        self.blocks = ([power_only] if power_only else []) + groups

    def _adjacency(self, pcs: List[PlacedComp]) -> Dict[int, Set[int]]:
        """Naboskab via routede signalnet."""
        node_to: Dict[str, List[PlacedComp]] = {}
        for pc in pcs:
            for p in pc.pins:
                if self._is_routed(p.node):
                    node_to.setdefault(p.node, []).append(pc)
        adj: Dict[int, Set[int]] = {id(pc): set() for pc in pcs}
        for grp in node_to.values():
            for a in grp:
                for b in grp:
                    if a is not b:
                        adj[id(a)].add(id(b))
        return adj

    def _comp_height_g(self, pc: PlacedComp) -> int:
        """Lodret pladsbehov (gitter) inkl. power-symboler og tekst."""
        h = int(math.ceil((pc.full_rel[3] - pc.full_rel[1]) / GRID_MM))
        return max(20, h + 14)

    def _comp_width_g(self, pc: PlacedComp) -> int:
        """Vandret pladsbehov (gitter) inkl. tekst."""
        w = int(math.ceil((pc.full_rel[2] - pc.full_rel[0]) / GRID_MM))
        txt = to_g(max(est_text_w(pc.comp.ref), est_text_w(pc.display_value)))
        return w + txt + 6

    def _initial_layout(self) -> None:
        """Lagdeling (BFS), opdeling i kolonner og barycentersortering pr. blok."""
        x_cur = 24
        y_top = 44
        self.block_cols = []
        for bi, pcs in enumerate(self.blocks):
            adj = self._adjacency(pcs)
            sources = ([pc for pc in pcs if pc.comp.comp_type in ("V", "I")]
                       or [pc for pc in pcs if pc.is_opamp] or pcs[:1])
            layer_map: Dict[int, int] = {}
            queue: List[int] = []
            for s in sources:
                layer_map[id(s)] = 0
                queue.append(id(s))
            while queue:
                cur = queue.pop(0)
                for nxt in adj[cur]:
                    if nxt not in layer_map:
                        layer_map[nxt] = layer_map[cur] + 1
                        queue.append(nxt)
            raw: Dict[int, List[PlacedComp]] = {}
            for pc in pcs:
                raw.setdefault(layer_map.get(id(pc), 0), []).append(pc)
            cols: List[List[PlacedComp]] = []
            for c in sorted(raw):
                cp = sorted(raw[c], key=lambda p: (0 if p.is_opamp else 1, p.comp.ref))
                for i in range(0, len(cp), self.max_per_col):
                    cols.append(cp[i:i + self.max_per_col])
            order = {id(pc): i for col in cols for i, pc in enumerate(col)}
            for pass_i in range(4):
                fwd = pass_i % 2 == 0
                for ci in (range(len(cols)) if fwd else range(len(cols) - 1, -1, -1)):
                    ref_col = ci - 1 if fwd else ci + 1
                    if not (0 <= ref_col < len(cols)):
                        continue
                    ref_ids = {id(p) for p in cols[ref_col]}

                    def bary(pc: PlacedComp) -> float:
                        nb = [order[i] for i in adj[id(pc)] if i in ref_ids]
                        return sum(nb) / len(nb) if nb else float(order[id(pc)])

                    cols[ci].sort(key=lambda p: (bary(p), order[id(p)]))
                    for i, p in enumerate(cols[ci]):
                        order[id(p)] = i
            x_g = x_cur + 12
            for ci, col in enumerate(cols):
                col_w = max(self._comp_width_g(pc) for pc in col)
                y = y_top + 6
                for pc in col:
                    pc.layer = ci
                    pc.block_id = bi
                    pc.ox = x_g
                    pc.oy = y
                    pc.update_abs()
                    y += self._comp_height_g(pc)
                x_g += max(22, col_w + 8)
            self.block_cols.append(cols)
            x_cur = x_g + 4

    def _orient_all(self) -> None:
        """
        Vælger rotation (0/90/180/270) for roterbare komponenter: stelben peger
        ned, forsyningsben op, og signalben peger mod tyngdepunktet af deres naboer.
        """
        for _ in range(2):
            for pc in self.placed:
                if not pc.orientable:
                    continue
                best = None
                for ang, bias in ((0, 0.03), (90, 0.02), (270, 0.01), (180, 0.0)):
                    pc.apply_orientation(ang)
                    score = bias
                    for pin in pc.pins:
                        kind = self.net_kind.get(pin.node, "sig")
                        ox, oy = pin.out_dir
                        if kind in ("gnd", "neg"):
                            score += 3.0 * oy
                        elif kind in ("pos", "ref"):
                            score += -3.0 * oy
                        elif kind == "sig":
                            others = [op for op in self.net_pins.get(pin.node, []) if op not in pc.pins]
                            if not others:
                                continue
                            tx = sum(op.abs_g[0] for op in others) / len(others) - pin.abs_g[0]
                            ty = sum(op.abs_g[1] for op in others) / len(others) - pin.abs_g[1]
                            ln = math.hypot(tx, ty)
                            if ln > 1e-6:
                                score += (ox * tx + oy * ty) / ln
                    if best is None or score > best[0] + 1e-9:
                        best = (score, ang)
                pc.apply_orientation(best[1])

    @staticmethod
    def _pav(desired: List[float], heights: List[float], weights: List[float]) -> List[float]:
        """Pool Adjacent Violators: vægtet median-nær lodret placering uden overlap."""
        off = [0.0]
        for h in heights[:-1]:
            off.append(off[-1] + h)
        z = [d - o for d, o in zip(desired, off)]
        blocks: List[List[float]] = []
        for zi, wi in zip(z, weights):
            blocks.append([zi * wi, wi, 1])
            while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
                s, ww, n = blocks.pop()
                blocks[-1][0] += s
                blocks[-1][1] += ww
                blocks[-1][2] += n
        y: List[float] = []
        for s, ww, n in blocks:
            y += [s / ww] * int(n)
        return [yi + oi for yi, oi in zip(y, off)]

    def _align_columns(self) -> None:
        """Iterativ PAV-justering så forbundne ben flugter vandret (efter orientering)."""
        for cols in self.block_cols:
            y_min = min(pc.oy for col in cols for pc in col)
            for pass_i in range(8):
                fwd = pass_i % 2 == 0
                for ci in (range(len(cols)) if fwd else range(len(cols) - 1, -1, -1)):
                    col = cols[ci]
                    desired, heights, weights = [], [], []
                    for pc in col:
                        cands: List[float] = []
                        for pin in pc.pins:
                            if not self._is_routed(pin.node):
                                continue
                            for op in self.net_pins.get(pin.node, []):
                                other = next(o for o in self.placed if op in o.pins)
                                if other is pc or other.block_id != pc.block_id or other.layer == ci:
                                    continue
                                cands.append(float(other.oy + op.rel_g[1] - pin.rel_g[1]))
                        if cands:
                            cands.sort()
                            desired.append(cands[len(cands) // 2])
                            weights.append(float(len(cands)))
                        else:
                            desired.append(float(pc.oy))
                            weights.append(0.1)
                        heights.append(float(self._comp_height_g(pc)))
                    ys = self._pav(desired, heights, weights)
                    prev = None
                    for pc, yv, hv in zip(col, ys, heights):
                        yt = max(int(round(yv)), y_min)
                        if prev is not None and yt < prev:
                            yt = prev
                        pc.oy = yt
                        pc.update_abs()
                        prev = yt + int(hv)

    def _finalize_frames(self) -> None:
        """Beregner blokrammer ud fra de faktiske komponentudstrækninger."""
        self.block_frames = []
        self.block_frame_of: Dict[int, Tuple[float, float, float, float]] = {}
        for bi, pcs in enumerate(self.blocks):
            if not pcs:
                continue
            x0 = min(to_mm(pc.ox) + pc.full_rel[0] for pc in pcs) - 12.7
            x1 = max(to_mm(pc.ox) + pc.full_rel[2] for pc in pcs) + 15.24
            y0 = min(to_mm(pc.oy) + pc.full_rel[1] for pc in pcs) - 12.7
            y1 = max(to_mm(pc.oy) + pc.full_rel[3] for pc in pcs) + 12.7
            is_pwr = not any(self._is_routed(p.node) for pc in pcs for p in pc.pins)
            title = "Blok: Forsyning & referencer" if is_pwr else f"Blok {bi + 1}: Signalkredsløb ({len(pcs)} komp.)"
            x1 = max(x1, x0 + est_text_w(title, 1.8) + 5.08)     # rammen skal rumme titlen
            self.block_frames.append((snap(x0), snap(y0), snap(x1), snap(y1), title))
            self.block_frame_of[bi] = (snap(x0), snap(y0), snap(x1), snap(y1))

    def _compute_texts(self) -> None:
        """
        Placerer Reference/Value vandret og centreret, så de aldrig ligger oven i
        ben eller wires: lodrette 2-benede komponenter får tekst til højre,
        vandrette over/under, og øvrige symboler øverst til højre eller over/under.
        """
        for pc in self.placed:
            bx0, by0, bx1, by1 = pc.body_rel
            fx0, fy0, fx1, fy1 = pc.full_rel
            wr = est_text_w(pc.comp.ref)
            wv = est_text_w(pc.display_value)
            if len(pc.pins) == 2:
                vertical = pc.pins[0].rel_g[0] == pc.pins[1].rel_g[0]
                if vertical:
                    pc.ref_rel = (snap(bx1 + 1.27) + wr / 2, -1.27)
                    pc.val_rel = (snap(bx1 + 1.27) + wv / 2, 1.27)
                else:
                    pc.ref_rel = (0.0, snap(by0 - 1.905, 0.635))
                    pc.val_rel = (0.0, snap(by1 + 1.905, 0.635))
                continue
            right_free = not any(p.out_dir == (1, 0) and p.rel_g[1] < 0 for p in pc.pins)
            if pc.is_opamp:
                # Over trekantens skrå overkant, til højre for V+-benet og fri af udgangen.
                pc.ref_rel = (1.27 + wr / 2, by0 - 1.27)
                pc.val_rel = (1.27 + wv / 2, by0 + 1.27)
            elif right_free:
                x = snap(bx1 + 1.27)
                pc.ref_rel = (x + wr / 2, by0 + 1.27)
                pc.val_rel = (x + wv / 2, by0 + 3.81)
            else:
                pc.ref_rel = (0.0, fy0 - 1.905)
                pc.val_rel = (0.0, fy1 + 1.905)

    def _choose_paper(self) -> None:
        """Vælger mindste papirformat der rummer alt indhold."""
        xs = [f[2] for f in self.block_frames] + [20.0]
        ys = [f[3] for f in self.block_frames] + [20.0]
        for txt, x, y, sz in self.texts:
            xs.append(x + est_text_w(txt, sz))
            ys.append(y + sz)
        need_w, need_h = max(xs) + 15.0, max(ys) + 15.0
        for name, w, h in PAPER_SIZES:
            if need_w <= w and need_h <= h:
                self.paper = name
                return
        self.paper = "A0"

    # ------------------------------------------------------------------
    # 3. Forhindringer, power-symboler og PWR_FLAG
    # ------------------------------------------------------------------
    def _register_obstacles(self) -> None:
        """Spærrer symbolkroppe (inkl. benlinjer) og tekster; frigiver benspidser."""
        for pc in self.placed:
            ox, oy = to_mm(pc.ox), to_mm(pc.oy)
            x0, y0, x1, y1 = pc.full_rel
            self.grid.block_rect_mm(ox + x0, oy + y0, ox + x1, oy + y1, margin=0.5)
            for txt, (dx, dy) in ((pc.comp.ref, pc.ref_rel), (pc.display_value, pc.val_rel)):
                w = est_text_w(txt)
                self.grid.block_rect_mm(ox + dx - w / 2, oy + dy - 0.9, ox + dx + w / 2, oy + dy + 0.9, margin=0.6, mark_near=False)
        for pc in self.placed:
            for pin in pc.pins:
                self.grid.blocked.discard(pin.abs_g)
                self.grid.pins[pin.abs_g] = pin.node
                self.pin_out_dir[pin.abs_g] = pin.out_dir
                esc_c = (pin.abs_g[0] + pin.out_dir[0], pin.abs_g[1] + pin.out_dir[1])
                self.escape_cells[esc_c] = pin.node
                self.escape_hard[esc_c] = pin.node
                self.grid.blocked.discard(esc_c)
        # Anden celle ud for hvert ben reserveres også (svagt: overskriver intet), så power-
        # symboler og label-stubbe på nabobenene ikke spærrer benets eneste udgang.
        for pc in self.placed:
            for pin in pc.pins:
                c2 = (pin.abs_g[0] + 2 * pin.out_dir[0], pin.abs_g[1] + 2 * pin.out_dir[1])
                if c2 not in self.grid.pins:
                    self.escape_cells.setdefault(c2, pin.node)

    def _cells_free(self, cells: Iterable[GridPt], net: str, allow_own_wire: bool = False) -> bool:
        """Sand hvis cellerne hverken er spærrede, ben, andres udgangsceller eller wires."""
        for c in cells:
            if c in self.grid.blocked or c in self.grid.pins:
                return False
            if c in self.escape_cells and self.escape_cells[c] != net:
                return False
            w = self.grid.wires.get(c)
            if w and (not allow_own_wire or any(k != net for k in w)):
                return False
        return True

    def _stub_safe(self, cells: List[GridPt], net: str) -> bool:
        """
        Sand hvis en stub (cells[0] = benet) ikke kan skabe en kortslutning: ingen fremmede
        ben eller udgangsceller, intet spærret område, og fremmede wires må kun krydses
        vinkelret på et lige stykke af stubben – aldrig i stubbens ende/knæk eller i den
        fremmede wires egne ender/knæk.
        """
        for i in range(1, len(cells)):
            c = cells[i]
            if c in self.grid.pins or c in self.grid.blocked:
                return False
            owner = self.escape_cells.get(c)
            if owner is not None and owner != net and owner not in self.grid.wires.get(c, {}):
                return False                                  # (endnu ubrugt) udgang for et andet ben
            foreign = {k: v for k, v in self.grid.wires.get(c, {}).items() if k != net}
            if not foreign:
                continue
            if i == len(cells) - 1:
                return False                                  # stubbens ende (symbolanker) på fremmed wire
            din = (c[0] - cells[i - 1][0], c[1] - cells[i - 1][1])
            dout = (cells[i + 1][0] - c[0], cells[i + 1][1] - c[1])
            if din != dout:
                return False                                  # knæk på en krydsning
            if any(k in self.grid.points.get(c, ()) for k in foreign):
                return False                                  # fremmed ende/knæk
            if any(AXIS[din] in axes for axes in foreign.values()):
                return False                                  # parallelt overlap
        return True

    def _power_lib_id(self, kind: str) -> str:
        return {"gnd": "power:GND", "neg": "power:VEE"}.get(kind, "power:VCC")

    def _power_symbol_cells(self, lib_id: str, pt: GridPt, value: str) -> List[GridPt]:
        """Cellerne som et power-symbol (grafik + værditekst) dækker."""
        sym = self.lib.get(lib_id)
        x, y = to_mm(pt[0]), to_mm(pt[1])
        bx0, by0, bx1, by1 = bbox_transform(sym.body_bbox, 0)
        vx, vy = rot_point(*sym.val_at, 0)
        w = est_text_w(value)
        cells = set(rect_cells(x + bx0 - 0.6, y + by0 - 0.6, x + bx1 + 0.6, y + by1 + 0.6))
        cells |= set(rect_cells(x + vx - w / 2, y + vy - 1.0, x + vx + w / 2, y + vy + 1.0))
        cells.discard(pt)
        return sorted(cells)

    def _place_power_symbols(self) -> None:
        """
        Sætter et power-symbol ved hvert ben på et forsyningsnet. Forsyning peger
        altid op og stel altid ned; stubben knækker om nødvendigt én gang.
        Alle kandidater kollisionstjekkes mod symboler, tekst, ben og wires.
        """
        for pc in self.placed:
            for pin in pc.pins:
                kind = self.net_kind.get(pin.node, "sig")
                if kind not in ("gnd", "pos", "neg", "ref"):
                    continue
                lib_id = self._power_lib_id(kind)
                value = pin.node
                want = (0, 1) if kind in ("gnd", "neg") and lib_id == "power:GND" else (0, -1)
                if lib_id == "power:VEE":
                    want = (0, 1)
                p = pin.abs_g
                d = pin.out_dir
                cands: List[List[GridPt]] = []
                if d == want:
                    cands += [[p, (p[0] + d[0] * k, p[1] + d[1] * k)] for k in (2, 3, 4, 6)]
                elif d[0] * want[0] + d[1] * want[1] == 0:
                    for k in (2, 3, 4):
                        for m in (2, 3, 4):
                            e = (p[0] + d[0] * k, p[1] + d[1] * k)
                            cands.append([p, e, (e[0] + want[0] * m, e[1] + want[1] * m)])
                else:
                    for side in ((1, 0), (-1, 0)):
                        for s in (3, 4, 6):
                            e = (p[0] + d[0] * 2, p[1] + d[1] * 2)
                            f = (e[0] + side[0] * s, e[1] + side[1] * s)
                            cands.append([p, e, f, (f[0] + want[0] * 4, f[1] + want[1] * 4)])
                # Udvidede kandidater (længere stub, sideforskydning) til trange steder;
                # sorteres efter længde + knæk, så de korte foretrækkes.
                perps = [(0, 1), (0, -1)] if d[1] == 0 else [(1, 0), (-1, 0)]
                extra: List[List[GridPt]] = []
                for k in (2, 3, 4, 5, 6, 8):
                    e = (p[0] + d[0] * k, p[1] + d[1] * k)
                    if d == want:
                        extra.append([p, e])
                    for side in perps:
                        for sd in (2, 3, 4, 6, 8):
                            f = (e[0] + side[0] * sd, e[1] + side[1] * sd)
                            if side == want:
                                extra.append([p, e, f])
                            elif side[0] * want[0] + side[1] * want[1] == 0:
                                for m in (2, 3, 4, 6):
                                    extra.append([p, e, f, (f[0] + want[0] * m, f[1] + want[1] * m)])
                    if d[0] * want[0] + d[1] * want[1] == 0:
                        for m in (5, 6, 8):
                            extra.append([p, e, (e[0] + want[0] * m, e[1] + want[1] * m)])
                extra.sort(key=lambda poly: (len(expand_path(poly)) + 3 * (len(poly) - 2)))
                cands += extra
                chosen = None
                for poly in cands:
                    cells = expand_path(poly)
                    sym_pt = cells[-1]
                    if not self._cells_free(cells[1:], pin.node, allow_own_wire=False):
                        continue
                    sym_angle = 180 if lib_id == "power:VEE" else 0
                    occ = self._power_symbol_cells(lib_id, sym_pt, value) if sym_angle == 0 else [
                        (sym_pt[0] + dx, sym_pt[1] + dy) for dx in (-1, 0, 1) for dy in (1, 2, 3)]
                    if not self._cells_free(occ, pin.node):
                        continue
                    chosen = (cells, occ, sym_angle)
                    break
                if chosen is None:
                    # Nødløsning i to trin. Stubben må ALDRIG røre et fremmed ben eller ende/knække
                    # på en fremmed wire (det ville give en kortslutning); en ren vinkelret krydsning
                    # midt på en fremmed wire er elektrisk neutral i KiCad og tillades her.
                    #   trin 1: symbolets grafik/tekst skal stadig være fri
                    #   trin 2: grafik/tekst må overlappe (kun visuel kollision)
                    sym_angle = 180 if lib_id == "power:VEE" else 0
                    for need_free_occ in (True, False):
                        for poly in cands:
                            cells = expand_path(poly)
                            if not self._stub_safe(cells, pin.node):
                                continue
                            occ = (self._power_symbol_cells(lib_id, cells[-1], value) if sym_angle == 0 else
                                   [(cells[-1][0] + dx, cells[-1][1] + dy) for dx in (-1, 0, 1) for dy in (1, 2, 3)])
                            if need_free_occ and not self._cells_free(occ, pin.node):
                                continue
                            chosen = (cells, occ if need_free_occ else [], sym_angle)
                            break
                        if chosen:
                            break
                    self.fallback_notes.append(f"Power-symbol {value} ved {pc.comp.ref}.{pin.number}: trang plads, "
                                               f"stub {'krydser en anden wire' if chosen else 'ikke mulig'}.")
                if chosen is None:
                    # Sidste udvej: en label-stub (samme navn = samme net i KiCad) frem for en kortslutning.
                    self.force_power_label.add(pin.node)
                    if not self._place_stub_label(pin, note=f"Net '{value}' ved {pc.comp.ref}.{pin.number}: label i stedet for power-symbol."):
                        self.fallback_notes.append(f"Net '{value}' ved {pc.comp.ref}.{pin.number} kunne ikke forbindes grafisk.")
                    continue
                cells, occ, sym_angle = chosen
                self.grid.add_path(pin.node, cells)
                self.paths_by_net.setdefault(pin.node, []).append(cells)
                self.power_syms.append(PowerSym(lib_id, cells[-1], pin.node, value, sym_angle))
                for c in occ:
                    self.grid.blocked.add(c)

    def _place_pwr_flags(self) -> None:
        """
        Sætter præcis én PWR_FLAG pr. forsyningsnet, så KiCad-ERC ved at nettet
        drives (alle SPICE-kilder bruger passive ben). Flaget sidder på en lige
        del af en power-stub og peger vinkelret ud fra den.
        """
        nets = sorted({ps.net for ps in self.power_syms})
        for net in nets:
            done = False
            for path in self.paths_by_net.get(net, []):
                for i in range(1, len(path) - 1):
                    a, c, b = path[i - 1], path[i], path[i + 1]
                    if (c[0] - a[0], c[1] - a[1]) != (b[0] - c[0], b[1] - c[1]):
                        continue
                    axis_dir = (b[0] - c[0], b[1] - c[1])
                    perps = [(0, -1), (0, 1)] if axis_dir[1] == 0 else [(1, 0), (-1, 0)]
                    for pd in perps:
                        # Flaget er 2,54 mm langt og ca. 2 mm bredt: to celler ud fra stubben.
                        occ = [(c[0] + pd[0] * k, c[1] + pd[1] * k) for k in (1, 2)]
                        if not self._cells_free(occ, net):
                            continue
                        ang = {(0, -1): 0, (-1, 0): 90, (0, 1): 180, (1, 0): 270}[pd]
                        self.flags.append(PowerSym("power:PWR_FLAG", c, net, "PWR_FLAG", ang, hide_value=True))
                        self.grid.points.setdefault(c, set()).add(net)
                        for o in occ:
                            self.grid.blocked.add(o)
                        done = True
                        break
                    if done:
                        break
                if done:
                    break
            if not done:
                self.fallback_notes.append(f"PWR_FLAG til net '{net}' kunne ikke placeres (ERC-advarsel mulig).")

    # ------------------------------------------------------------------
    # 4. Labels på stubbe (lbl-net og routing-fallback)
    # ------------------------------------------------------------------
    def _label_cells(self, pt: GridPt, angle: int, text: str) -> List[GridPt]:
        """Cellerne en label-tekst dækker (tekst står på 'bund'-siden af ankeret)."""
        w = max(2, to_g(est_text_w(text)) + 1)
        x, y = pt
        if angle == 0:
            return [(x + i, y - j) for i in range(1, w + 1) for j in (1, 2)] + [(x + i, y) for i in range(1, w + 1)]
        if angle == 180:
            return [(x - i, y - j) for i in range(1, w + 1) for j in (1, 2)] + [(x - i, y) for i in range(1, w + 1)]
        if angle == 90:
            return [(x - j, y - i) for i in range(1, w + 1) for j in (1, 2)] + [(x, y - i) for i in range(1, w + 1)]
        return [(x - j, y + i) for i in range(1, w + 1) for j in (1, 2)] + [(x, y + i) for i in range(1, w + 1)]

    def _place_stub_label(self, pin: PlacedPin, note: Optional[str] = None) -> bool:
        """
        Kort stub ud fra benet med en label for enden (kollisionstjekket).
        Kandidater: lige stub (2–8 celler), derefter stub med ét knæk til hver side.
        """
        d = pin.out_dir
        p = pin.abs_g
        angle_of = {(1, 0): 0, (-1, 0): 180, (0, -1): 90, (0, 1): 270}
        cands: List[List[GridPt]] = [[p, (p[0] + d[0] * k, p[1] + d[1] * k)] for k in (2, 3, 4, 5, 6, 8)]
        perps = [(0, 1), (0, -1)] if d[1] == 0 else [(1, 0), (-1, 0)]
        for k in (2, 3, 4):
            e = (p[0] + d[0] * k, p[1] + d[1] * k)
            for pd in perps:
                for m in (2, 3, 4, 6):
                    cands.append([p, e, (e[0] + pd[0] * m, e[1] + pd[1] * m)])
        for poly in cands:
            end = poly[-1]
            last = (end[0] - poly[-2][0], end[1] - poly[-2][1])
            ang = angle_of[((last[0] > 0) - (last[0] < 0), (last[1] > 0) - (last[1] < 0))]
            cells = expand_path(poly)
            occ = self._label_cells(end, ang, pin.node)
            if self._cells_free(cells[1:], pin.node) and self._cells_free(occ, pin.node):
                self.grid.add_path(pin.node, cells)
                self.paths_by_net.setdefault(pin.node, []).append(cells)
                self.labels.append(NetLabel(pin.node, end, ang))
                for c in occ:
                    self.grid.blocked.add(c)
                if note:
                    self.fallback_notes.append(note)
                return True
        # Nødløsning: længere stubbe, vinkelrette krydsninger midt på fremmede wires tilladt
        # (elektrisk neutralt), først med fri label-tekst, derefter med tekstoverlap.
        for k in (10, 12, 16):
            cands.append([p, (p[0] + d[0] * k, p[1] + d[1] * k)])
            e = (p[0] + d[0] * k, p[1] + d[1] * k)
            for pd in perps:
                for m in (2, 4, 6):
                    cands.append([p, e, (e[0] + pd[0] * m, e[1] + pd[1] * m)])
        for need_free_text in (True, False):
            for poly in cands:
                end = poly[-1]
                last = (end[0] - poly[-2][0], end[1] - poly[-2][1])
                ang = angle_of[((last[0] > 0) - (last[0] < 0), (last[1] > 0) - (last[1] < 0))]
                cells = expand_path(poly)
                if not self._stub_safe(cells, pin.node):
                    continue
                occ = self._label_cells(end, ang, pin.node)
                if need_free_text and not self._cells_free(occ, pin.node):
                    continue
                self.grid.add_path(pin.node, cells)
                self.paths_by_net.setdefault(pin.node, []).append(cells)
                self.labels.append(NetLabel(pin.node, end, ang))
                if need_free_text:
                    for c in occ:
                        self.grid.blocked.add(c)
                self.fallback_notes.append(f"Label '{pin.node}' ved ben {pin.abs_g}: trang plads, nødplacering"
                                           f"{'' if need_free_text else ' (tekst overlapper)'}.")
                return True
        return False

    def _place_rail_labels(self) -> None:
        """
        Net af typen 'lbl' (f.eks. en bufret virtuel stel): inden for hver blok
        forbindes benene med ægte wires (korte stier), og hvert routet træ får
        én navne-label. Ben der ikke kan nås kort, får en stub med label.
        Labels bruges dermed kun mellem blokke – aldrig internt i en blok.

        Routingen holdes inden for blokkens egen ramme (ingen wire krydser en
        blokramme), og længdegrænsen skaleres med rammens størrelse, så nettet
        bliver ét sammenhængende wire-træ med én label pr. blok. Kun ben der
        ikke kan nås inden for rammen, får en stub-label (noteres i loggen).
        """
        comp_of = {id(p): pc for pc in self.placed for p in pc.pins}
        for net, pins in sorted(self.net_pins.items()):
            if self.net_kind.get(net) != "lbl":
                continue
            by_block: Dict[int, List[PlacedPin]] = defaultdict(list)
            for p in pins:
                by_block[comp_of[id(p)].block_id].append(p)
            for bid, grp in sorted(by_block.items()):
                grp.sort(key=lambda p: (p.abs_g[0], p.abs_g[1]))
                lone = list(grp)
                if len(grp) >= 2:
                    fx0, fy0, fx1, fy1 = self.block_frame_of.get(bid, (0, 0, 0, 0))
                    bounds = (to_g(fx0) + 1, to_g(fy0) + 1, to_g(fx1) - 1, to_g(fy1) - 1)
                    max_len = (bounds[2] - bounds[0]) + (bounds[3] - bounds[1])
                    before = len(self.paths_by_net.get(net, []))
                    failed = self._route_net(net, grp, bounds, max_len=max_len)
                    new_paths = self.paths_by_net.get(net, [])[before:]
                    if new_paths:
                        segs = [s for path in new_paths for s in path_to_segments(path)]
                        lone = failed      # træets rod er forbundet via træet
                        if not self._try_label_on_segments(net, segs):
                            self.fallback_notes.append(f"Net '{net}': intet frit sted til label på det routede træ.")
                for pin in lone:
                    if len(grp) >= 2:
                        self.fallback_notes.append(f"Net '{net}': {comp_of[id(pin)].comp.ref}.{pin.number} kunne ikke "
                                                   f"routes inden for blokken og får en stub-label.")
                    if not self._place_stub_label(pin):
                        self.fallback_notes.append(f"Label for '{net}' ved {comp_of[id(pin)].comp.ref}.{pin.number} kunne ikke placeres frit.")

    # ------------------------------------------------------------------
    # 5. Routing
    # ------------------------------------------------------------------
    def _route_bounds(self) -> Tuple[int, int, int, int]:
        xs = [pc.ox for pc in self.placed]
        ys = [pc.oy for pc in self.placed]
        return (max(1, min(xs) - 30), max(1, min(ys) - 30), max(xs) + 30, max(ys) + 30)

    def _route_net(self, net: str, pins: List[PlacedPin], bounds: Tuple[int, int, int, int],
                   max_len: Optional[int] = None) -> List[PlacedPin]:
        """
        Router ét net som et Steiner-lignende træ; returnerer ben der ikke kunne
        nås (eller hvis sti ville blive længere end max_len gittertrin).
        """
        failed: List[PlacedPin] = []
        tree: Set[GridPt] = {pins[0].abs_g}
        remaining = list(pins[1:])
        while remaining:
            p = min(remaining, key=lambda pp: min(abs(pp.abs_g[0] - c[0]) + abs(pp.abs_g[1] - c[1]) for c in tree))
            remaining.remove(p)
            xs = [p.abs_g[0]] + [c[0] for c in tree]
            ys = [p.abs_g[1]] + [c[1] for c in tree]
            local = (max(bounds[0], min(xs) - 25), max(bounds[1], min(ys) - 25),
                     min(bounds[2], max(xs) + 25), min(bounds[3], max(ys) + 25))
            path = None
            for bnd in (local, bounds):
                for sd in (p.out_dir, None):
                    path = astar_route(self.grid, net, p.abs_g, sd, tree, bnd, self.pin_out_dir, self.escape_hard)
                    if path:
                        break
                if path:
                    break
            if path is None or (max_len is not None and len(path) - 1 > max_len):
                failed.append(p)
                continue
            self.grid.add_path(net, path)
            self.paths_by_net.setdefault(net, []).append(path)
            tree |= set(path)
        return failed

    def _route_all_nets_ripup(self) -> None:
        """A*-routing af alle signalnet med rip-up & reroute (fejlede net prioriteres)."""
        base_grid = self.grid.snapshot()
        base_paths = {k: [list(p) for p in v] for k, v in self.paths_by_net.items()}
        base_labels = list(self.labels)
        base_notes = list(self.fallback_notes)
        bounds = self._route_bounds()
        nets = {n: ps for n, ps in self.net_pins.items() if self._is_routed(n)}
        priority: List[str] = []
        best = None
        for _attempt in range(4):
            self.grid.restore(base_grid)
            self.paths_by_net = {k: [list(p) for p in v] for k, v in base_paths.items()}
            self.labels = list(base_labels)
            self.fallback_notes = list(base_notes)
            prio = {n: i for i, n in enumerate(priority)}
            ordered = sorted(nets.items(), key=lambda kv: (
                0 if kv[0] in prio else 1, prio.get(kv[0], 0), len(kv[1]),
                max(p.abs_g[0] for p in kv[1]) - min(p.abs_g[0] for p in kv[1]), kv[0]))
            failed_nets: List[str] = []
            self.force_label_nets = set()
            unplaced = 0
            for net, pins in ordered:
                if len(pins) < 2:
                    # Net med ét ben (f.eks. en udgang): stub + label, så nettet er navngivet.
                    if not self._place_stub_label(pins[0]):
                        unplaced += 1
                    continue
                failed = self._route_net(net, pins, bounds)
                if not failed:
                    continue
                failed_nets.append(net)
                routed = [p for p in pins if p not in failed]
                tree_has_wire = any(p.abs_g in path for path in self.paths_by_net.get(net, []) for p in routed)
                stub_pins = list(failed) + ([] if tree_has_wire else routed[:1])
                if tree_has_wire:
                    self.force_label_nets.add(net)     # træet får sin navne-label senere
                for pin in stub_pins:
                    if not self._place_stub_label(pin, f"Net '{net}' ved {pin.number}: forbundet via label."):
                        unplaced += 1
            score = (unplaced, len(failed_nets), sum(len(p) for v in self.paths_by_net.values() for p in v))
            if best is None or score < best[0]:
                best = (score, self.grid.snapshot(), {k: [list(p) for p in v] for k, v in self.paths_by_net.items()},
                        list(self.labels), list(self.fallback_notes), set(self.force_label_nets))
            if not failed_nets:
                break
            priority = list(dict.fromkeys(failed_nets + priority))
        _, g, paths, labels, notes, forced = best
        self.grid.restore(g)
        self.paths_by_net, self.labels, self.fallback_notes = paths, labels, notes
        self.force_label_nets = forced

    # ------------------------------------------------------------------
    # 6. Segmenter og junctions
    # ------------------------------------------------------------------
    def _build_segments(self) -> None:
        """
        Normaliserer alle stier til enhedskanter pr. net og samler dem til
        maksimale lige segmenter. Segmenter brydes ved ben, knæk, forgreninger,
        labels, power-symboler og PWR_FLAG, så hvert forbindelsespunkt altid er
        et wire-endepunkt. Junction sættes hvor >= 3 forbindelser mødes.
        """
        self.segments_by_net = {}
        self.junctions = []
        special_by_net: Dict[str, Set[GridPt]] = defaultdict(set)
        conn_items: Dict[str, Dict[GridPt, int]] = defaultdict(lambda: defaultdict(int))
        for net, pins in self.net_pins.items():
            for p in pins:
                special_by_net[net].add(p.abs_g)
                conn_items[net][p.abs_g] += 1
        for ps in self.power_syms + self.flags:
            special_by_net[ps.net].add(ps.pt)
            conn_items[ps.net][ps.pt] += 1
        for lb in self.labels:
            special_by_net[lb.net].add(lb.pt)

        for net, paths in self.paths_by_net.items():
            edges: Set[Tuple[GridPt, GridPt]] = set()
            for path in paths:
                for a, b in zip(path, path[1:]):
                    if a != b:
                        edges.add((min(a, b), max(a, b)))
            adj: Dict[GridPt, List[GridPt]] = defaultdict(list)
            for a, b in edges:
                adj[a].append(b)
                adj[b].append(a)
            special = set(special_by_net.get(net, set()))

            def is_break(pt: GridPt) -> bool:
                nb = adj[pt]
                if pt in special or len(nb) != 2:
                    return True
                d1 = (nb[0][0] - pt[0], nb[0][1] - pt[1])
                d2 = (nb[1][0] - pt[0], nb[1][1] - pt[1])
                return d1 != (-d2[0], -d2[1])

            segs: List[Tuple[GridPt, GridPt]] = []
            visited: Set[Tuple[GridPt, GridPt]] = set()
            while len(visited) < len(edges):
                starts = [pt for pt in list(adj) if is_break(pt)]
                progressed = False
                for st in starts:
                    for nb in adj[st]:
                        e = (min(st, nb), max(st, nb))
                        if e in visited:
                            continue
                        d = (nb[0] - st[0], nb[1] - st[1])
                        cur = st
                        while True:
                            nxt = (cur[0] + d[0], cur[1] + d[1])
                            visited.add((min(cur, nxt), max(cur, nxt)))
                            cur = nxt
                            if is_break(cur):
                                break
                        segs.append((st, cur))
                        progressed = True
                if not progressed:
                    # Lukket sløjfe uden knækpunkter: gør et vilkårligt punkt til knækpunkt.
                    rest = next(e for e in edges if e not in visited)
                    special.add(rest[0])
            self.segments_by_net[net] = segs
            for pt, nbs in adj.items():
                if len(nbs) + conn_items[net].get(pt, 0) >= 3:
                    self.junctions.append(pt)

    def _try_label_on_segments(self, net: str, segs: List[Tuple[GridPt, GridPt]]) -> bool:
        """
        Sætter én label på det længste frie vandrette (ellers lodrette) segment.
        Ankeret må ikke ligge på en fremmed wire eller et ben, og teksten skal
        have fri plads over (vandret) eller til venstre for (lodret) wiren.
        """
        w_g = max(2, to_g(est_text_w(net)) + 1)
        horiz = sorted([s for s in segs if s[0][1] == s[1][1]], key=lambda s: -abs(s[0][0] - s[1][0]))
        for a, b in horiz:
            x0, x1 = sorted((a[0], b[0]))
            for xg in range(x0 + 1, x1):
                pt = (xg, a[1])
                if any(k != net for k in self.grid.wires.get(pt, {})) or pt in self.grid.pins:
                    continue
                occ = [(xg + i, a[1] - j) for i in range(0, w_g + 1) for j in (1, 2)]
                if self._cells_free(occ, net):
                    self.labels.append(NetLabel(net, pt, 0))
                    self.grid.points.setdefault(pt, set()).add(net)
                    for c in occ:
                        self.grid.blocked.add(c)
                    return True
        vert = sorted([s for s in segs if s[0][0] == s[1][0]], key=lambda s: -abs(s[0][1] - s[1][1]))
        for a, b in vert:
            y0, y1 = sorted((a[1], b[1]))
            for yg in range(y1 - 1, y0, -1):
                pt = (a[0], yg)
                if any(k != net for k in self.grid.wires.get(pt, {})) or pt in self.grid.pins:
                    continue
                occ = [(a[0] - j, yg - i) for i in range(0, w_g + 1) for j in (1, 2)]
                if self._cells_free(occ, net):
                    self.labels.append(NetLabel(net, pt, 90))
                    self.grid.points.setdefault(pt, set()).add(net)
                    for c in occ:
                        self.grid.blocked.add(c)
                    return True
        return False

    def _add_net_name_labels(self) -> None:
        """Én navne-label pr. navngivet routet net, kun på frie, entydige positioner."""
        labelled = {lb.net for lb in self.labels}
        for net, segs in sorted(self.segments_by_net.items()):
            forced = net in self.force_label_nets
            if not self._is_routed(net) or not segs:
                continue
            if not forced and (net in labelled or AUTO_NET_RE.match(net)):
                continue
            # Kun segmenter der hører til nettets routede træ (ikke label-stubbe).
            stub_pts = {lb.pt for lb in self.labels if lb.net == net}
            segs = [s for s in segs if s[0] not in stub_pts and s[1] not in stub_pts] or segs
            placed = self._try_label_on_segments(net, segs)
            if not placed and forced:
                self.fallback_notes.append(f"Net '{net}': ingen fri plads til navne-label på det routede træ.")

    # ------------------------------------------------------------------
    # 7. Uafhængig forbindelsesverifikation
    # ------------------------------------------------------------------
    def verify_connectivity(self) -> Tuple[List[str], List[str]]:
        """
        Genopbygger nettene fra de færdige grafiske elementer efter KiCads
        regler (wire-ende på wire, label på wire, ben på wire-ende, power-symboler
        globale pr. værdi, labels pr. navn) og sammenligner med SPICE-netlisten.
        """
        errors: List[str] = []
        warns: List[str] = []
        parent: Dict[object, object] = {}

        def find(a):
            parent.setdefault(a, a)
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb

        segs = [s for v in self.segments_by_net.values() for s in v]
        item_pts: Dict[GridPt, List[str]] = defaultdict(list)
        for pc in self.placed:
            for p in pc.pins:
                item_pts[p.abs_g].append("pin")
        for ps in self.power_syms + self.flags:
            item_pts[ps.pt].append("pwr")
            if ps.lib_id != "power:PWR_FLAG":
                union(("pt", ps.pt), ("pwrnet", ps.value))
        for lb in self.labels:
            item_pts[lb.pt].append("lbl")
            union(("pt", lb.pt), ("lblnet", lb.net))
        end_count: Dict[GridPt, int] = defaultdict(int)
        for a, b in segs:
            union(("pt", a), ("pt", b))
            end_count[a] += 1
            end_count[b] += 1
        interesting = set(item_pts) | set(end_count)

        def on_interior(pt: GridPt, a: GridPt, b: GridPt) -> bool:
            if a[0] == b[0] == pt[0]:
                return min(a[1], b[1]) < pt[1] < max(a[1], b[1])
            if a[1] == b[1] == pt[1]:
                return min(a[0], b[0]) < pt[0] < max(a[0], b[0])
            return False

        interior_hits: Dict[GridPt, int] = defaultdict(int)
        for a, b in segs:
            if a[1] == b[1]:
                cand = [(x, a[1]) for x in range(min(a[0], b[0]) + 1, max(a[0], b[0]))]
            else:
                cand = [(a[0], y) for y in range(min(a[1], b[1]) + 1, max(a[1], b[1]))]
            for pt in cand:
                if pt in interesting and on_interior(pt, a, b):
                    union(("pt", pt), ("pt", a))
                    interior_hits[pt] += 1
                    if "pin" in item_pts.get(pt, []):
                        warns.append(f"Ben ved {to_mm(pt[0])},{to_mm(pt[1])} ligger midt på en wire.")

        for pt, cnt in end_count.items():
            others = cnt - 1 + interior_hits.get(pt, 0) + len(item_pts.get(pt, []))
            if others == 0:
                errors.append(f"Løs wire-ende ved ({to_mm(pt[0])}, {to_mm(pt[1])}) mm.")

        node_groups: Dict[str, Set] = defaultdict(set)
        group_nodes: Dict[object, Set[str]] = defaultdict(set)
        for pc in self.placed:
            for p in pc.pins:
                if end_count.get(p.abs_g, 0) == 0 and interior_hits.get(p.abs_g, 0) == 0 and len(item_pts[p.abs_g]) < 2:
                    errors.append(f"Ben {pc.comp.ref}.{p.number} ({p.node}) er ikke forbundet.")
                r = find(("pt", p.abs_g))
                node_groups[p.node].add(r)
                group_nodes[r].add(p.node)
        for node, groups in sorted(node_groups.items()):
            if len(groups) > 1 and len(self.net_pins.get(node, [])) > 1:
                errors.append(f"SPICE-knude '{node}' er delt i {len(groups)} adskilte net i diagrammet.")
        for g, nodes in group_nodes.items():
            if len(nodes) > 1:
                errors.append(f"Kortslutning: knuderne {sorted(nodes)} er forbundet i diagrammet.")
        return errors, warns

    # ------------------------------------------------------------------
    # Hovedforløb
    # ------------------------------------------------------------------
    def build(self, result: ParseResult) -> None:
        """Kører hele pipelinen fra parse-resultat til færdig geometri."""
        if not result.components:
            raise ValueError("Netlisten indeholder ingen komponenter.")
        self.texts.append((result.title, 20.32, 15.24, 2.54))
        self.texts.append((f"Genereret fra SPICE | {len(result.components)} komponenter | "
                           f"bibliotekssymboler + A*-routing + forbindelsesverifikation", 20.32, 20.32, 1.4))
        self._build_placed_comps(result)
        self._classify_nets()
        self._partition_blocks()
        self._initial_layout()
        self._orient_all()
        self._align_columns()
        self._finalize_frames()
        self._compute_texts()
        self._register_obstacles()
        self._place_power_symbols()
        self._place_pwr_flags()
        self._place_rail_labels()
        self._route_all_nets_ripup()
        self._build_segments()
        self._add_net_name_labels()
        self._build_segments()
        self.verification_errors, self.verification_warnings = self.verify_connectivity()

        sim_lines: List[str] = []
        for sc in result.subckts.values():
            sim_lines.append(f".subckt {sc.name} {' '.join(sc.pins)}")
            sim_lines.extend(sc.body_lines)
            sim_lines.append(f".ends {sc.name}")
        for kref, inds, kval in result.couplings:
            sim_lines.append(f"{kref} {' '.join(inds)} {kval}")
        for d in result.directives:
            if not d.lower().startswith((".backanno",)):
                sim_lines.append(d)
        if sim_lines:
            y0 = max((bf[3] for bf in self.block_frames), default=120.0) + 10.16
            self.texts.append(("SPICE-direktiver, modeller og subcircuits:", 20.32, y0, 1.8))
            for idx, line in enumerate(sim_lines):
                self.texts.append((line, 20.32, y0 + 4.5 + idx * 3.2, 1.27))
        self._choose_paper()

    # ------------------------------------------------------------------
    # Rendering til KiCad 10 S-expression
    # ------------------------------------------------------------------
    def _field(self, name: str, value: str, x: float, y: float, angle: int = 0, hide: bool = False,
               justify: str = "", size: float = 1.27) -> str:
        """Formaterer et symbolfelt."""
        hide_s = " (hide yes)" if hide else ""
        just_s = f" (justify {justify})" if justify else ""
        return (f'    (property "{esc(name)}" "{esc(value)}" (at {fmt_num(x)} {fmt_num(y)} {angle})'
                f' (effects (font (size {fmt_num(size)} {fmt_num(size)})){just_s}{hide_s}))')

    def _instances(self, ref: str) -> str:
        return (f'    (instances (project "{esc(self.project_name)}" (path "/{self.root_uuid}"'
                f' (reference "{esc(ref)}") (unit 1))))')

    def render(self) -> str:
        """Skriver hele diagrammet som KiCad 10 S-expression."""
        used = sorted({pc.lib_id for pc in self.placed} | {ps.lib_id for ps in self.power_syms + self.flags})
        lib_txt = "\n".join("    " + self.lib.get(lid).sexpr.replace("\n", "\n  ") for lid in used)
        out: List[str] = [
            f'(kicad_sch (version {KICAD_SCH_VERSION}) (generator "eeschema") (generator_version "{KICAD_GENERATOR_VERSION}")',
            f'  (uuid "{self.root_uuid}")',
            f'  (paper "{self.paper}")',
            '  (title_block',
            f'    (title "{esc(self.project_name)}")',
            '    (comment 1 "Genereret fra SPICE-netliste (spice_to_kicad10_universal)")',
            '  )',
            f'  (lib_symbols\n{lib_txt}\n  )',
        ]
        for x0, y0, x1, y1, title in self.block_frames:
            out.append(f'  (rectangle (start {fmt_num(x0)} {fmt_num(y0)}) (end {fmt_num(x1)} {fmt_num(y1)})'
                       f' (stroke (width 0.254) (type dash)) (fill (type none)) (uuid "{self._uid()}"))')
            out.append(f'  (text "{esc(title)}" (exclude_from_sim no) (at {fmt_num(x0 + 2.54)} {fmt_num(y0 + 3.81)} 0)'
                       f' (effects (font (size 1.8 1.8) (thickness 0.36) (bold yes)) (justify left bottom)) (uuid "{self._uid()}"))')
        for txt, x, y, sz in self.texts:
            out.append(f'  (text "{esc(txt)}" (exclude_from_sim no) (at {fmt_num(x)} {fmt_num(y)} 0)'
                       f' (effects (font (size {fmt_num(sz)} {fmt_num(sz)})) (justify left)) (uuid "{self._uid()}"))')
        for pt in sorted(set(self.junctions)):
            out.append(f'  (junction (at {fmt_num(to_mm(pt[0]))} {fmt_num(to_mm(pt[1]))}) (diameter 0) (color 0 0 0 0)'
                       f' (uuid "{self._uid()}"))')
        for net in sorted(self.segments_by_net):
            for a, b in self.segments_by_net[net]:
                out.append(f'  (wire (pts (xy {fmt_num(to_mm(a[0]))} {fmt_num(to_mm(a[1]))}) (xy {fmt_num(to_mm(b[0]))} {fmt_num(to_mm(b[1]))}))'
                           f' (stroke (width 0) (type default)) (uuid "{self._uid()}"))')
        for lb in self.labels:
            just = "right bottom" if lb.angle in (180, 270) else "left bottom"
            x, y = to_mm(lb.pt[0]), to_mm(lb.pt[1])
            if self.use_global_labels:
                out.append(f'  (global_label "{esc(lb.net)}" (shape passive) (at {fmt_num(x)} {fmt_num(y)} {lb.angle})'
                           f' (fields_autoplaced yes) (effects (font (size 1.27 1.27)) (justify {just.split()[0]}))'
                           f' (uuid "{self._uid()}"))')
            else:
                out.append(f'  (label "{esc(lb.net)}" (at {fmt_num(x)} {fmt_num(y)} {lb.angle})'
                           f' (effects (font (size 1.27 1.27)) (justify {just})) (uuid "{self._uid()}"))')

        for pc in self.placed:
            x, y = to_mm(pc.ox), to_mm(pc.oy)
            # KiCad roterer felter med symbolet; vinkel 90 på et 90/270-symbol vises vandret.
            fa = 90 if pc.angle in (90, 270) else 0
            props = [
                self._field("Reference", pc.comp.ref, x + pc.ref_rel[0], y + pc.ref_rel[1], fa),
                self._field("Value", pc.display_value, x + pc.val_rel[0], y + pc.val_rel[1], fa),
                self._field("Footprint", "", x, y, 0, hide=True),
                self._field("Datasheet", "~", x, y, 0, hide=True),
            ]
            for k, v in pc.extra_props.items():
                props.append(self._field(k, v, x, y, 0, hide=True, size=1.0))
            pins = [f'    (pin "{esc(p.number)}" (uuid "{self._uid()}"))' for p in pc.pins]
            out.append(f'  (symbol (lib_id "{esc(pc.lib_id)}") (at {fmt_num(x)} {fmt_num(y)} {pc.angle}) (unit 1)'
                       f' (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
                       f'    (uuid "{self._uid()}")\n' + "\n".join(props) + "\n" + "\n".join(pins) + "\n"
                       + self._instances(pc.comp.ref) + ")")

        pwr_n = 1
        flg_n = 1
        for ps in self.power_syms + self.flags:
            sym = self.lib.get(ps.lib_id)
            x, y = to_mm(ps.pt[0]), to_mm(ps.pt[1])
            if ps.lib_id == "power:PWR_FLAG":
                ref = f"#FLG{flg_n:03d}"
                flg_n += 1
            else:
                ref = f"#PWR{pwr_n:03d}"
                pwr_n += 1
            vx, vy = rot_point(*sym.val_at, ps.angle)
            rx, ry = rot_point(*sym.ref_at, ps.angle)
            fa = 90 if ps.angle in (90, 270) else 0
            props = [
                self._field("Reference", ref, x + rx, y + ry, fa, hide=True),
                self._field("Value", ps.value, x + vx, y + vy, fa, hide=ps.hide_value),
                self._field("Footprint", "", x, y, 0, hide=True),
                self._field("Datasheet", "", x, y, 0, hide=True),
            ]
            out.append(f'  (symbol (lib_id "{ps.lib_id}") (at {fmt_num(x)} {fmt_num(y)} {ps.angle}) (unit 1)'
                       f' (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
                       f'    (uuid "{self._uid()}")\n' + "\n".join(props) + "\n"
                       f'    (pin "1" (uuid "{self._uid()}"))\n' + self._instances(ref) + ")")

        out.append('  (sheet_instances (path "/" (page "1")))')
        out.append('  (embedded_fonts no)')
        out.append(")")
        return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Selvtest af S-expression
# ---------------------------------------------------------------------------

def validate_kicad_sexpr(sexpr: str) -> List[str]:
    """Kontrollerer parentesbalance, strenge, UUID-unikhed, fill-typer og justify-værdier."""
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
    for ft in re.findall(r"\(fill\s+\(type\s+([^\s\)]+)\)\)", sexpr):
        if ft not in VALID_FILL_TYPES:
            errors.append(f"Ugyldig fill-type '{ft}'.")
    valid_justify = {"left", "right", "top", "bottom", "mirror"}
    for jblock in re.findall(r"\(justify\s+([^\)]+)\)", sexpr):
        for tok in jblock.split():
            if tok not in valid_justify:
                errors.append(f"Ugyldig justify-værdi '{tok}'.")
    for req in ("(kicad_sch", "(lib_symbols", "(sheet_instances"):
        if req not in sexpr:
            errors.append(f"Manglende obligatorisk blok: {req}")
    return errors


# ---------------------------------------------------------------------------
# kicad-cli (valgfri ERC og netliste)
# ---------------------------------------------------------------------------

def find_kicad_cli() -> Optional[str]:
    """Finder kicad-cli på PATH eller i standard-installationsmapper."""
    cli = shutil.which("kicad-cli")
    if cli:
        return cli
    for ver in ("10.0", "9.0", "8.0"):
        p = rf"C:\Program Files\KiCad\{ver}\bin\kicad-cli.exe"
        if os.path.exists(p):
            return p
    for p in ("/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli", "/usr/bin/kicad-cli"):
        if os.path.exists(p):
            return p
    return None


def run_kicad_erc(sch_path: str) -> Optional[Dict[str, object]]:
    """Kører 'kicad-cli sch erc' (JSON) og returnerer antal fejl/advarsler pr. type."""
    cli = find_kicad_cli()
    if not cli:
        return None
    with tempfile.TemporaryDirectory() as td:
        rpt = os.path.join(td, "erc.json")
        subprocess.run([cli, "sch", "erc", "--format", "json", "--severity-all", "-o", rpt, sch_path],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
        if not os.path.exists(rpt):
            return None
        with open(rpt, "r", encoding="utf-8") as f:
            data = json.load(f)
    counts: Dict[str, int] = defaultdict(int)
    errors = warnings = 0
    details: List[str] = []
    for sheet in data.get("sheets", []):
        for v in sheet.get("violations", []):
            sev = v.get("severity", "")
            counts[f"{sev}:{v.get('type', '?')}"] += 1
            if sev == "error":
                errors += 1
            elif sev == "warning":
                warnings += 1
            if sev in ("error", "warning"):
                items = "; ".join(i.get("description", "") for i in v.get("items", []))
                details.append(f"[{sev}] {v.get('type')}: {v.get('description', '')} – {items}")
    return {"errors": errors, "warnings": warnings, "counts": dict(counts), "details": details}


# ---------------------------------------------------------------------------
# Endeligt sandhedsvidne: KiCads egen netliste + grafisk revision af labels
# ---------------------------------------------------------------------------
# verify_connectivity() genopbygger nettene ud fra byggerens egne data. Funktionerne
# herunder er uafhængige af byggerens geometri: de læser den GEMTE .kicad_sch-fil
# og lader kicad-cli selv udlede nettene ('sch export netlist'). Dermed er KiCad
# den endelige dommer over, hvilke ben der faktisk hænger sammen.

def _kicad_auto_name(name: str) -> bool:
    """Sandt for KiCads autogenererede netnavne (net uden label/power-symbol)."""
    return name.startswith(("Net-(", "unconnected-("))


def kicad_netlist(sch_path: str) -> Optional[Dict[str, List[Tuple[str, str]]]]:
    """Eksporterer KiCads netliste (kicadsexpr) og returnerer {netnavn: [(ref, ben), ...]}."""
    cli = find_kicad_cli()
    if not cli:
        return None
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "net.net")
        subprocess.run([cli, "sch", "export", "netlist", "--format", "kicadsexpr", "-o", out, sch_path],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
        if not os.path.exists(out):
            return None
        with open(out, "r", encoding="utf-8") as f:
            tree = sexpr_parse(f.read())
    root = tree[0] if tree and isinstance(tree[0], list) else tree
    nets_node = _child(root, "nets") or []
    nets: Dict[str, List[Tuple[str, str]]] = {}
    for net in _children(nets_node, "net"):
        name = unq((_child(net, "name") or ["", ""])[1])
        nodes = []
        for nd in _children(net, "node"):
            ref = unq((_child(nd, "ref") or ["", ""])[1])
            pin = unq((_child(nd, "pin") or ["", ""])[1])
            nodes.append((ref, pin))
        nets[name] = nodes
    return nets


def compare_kicad_netlist(b: "UniversalProBuilder", nets: Dict[str, List[Tuple[str, str]]],
                          focus: Sequence[str] = ()) -> Dict[str, List[str]]:
    """
    Sammenligner KiCads netliste med SPICE-netlisten (via byggerens ben->knude-tabel).
    Kontrollerer: alle ben findes, hver SPICE-knude er præcis ét KiCad-net, intet
    KiCad-net rummer to knuder (kortslutning), og navngivne net bærer SPICE-navnet.
    'focus' er knude- eller komponentnavne, der skal have en detaljeret sporing.
    """
    errors: List[str] = []
    warns: List[str] = []
    trace: List[str] = []
    expected: Dict[Tuple[str, str], str] = {}
    for pc in b.placed:
        for p in pc.pins:
            expected[(pc.comp.ref, str(p.number))] = p.node
    where: Dict[Tuple[str, str], str] = {}
    for name, nodes in nets.items():
        for rp in nodes:
            if rp in where and where[rp] != name:
                errors.append(f"Ben {rp[0]}.{rp[1]} optræder i to KiCad-net ({where[rp]} og {name}).")
            where[rp] = name
    for rp in sorted(expected):
        if rp not in where:
            errors.append(f"Ben {rp[0]}.{rp[1]} mangler i KiCads netliste.")
    node_to_nets: Dict[str, Set[str]] = defaultdict(set)
    net_to_nodes: Dict[str, Set[str]] = defaultdict(set)
    for rp, node in expected.items():
        if rp in where:
            node_to_nets[node].add(where[rp])
            net_to_nodes[where[rp]].add(node)
    for node, kn in sorted(node_to_nets.items()):
        if len(kn) > 1:
            errors.append(f"SPICE-knude '{node}' er delt i {len(kn)} KiCad-net: {sorted(kn)}.")
    for kn, nodes in sorted(net_to_nodes.items()):
        if len(nodes) > 1:
            errors.append(f"Kortslutning i KiCad-net '{kn}': rummer knuderne {sorted(nodes)}.")
        short = kn.lstrip("/")
        node = next(iter(nodes))
        if len(nodes) == 1 and not _kicad_auto_name(kn) and short != node:
            errors.append(f"KiCad navngiver nettet '{short}', men SPICE-knuden hedder '{node}'.")
    refs_of_node: Dict[str, Set[str]] = defaultdict(set)
    for (ref, _pin), node in expected.items():
        refs_of_node[node].add(ref)
    seen_nodes: Set[str] = set()
    for f in focus:
        nodes = {f} if f in node_to_nets else {n for (r, _p), n in expected.items() if r == f}
        if not nodes:
            trace.append(f"{f}: findes hverken som knude eller komponent.")
            continue
        for node in sorted(nodes - seen_nodes):
            seen_nodes.add(node)
            spice_pins = sorted(f"{r}.{p}" for (r, p), n in expected.items() if n == node)
            for kn in sorted(node_to_nets.get(node, {"(intet net)"})):
                kpins = sorted(f"{r}.{p}" for (r, p) in nets.get(kn, []))
                ok = kpins == spice_pins
                trace.append(f"{node}: SPICE {spice_pins}  ->  KiCad-net '{kn}' {kpins}  [{'OK' if ok else 'AFVIGER'}]")
    return {"errors": errors, "warnings": warns, "trace": trace}


def audit_labels(sch_path: str, lbl_nets: Iterable[str], known_nodes: Iterable[str]) -> Dict[str, List[str]]:
    """
    Grafisk revision af den gemte .kicad_sch (uafhængig af byggerens data).

    Ledningsøer opbygges efter KiCads regler (wire-ender forbinder, en ende midt
    på en anden wire forbinder, kryds midt-på-midt forbinder ikke). For hver ø
    kontrolleres:
      * navnekonflikt   – to forskellige label-navne på samme ø (FEJL)
      * dublet          – samme label-navn to gange på samme ø (advarsel)
      * blokramme       – en wire krydser en blokramme eller ligger uden for (FEJL)
      * knæk            – smalle Z/U-spring (segment <= 2,54 mm mellem to knæk)
    For lbl-net (forsyningsnet drevet af et udgangsben, f.eks. bufret VGND)
    kontrolleres desuden, at der højst er ÉN label-ø pr. blok, dvs. at nettet er
    trukket med ægte wires inden for blokken og kun bruger labels mellem blokke.
    """
    with open(sch_path, "r", encoding="utf-8") as f:
        root = sexpr_parse(f.read())[0]
    G = GRID_MM

    def gpt(x, y) -> GridPt:
        return (int(round(float(x) / G)), int(round(float(y) / G)))

    segs: List[Tuple[GridPt, GridPt]] = []
    for w in _children(root, "wire"):
        xy = _children(_child(w, "pts"), "xy")
        segs.append((gpt(xy[0][1], xy[0][2]), gpt(xy[1][1], xy[1][2])))
    labels: List[Tuple[str, GridPt]] = []
    for key in ("label", "global_label"):
        for lb in _children(root, key):
            at = _child(lb, "at")
            labels.append((unq(lb[1]), gpt(at[1], at[2])))
    frames: List[Tuple[int, int, int, int]] = []
    for r in _children(root, "rectangle"):
        s, e = _child(r, "start"), _child(r, "end")
        x0, y0 = gpt(s[1], s[2])
        x1, y1 = gpt(e[1], e[2])
        frames.append((min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)))

    parent: Dict[GridPt, GridPt] = {}

    def find(a):
        parent.setdefault(a, a)
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b2):
        ra, rb = find(a), find(b2)
        if ra != rb:
            parent[ra] = rb

    def cells(a, b2):
        if a[1] == b2[1]:
            return [(x, a[1]) for x in range(min(a[0], b2[0]), max(a[0], b2[0]) + 1)]
        return [(a[0], y) for y in range(min(a[1], b2[1]), max(a[1], b2[1]) + 1)]

    ends: Set[GridPt] = set()
    for a, b2 in segs:
        union(a, b2)
        ends |= {a, b2}
    on_wire: Dict[GridPt, int] = {}
    for i, (a, b2) in enumerate(segs):
        for c in cells(a, b2):
            on_wire.setdefault(c, i)
            if c in ends:
                union(c, a)                     # wire-ende på en anden wire forbinder
    errors: List[str] = []
    warns: List[str] = []
    info: List[str] = []

    island_labels: Dict[GridPt, List[str]] = defaultdict(list)
    label_island: List[Tuple[str, GridPt, Optional[GridPt]]] = []
    for name, pt in labels:
        if pt in on_wire:
            isl = find(segs[on_wire[pt]][0])
            island_labels[isl].append(name)
            label_island.append((name, pt, isl))
        else:
            label_island.append((name, pt, None))
            errors.append(f"Label '{name}' ved ({to_mm(pt[0])}, {to_mm(pt[1])}) mm sidder ikke på en wire.")

    def frame_of(pt: GridPt) -> Optional[int]:
        for i, (x0, y0, x1, y1) in enumerate(frames):
            if x0 < pt[0] < x1 and y0 < pt[1] < y1:
                return i
        return None

    island_segs: Dict[GridPt, List[Tuple[GridPt, GridPt]]] = defaultdict(list)
    for a, b2 in segs:
        island_segs[find(a)].append((a, b2))

    def isl_name(isl: GridPt) -> str:
        names = island_labels.get(isl)
        return names[0] if names else f"(unavngivet ø ved {to_mm(isl[0])}, {to_mm(isl[1])} mm)"

    known = set(known_nodes)
    lower = defaultdict(set)
    for n in known:
        lower[n.lower()].add(n)
    for name in sorted({n for n, _p in labels}):
        if name not in known:
            errors.append(f"Label '{name}' svarer ikke til nogen SPICE-knude.")
        elif len(lower[name.lower()]) > 1:
            errors.append(f"Label '{name}' kan forveksles: knuderne {sorted(lower[name.lower()])} adskiller sig kun i store/små bogstaver.")

    for isl, names in island_labels.items():
        if len(set(names)) > 1:
            errors.append(f"Navnekonflikt: labels {sorted(set(names))} sidder på samme ledningsø.")
        for n in set(names):
            if names.count(n) > 1:
                warns.append(f"Dublet: label '{n}' står {names.count(n)} gange på samme ledningsø.")

    for isl, ss in island_segs.items():
        fset = set()
        for a, b2 in ss:
            for c in cells(a, b2):
                fset.add(frame_of(c))
        if len(fset) > 1 or None in fset:
            what = "krydser en blokramme" if len(fset - {None}) > 1 or (None in fset and len(fset) > 1) else "ligger uden for alle blokrammer"
            errors.append(f"Ledningsø for '{isl_name(isl)}' {what}.")
        # Knæk: hjørner = punkter hvor præcis én vandret og én lodret wire mødes (grad 2).
        deg: Dict[GridPt, List[str]] = defaultdict(list)
        for a, b2 in ss:
            o = "h" if a[1] == b2[1] else "v"
            deg[a].append(o)
            deg[b2].append(o)
        corners = {p for p, os_ in deg.items() if len(os_) == 2 and set(os_) == {"h", "v"}}
        for a, b2 in ss:
            ln = abs(a[0] - b2[0]) + abs(a[1] - b2[1])
            if a in corners and b2 in corners and ln <= 2:
                warns.append(f"Knæk: smalt spring ({ln * G:.2f} mm) i '{isl_name(isl)}' ved ({to_mm(a[0])}, {to_mm(a[1])}) mm.")
        nm = island_labels.get(isl)
        if nm and nm[0] in lbl_nets:
            info.append(f"lbl-net '{nm[0]}': ø med {len(ss)} wire(s), {len(corners)} knæk, blok {sorted(f + 1 if f is not None else 0 for f in fset)}.")

    # lbl-net: højst én label-ø pr. blok (ellers forbindes ben internt i blokken via navne).
    per_block: Dict[Tuple[str, Optional[int]], Set[GridPt]] = defaultdict(set)
    for name, pt, isl in label_island:
        if name in lbl_nets and isl is not None:
            per_block[(name, frame_of(pt))].add(isl)
    for (name, fr), isls in sorted(per_block.items(), key=lambda kv: (kv[0][0], kv[0][1] or -1)):
        if len(isls) > 1:
            errors.append(f"Navne-dublet: lbl-net '{name}' har {len(isls)} adskilte label-øer i blok "
                          f"{fr + 1 if fr is not None else '?'} (skal være ét wire-træ med én label).")
    return {"errors": errors, "warnings": warns, "info": info}


def audit_geometry(sch_path: str) -> Dict[str, List[str]]:
    """
    Geometri-revision af den gemte .kicad_sch, beregnet alene ud fra filens indhold
    (indlejrede lib_symbols + symbolinstanser), uafhængigt af byggerens data:
      * alle wire-punkter, junctions, labels, symbolankre og beregnede benpositioner
        ligger på 1,27 mm-gitteret (tolerance 1e-3 mm)
      * ingen uuid optræder to gange
      * hver label og hvert power-symbol rører en wire eller et ben (intet svæver)
      * hvert komponentben rører en wire, et power-symbol eller en label
    """
    with open(sch_path, "r", encoding="utf-8") as f:
        text = f.read()
    root = sexpr_parse(text)[0]
    errors: List[str] = []
    warns: List[str] = []
    G, TOL = GRID_MM, 1e-3

    def off_grid(v: float) -> bool:
        return abs(v / G - round(v / G)) * G > TOL

    def chk(x: float, y: float, what: str) -> None:
        if off_grid(x) or off_grid(y):
            errors.append(f"Uden for gitter: {what} ved ({x:.4f}, {y:.4f}) mm.")

    def key(x: float, y: float) -> Tuple[int, int]:
        return (int(round(x * 1000)), int(round(y * 1000)))      # µm-nøgle

    # --- uuid-dubletter -------------------------------------------------------
    uu = re.findall(r'\(uuid "([^"]+)"\)', text)
    dup = {u for u in uu if uu.count(u) > 1}
    for u in sorted(dup):
        errors.append(f"uuid '{u}' optræder {uu.count(u)} gange.")

    # --- wires og junctions ----------------------------------------------------
    wires: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
    for w in _children(root, "wire"):
        xy = _children(_child(w, "pts"), "xy")
        a = (float(xy[0][1]), float(xy[0][2]))
        b2 = (float(xy[1][1]), float(xy[1][2]))
        chk(*a, "wire-punkt")
        chk(*b2, "wire-punkt")
        if a[0] != b2[0] and a[1] != b2[1]:
            errors.append(f"Skrå wire ({a} -> {b2}): ikke ortogonal.")
        wires.append((a, b2))
    for j in _children(root, "junction"):
        at = _child(j, "at")
        chk(float(at[1]), float(at[2]), "junction")

    def touches_wire(p: Tuple[float, float]) -> bool:
        for a, b2 in wires:
            if abs(a[0] - b2[0]) < TOL and abs(p[0] - a[0]) < TOL and min(a[1], b2[1]) - TOL <= p[1] <= max(a[1], b2[1]) + TOL:
                return True
            if abs(a[1] - b2[1]) < TOL and abs(p[1] - a[1]) < TOL and min(a[0], b2[0]) - TOL <= p[0] <= max(a[0], b2[0]) + TOL:
                return True
        return False

    # --- indlejrede biblioteksben ----------------------------------------------
    lib_pins: Dict[str, List[Tuple[int, str, float, float]]] = {}
    libs = _child(root, "lib_symbols") or []
    for sym in _children(libs, "symbol"):
        name = unq(sym[1])
        pins: List[Tuple[int, str, float, float]] = []
        for sub in [sym] + _children(sym, "symbol"):
            unit = 0
            if sub is not sym:
                m = re.search(r"_(\d+)_(\d+)$", unq(sub[1]))
                unit = int(m.group(1)) if m else 0
                if m and int(m.group(2)) > 1:
                    continue                                    # alternativ De Morgan-stil
            for pn in _children(sub, "pin"):
                at = _child(pn, "at")
                num = unq((_child(pn, "number") or ["", "?"])[1])
                pins.append((unit, num, float(at[1]), float(at[2])))
        lib_pins[name] = pins

    # --- symbolinstanser -> absolutte benpositioner ----------------------------
    pin_pts: List[Tuple[str, str, Tuple[float, float]]] = []     # (ref, ben, pos) for komponenter
    power_pts: List[Tuple[str, Tuple[float, float]]] = []
    for s in _children(root, "symbol"):
        lib_id = unq(_child(s, "lib_id")[1])
        at = _child(s, "at")
        ox, oy, ang = float(at[1]), float(at[2]), int(float(at[3])) if len(at) > 3 else 0
        chk(ox, oy, f"symbolanker ({lib_id})")
        mir = _child(s, "mirror")
        mir = mir[1] if mir else ""
        unit = int((_child(s, "unit") or ["", "1"])[1])
        ref = "?"
        for p in _children(s, "property"):
            if unq(p[1]) == "Reference":
                ref = unq(p[2])
        is_power = lib_id.startswith("power:")
        ca, sa = round(math.cos(math.radians(ang))), round(math.sin(math.radians(ang)))
        for u, num, px, py in lib_pins.get(lib_id, []):
            if u not in (0, unit):
                continue
            x, y = px, -py                                        # bibliotek: y op -> ark: y ned
            x, y = x * ca + y * sa, -x * sa + y * ca              # rotation mod uret på skærmen
            if mir == "x":
                y = -y
            elif mir == "y":
                x = -x
            pos = (ox + x, oy + y)
            chk(*pos, f"ben {ref}.{num}")
            if is_power:
                power_pts.append((ref, pos))
            else:
                pin_pts.append((ref, num, pos))

    # --- labels ----------------------------------------------------------------
    label_pts: List[Tuple[str, Tuple[float, float]]] = []
    for k in ("label", "global_label"):
        for lb in _children(root, k):
            at = _child(lb, "at")
            p = (float(at[1]), float(at[2]))
            chk(*p, f"label '{unq(lb[1])}'")
            label_pts.append((unq(lb[1]), p))
    nc_pts = {key(float(_child(n, "at")[1]), float(_child(n, "at")[2])) for n in _children(root, "no_connect")}

    comp_keys = defaultdict(int)
    for _r, _n, p in pin_pts:
        comp_keys[key(*p)] += 1
    power_keys = {key(*p) for _r, p in power_pts}
    label_keys = {key(*p) for _n, p in label_pts}

    for name, p in label_pts:
        if not touches_wire(p) and key(*p) not in comp_keys:
            errors.append(f"Svævende label '{name}' ved ({p[0]}, {p[1]}) mm.")
    for ref, p in power_pts:
        if not touches_wire(p) and key(*p) not in comp_keys:
            errors.append(f"Svævende power-symbol {ref} ved ({p[0]}, {p[1]}) mm.")
    for ref, num, p in pin_pts:
        k = key(*p)
        if not (touches_wire(p) or k in power_keys or k in label_keys or k in nc_pts or comp_keys[k] > 1):
            errors.append(f"Uforbundet ben {ref}.{num} ved ({p[0]}, {p[1]}) mm.")
    return {"errors": errors, "warnings": warns,
            "stats": [f"{len(wires)} wires, {len(pin_pts)} komponentben, {len(power_pts)} power-ankre, "
                      f"{len(label_pts)} labels, {len(uu)} uuid'er kontrolleret"]}


def final_truth_check(b: "UniversalProBuilder", sch_path: str, focus: Sequence[str] = ()) -> Dict[str, object]:
    """Samler KiCad-netlistesammenligning og label-revision i én rapport."""
    rep: Dict[str, object] = {"errors": [], "warnings": [], "trace": [], "info": [], "netlist": False}
    nets = kicad_netlist(sch_path)
    if nets is not None:
        rep["netlist"] = True
        c = compare_kicad_netlist(b, nets, focus)
        rep["errors"] += c["errors"]
        rep["warnings"] += c["warnings"]
        rep["trace"] = c["trace"]
    lbl = {n for n, k in b.net_kind.items() if k == "lbl"}
    a = audit_labels(sch_path, lbl, b.net_pins.keys())
    rep["errors"] += a["errors"]
    rep["warnings"] += a["warnings"]
    rep["info"] = a["info"]
    g = audit_geometry(sch_path)
    rep["errors"] += g["errors"]
    rep["warnings"] += g["warnings"]
    rep["info"] += g["stats"]
    return rep


# ---------------------------------------------------------------------------
# Samlet konvertering (bruges af både CLI og GUI)
# ---------------------------------------------------------------------------

def convert(result: ParseResult, out_path: str, max_per_col: int = 3, use_global_labels: bool = False,
            symbol_dir: Optional[str] = None, erc: bool = False,
            focus: Sequence[str] = ()) -> Tuple[UniversalProBuilder, List[str]]:
    """Bygger, validerer, gemmer og (valgfrit) ERC-kontrollerer et diagram. Returnerer (bygger, loglinjer)."""
    proj = os.path.splitext(os.path.basename(out_path))[0]
    b = UniversalProBuilder(proj, max_per_col=max_per_col, use_global_labels=use_global_labels, symbol_dir=symbol_dir)
    b.build(result)
    sexpr = b.render()
    errs = validate_kicad_sexpr(sexpr)
    if errs:
        raise RuntimeError("S-expression-validering fejlede:\n" + "\n".join(errs))
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(sexpr)
    lib_file = b.lib.write_project_library(os.path.dirname(os.path.abspath(out_path)))
    log = [f"[OK] Gemt: {out_path}"]
    if lib_file:
        log.append(f"     Genererede symboler: {lib_file} (registreret i sym-lib-table)")
        # Projekt-sym-lib-table læses kun når der findes en projektfil; opret en minimal, hvis den mangler.
        pro = os.path.splitext(out_path)[0] + ".kicad_pro"
        if not os.path.exists(pro):
            with open(pro, "w", encoding="utf-8", newline="\n") as f:
                json.dump({"meta": {"filename": os.path.basename(pro), "version": 3}}, f, indent=2)
            log.append(f"     Minimal projektfil oprettet: {pro}")
    log += [
           f"     Symbolbibliotek: {b.lib.symbol_dir or 'IKKE FUNDET (reservesymboler)'}",
           f"     Ark: {b.paper} | Blokke: {len(b.block_frames)} | Wires: {sum(len(s) for s in b.segments_by_net.values())}"
           f" | Junctions: {len(set(b.junctions))} | Labels: {len(b.labels)} | Power-symboler: {len(b.power_syms)}"]
    for w in result.warnings + b.lib.warnings:
        log.append(f"  [!] {w}")
    for n in b.fallback_notes:
        log.append(f"  [i] {n}")
    if b.verification_errors:
        log.append(f"  [FEJL] Forbindelsesverifikation: {len(b.verification_errors)} fejl")
        log += [f"         - {e}" for e in b.verification_errors]
    else:
        log.append("  [OK] Forbindelsesverifikation: alle SPICE-knuder er præcis ét net, ingen kortslutninger, ingen løse ender.")
    log += [f"  [!] {w}" for w in b.verification_warnings]
    if erc:
        rep = run_kicad_erc(out_path)
        if rep is None:
            log.append("  [i] kicad-cli ikke fundet – ERC sprunget over.")
        else:
            log.append(f"  [ERC] kicad-cli: {rep['errors']} fejl, {rep['warnings']} advarsler")
            log += [f"        {d}" for d in rep["details"]]
        b.erc_report = rep
    # Endeligt sandhedsvidne: KiCads egen netliste og grafisk label-revision af den gemte fil.
    if erc or focus:
        tc = final_truth_check(b, out_path, focus)
        b.truth_report = tc
        if not tc["netlist"]:
            log.append("  [i] kicad-cli ikke fundet – netliste-sammenligning sprunget over.")
        elif not tc["errors"]:
            log.append("  [OK] KiCad-netliste = SPICE-netliste; label- og geometri-revision uden fejl.")
        if tc["errors"]:
            log.append(f"  [FEJL] Sandhedsvidne (KiCad-netliste/labels): {len(tc['errors'])} fejl")
            log += [f"         - {e}" for e in tc["errors"]]
        log += [f"  [!] {w}" for w in tc["warnings"]]
        log += [f"  [spor] {t}" for t in tc["trace"]]
        log += [f"  [i] {t}" for t in tc["info"]]
    return b, log


# ---------------------------------------------------------------------------
# PySide6-GUI (indlæses kun når GUI'en bruges)
# ---------------------------------------------------------------------------

def run_gui() -> None:
    """Starter den grafiske brugerflade."""
    from PySide6.QtWidgets import (QApplication, QCheckBox, QFileDialog, QGroupBox, QHBoxLayout, QLabel,
                                   QLineEdit, QMainWindow, QMessageBox, QPushButton, QSpinBox, QTextEdit,
                                   QVBoxLayout, QWidget)

    class MainWindow(QMainWindow):
        """Hovedvindue: vælg SPICE-fil, indstillinger, generér diagram."""

        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("Universel SPICE -> KiCad 10-skematik")
            self.resize(900, 640)
            self.parse_result: Optional[ParseResult] = None
            root = QWidget()
            self.setCentralWidget(root)
            lay = QVBoxLayout(root)

            grp_file = QGroupBox("1. Vælg SPICE-fil (.cir, .net, .sp, .lib, .sub, .txt)")
            fl = QHBoxLayout(grp_file)
            self.ed_in = QLineEdit()
            btn_in = QPushButton("Åbn SPICE-fil …")
            btn_in.clicked.connect(self.on_open_spice)
            fl.addWidget(self.ed_in, 1)
            fl.addWidget(btn_in)
            lay.addWidget(grp_file)

            grp_cfg = QGroupBox("2. Layout og eksport")
            cl = QHBoxLayout(grp_cfg)
            cl.addWidget(QLabel("Maks. komponenter pr. kolonne:"))
            self.sp_max_col = QSpinBox()
            self.sp_max_col.setRange(1, 10)
            self.sp_max_col.setValue(3)
            cl.addWidget(self.sp_max_col)
            self.chk_global = QCheckBox("Brug global_label")
            cl.addWidget(self.chk_global)
            self.chk_erc = QCheckBox("Kør KiCad-ERC bagefter")
            self.chk_erc.setChecked(True)
            cl.addWidget(self.chk_erc)
            cl.addStretch(1)
            lay.addWidget(grp_cfg)

            self.log = QTextEdit()
            self.log.setReadOnly(True)
            lay.addWidget(self.log, 1)
            btn = QPushButton("Generér KiCad 10-skematik (.kicad_sch) …")
            btn.setMinimumHeight(40)
            btn.clicked.connect(self.on_save_kicad)
            lay.addWidget(btn)

        def on_open_spice(self) -> None:
            path, _ = QFileDialog.getOpenFileName(self, "Hent SPICE-fil", "",
                                                  "SPICE (*.cir *.net *.sp *.sub *.lib *.txt *.spice);;Alle filer (*.*)")
            if not path:
                return
            self.ed_in.setText(path)
            self.log.clear()
            try:
                res = parse_spice_file(path)
                self.parse_result = res
                self.log.append(f"Indlæst: {path}")
                self.log.append(f"Komponenter: {len(res.components)} | Unikke knuder: {len(res.unique_nodes)}"
                                f" | Subcircuits: {len(res.subckts)} | Modeller: {len(res.models)}")
                for w in res.warnings:
                    self.log.append(f"  [!] {w}")
            except Exception as exc:  # noqa: BLE001 – vis enhver læsefejl for brugeren
                QMessageBox.critical(self, "Læsefejl", str(exc))

        def on_save_kicad(self) -> None:
            if not self.parse_result or not self.parse_result.components:
                QMessageBox.warning(self, "Ingen data", "Åbn først en gyldig SPICE-fil.")
                return
            default_out = os.path.splitext(self.ed_in.text())[0] + ".kicad_sch"
            out_path, _ = QFileDialog.getSaveFileName(self, "Gem KiCad 10-skematik", default_out, "KiCad-skematik (*.kicad_sch)")
            if not out_path:
                return
            try:
                b, log = convert(self.parse_result, out_path, self.sp_max_col.value(),
                                 self.chk_global.isChecked(), erc=self.chk_erc.isChecked())
                for line in log:
                    self.log.append(line)
                if b.verification_errors:
                    QMessageBox.warning(self, "Gemt med fejl", "Diagrammet er gemt, men verifikationen fandt fejl – se loggen.")
                else:
                    QMessageBox.information(self, "Færdig", f"KiCad 10-skematik gemt:\n{out_path}")
            except Exception as exc:  # noqa: BLE001
                QMessageBox.critical(self, "Fejl ved generering", str(exc))

    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


# ---------------------------------------------------------------------------
# Kommandolinje
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    """CLI-indgang. Uden inputfil startes GUI'en."""
    ap = argparse.ArgumentParser(description="Universel SPICE -> KiCad 10-skematik")
    ap.add_argument("input", nargs="?", help="SPICE-netliste (.cir/.net/.sp ...)")
    ap.add_argument("-o", "--output", help="Output .kicad_sch (standard: samme navn som input)")
    ap.add_argument("--max-per-col", type=int, default=3, help="Maks. komponenter pr. kolonne (standard 3)")
    ap.add_argument("--global-labels", action="store_true", help="Brug global_label i stedet for label")
    ap.add_argument("--symbol-dir", help="Sti til KiCads symbolmappe (ellers autodetektion)")
    ap.add_argument("--erc", action="store_true", help="Kør kicad-cli ERC på resultatet")
    ap.add_argument("--fokus", default="", help="Kommasepareret liste af knuder/komponenter der spores i KiCads netliste (f.eks. RV1,FB_NEG,FB_MID)")
    args = ap.parse_args(argv)
    if not args.input:
        run_gui()
        return 0
    res = parse_spice_file(args.input)
    out = args.output or os.path.splitext(args.input)[0] + ".kicad_sch"
    focus = [f.strip() for f in args.fokus.split(",") if f.strip()]
    b, log = convert(res, out, args.max_per_col, args.global_labels, args.symbol_dir, args.erc, focus)
    print("\n".join(log))
    erc_bad = bool(b.erc_report and b.erc_report.get("errors"))
    truth_bad = bool(b.truth_report and b.truth_report.get("errors"))
    return 1 if (b.verification_errors or erc_bad or truth_bad) else 0


if __name__ == "__main__":
    sys.exit(main())
