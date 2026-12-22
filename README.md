# spice2kicad

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.8%2B-green.svg)](https://www.python.org/)
[![GUI](https://img.shields.io/badge/GUI-PySide6-41CD52.svg)](https://doc.qt.io/qtforpython/)
[![KiCad](https://img.shields.io/badge/KiCad-10.0%20S--expression-314CB0.svg)](https://www.kicad.org/)

**spice2kicad** er et open source Python-værktøjssæt med PySide6-brugerflade, der konverterer SPICE-netlister (`.cir`, `.net`, `.sp`, `.lib`, `.sub`, `.txt`) direkte til åbningsklare **KiCad 10 schematics** (`.kicad_sch`).

Projektet er udviklet og vedligeholdt af **Jan Engelbrecht Pedersen** ([JEP-Electronics](https://jep-electronics.dk)) og udgivet frit under MIT-licensen.

---

## Indholdsfortegnelse

1. [Oversigt og funktioner](#oversigt-og-funktioner)
2. [Værktøjerne i dette repository](#værktøjerne-i-dette-repository)
3. [Arkitektur og tekniske detaljer](#arkitektur-og-tekniske-detaljer)
4. [Systemkrav og installation](#systemkrav-og-installation)
5. [Kom godt i gang](#kom-godt-i-gang)
6. [Understøttede SPICE-elementer og topologier](#understøttede-spice-elementer-og-topologier)
7. [KiCad 10 S-expression og indbygget validering](#kicad-10-s-expression-og-indbygget-validering)
8. [Eksempler på SPICE-filer](#eksempler-på-spice-filer)
9. [Repository-struktur](#repository-struktur)
10. [Begrænsninger og kendte forhold](#begrænsninger-og-kendte-forhold)
11. [Fejlfinding](#fejlfinding)
12. [Bidrag og udvikling](#bidrag-og-udvikling)
13. [Licens](#licens)

---

## Oversigt og funktioner

At overføre et simuleret kredsløb fra SPICE til KiCad manuelt er tidskrævende og fejlbehæftet. **spice2kicad** løser opgaven ved at generere gyldige **KiCad 10 S-expression**-filer (`.kicad_sch`) med **indlejrede `lib_symbols`**, så de genererede diagrammer åbner direkte i KiCad 10 uden behov for eksterne symbolbiblioteker.

### Centrale egenskaber

* **Indlejrede symbolbiblioteker:** Alle nødvendige symboler (`Device:R`, `Device:C`, `Device:L`, `Device:D`, `Simulation_SPICE:VDC`, `Simulation_SPICE:IDC`, `power:GND`, `Custom:OPAMP` samt dynamiske `Generic:SUBCKT_<N>P`) indlejres direkte i `.kicad_sch`-filen.
* **Præcis grid-alignment:** Alle komponenter, pins, wires, labels og junctions snappes automatisk til KiCads standard **1,27 mm (50 mil)** grid.
* **To specialiserede GUI-værktøjer:** Én dedikeret filtergenerator med ægte wires mellem kaskadekoblede trin og én universel netliste-konverter til vilkårlige kredsløb.
* **Unikke UUIDv4-identifikatorer:** Hvert eneste objekt (ark, symbol, pin, wire, label, junction) tildeles et unikt UUIDv4, som KiCad 10 kræver.
* **Automatisk selvtest:** Den universelle konverter validerer parentesbalance, UUID-unikhed og obligatoriske S-expression-blokke før filen skrives til disk.

---

## Værktøjerne i dette repository

Repository'et indeholder to selvstændige Python-applikationer:

| Fil | Formål | Forbindelsesmetode | Arkstørrelse |
| :--- | :--- | :--- | :--- |
| **`spice_to_kicad10_filter.py`** | Specialiseret generator til 1.–10. ordens aktive filtre (`SK_LP`, `SK_HP`, `MFB_LP`, `MFB_HP`, `MFB_BP`) | Fuld ortogonal ledningsføring (wires + junction-prikker) mellem trin; labels ved `VIN`, `VOUT` og rækkeskift | A3 |
| **`spice_to_kicad10_universal.py`** | Universel konverter til vilkårlige SPICE-netlister med passive komponenter, kilder, halvledere og `.subckt` | Korte wire-stubs med `label` (eller valgfri `global_label`) samt automatisk `power:GND`-tilslutning | Automatisk A3 / A2 / A1 efter komponentantal |

---

## Arkitektur og tekniske detaljer

### 1. Filtergenerator (`spice_to_kicad10_filter.py`)

* **Auto-detektion af topologi og orden:** Analyserer nøgleord i SPICE-filen (`sallen`, `mfb`, `rauch`, `bp`, `hp` m.fl.) samt antallet af fundne `R`-, `C`- og opamp (`X`)-komponenter.
* **Manuel overstyring:** Brugeren kan til enhver tid overstyre både topologi og orden (1–10) i GUI'en.
* **Ulige orden:** Ved ulige filterorden (fx 3., 5. eller 7. orden) indsættes automatisk et passivt 1. ordens RC-trin (`RC_LP` eller `RC_HP`) forrest i kaskaden, efterfulgt af `N // 2` aktive 2. ordens trin.
* **Række-layout:** Placerer op til 3 trin pr. række på et A3-ark med tydelig mærkning (`Trin 1: ...`) og automatisk rækkeskift via `STAGE_<i>_OUT`-labels ved 6.–10. orden.
* **Understøttede filtyper:** `.cir`, `.net`, `.sp`, `.sub`, `.lib`, `.txt`, `.asc`, `.qsch`.

### 2. Universal konverter (`spice_to_kicad10_universal.py`)

* **Robust SPICE-parser:**
  * Håndterer linjefortsættelser (`+` i starten af linjen).
  * Fjerner kommentarer (`*`-linjer samt inline-kommentarer efter `;`).
  * Adskiller `.subckt ... .ends`-definitioner fra top-niveau kredsløbet, så interne subcircuit-komponenter ikke blandes ind i hoveddiagrammet.
  * Udtrækker `key=val`-parametre uden at forveksle dem med knudenavne eller modelnavne.
* **Dynamiske subcircuit-symboler:** Genererer automatisk `Generic:SUBCKT_<N>P`-bokse med pins fordelt jævnt mellem venstre og højre side. Pinnavne arves fra `.subckt`-headeren, eller navngives automatisk for standardkomponenter (`Q`: C/B/E, `J`: D/G/S, `M`: D/G/S/B).
* **Automatisk stel-detektion:** Følgende knudenavne (case-insensitive) forbindes automatisk til et `power:GND`-symbol:
  `0`, `gnd`, `agnd`, `dgnd`, `pgnd`, `vss`, `gnda`, `gndd`, `com`.
* **Visuel gruppering:** Sorterer automatisk komponenterne i rækkefølgen *kilder* (`V`, `I`) -> *passive/dioder* (`R`, `C`, `L`, `D`) -> *aktive/subcircuits* (`Q`, `J`, `M`, `E`, `G`, `H`, `F`, `X`) og placerer dem i et kollisionsfrit gitter:
  * Op til 24 komponenter: 4 kolonner (A3)
  * 25–36 komponenter: 6 kolonner (A3)
  * 37–60 komponenter: 6 kolonner (A2)
  * 61–80 komponenter: 8 kolonner (A2)
  * Over 80 komponenter: 8 kolonner (A1)

---

## Systemkrav og installation

### Forudsætninger

* **Python 3.8** eller nyere
* **PySide6** (Qt for Python)
* **KiCad 10** (til at åbne og redigere de genererede `.kicad_sch`-filer)

### Installation

1. Klon repository'et:
   ```bash
   git clone https://github.com/janengelbrecht/spice2kicad.git
   cd spice2kicad
   ```

2. (Anbefalet) Opret og aktivér et virtuelt miljø:
   ```bash
   python -m venv .venv
   # Windows:
   .venv\Scripts\activate
   # Linux / macOS:
   source .venv/bin/activate
   ```

3. Installér afhængigheder:
   ```bash
   pip install -r requirements.txt
   ```

---

## Kom godt i gang

### Kør filtergeneratoren (aktive filtre, 1.–10. orden)

```bash
python spice_to_kicad10_filter.py
```

1. Klik på **Åbn SPICE-fil...** og vælg din `.cir`-fil (fx `examples/sallen_key_lp_4th.cir`).
2. Kontrollér den auto-genkendte topologi og orden i logfeltet – eller vælg dem manuelt i rullemenuen og spinboxen.
3. Klik på **Gem KiCad 10 Schematic (.kicad_sch)...** og vælg destinationssti.
4. Åbn den genererede `.kicad_sch`-fil i KiCad 10.

### Kør den universelle konverter (alle SPICE-netlister)

```bash
python spice_to_kicad10_universal.py
```

1. Klik på **Åbn SPICE-fil...** og vælg din netliste (fx `examples/universal_amplifier.cir`).
2. Vælg evt. **Brug global_label i stedet for lokal label**, hvis diagrammet skal indgå i et hierarkisk KiCad-projekt eller have globale forbindelser på tværs af ark.
3. Klik på **Generer, validér og gem KiCad 10 Schematic (.kicad_sch)...**.
4. Programmet kører automatisk selvtest (parentesbalance, UUID-unikhed, påkrævede blokke) og gemmer filen, hvis alt er OK.

---

## Understøttede SPICE-elementer og topologier

### Filtertopologier (`spice_to_kicad10_filter.py`)

| Kode | Topologi | Understøttet orden | Komponenter pr. 2. ordens trin |
| :--- | :--- | :--- | :--- |
| `SK_LP` | Sallen-Key Low-Pass | 1.–10. orden | 2 R, 2 C, 1 opamp |
| `SK_HP` | Sallen-Key High-Pass | 1.–10. orden | 2 R, 2 C, 1 opamp |
| `MFB_LP` | Multiple Feedback Low-Pass | 1.–10. orden | 3 R, 2 C, 1 opamp |
| `MFB_HP` | Multiple Feedback High-Pass | 1.–10. orden | 2 R, 3 C, 1 opamp |
| `MFB_BP` | Multiple Feedback Band-Pass | 2.–10. orden (kun lige) | 3 R, 2 C, 1 opamp |

### SPICE-elementer (`spice_to_kicad10_universal.py`)

| Præfiks | Elementtype | KiCad-symbol | Knuder |
| :--- | :--- | :--- | :--- |
| `R` | Modstand | `Device:R` | 2 (`n1`, `n2`) |
| `C` | Kondensator | `Device:C` | 2 (`n1`, `n2`) |
| `L` | Spole | `Device:L` | 2 (`n1`, `n2`) |
| `D` | Diode | `Device:D` | 2 (`anode`, `katode` – mappes korrekt til pin 2/1) |
| `V` | Spændingskilde | `Simulation_SPICE:VDC` | 2 (`+`, `-`) |
| `I` | Strømkilde | `Simulation_SPICE:IDC` | 2 (`+`, `-`) |
| `Q` | Bipolar transistor (BJT) | `Generic:SUBCKT_3P` (C, B, E) | 3 (evt. 4 med substrate) |
| `J` | JFET | `Generic:SUBCKT_3P` (D, G, S) | 3 |
| `M` | MOSFET | `Generic:SUBCKT_4P` (D, G, S, B) | 4 |
| `E`, `G` | Spændingsstyrede kilder | `Generic:SUBCKT_4P` | 4 |
| `H`, `F` | Strømstyrede kilder | `Generic:SUBCKT_2P` | 2 |
| `X` | Subcircuit / IC / OpAmp | `Generic:SUBCKT_<N>P` | Vilkårligt antal N |

---

## KiCad 10 S-expression og indbygget validering

De genererede filer bruger KiCad 10-headeren:

```lisp
(kicad_sch (version 20250114) (generator "eeschema") (generator_version "10.0")
```

I `spice_to_kicad10_universal.py` kører funktionen `validate_kicad_sexpr()` tre kontroller før filen gemmes:

1. **Parentesbalance:** Verificerer at alle `(` og `)` balancerer uden for tekststrenge, og at der ikke findes uafsluttede `"`.
2. **UUID-unikhed:** Tjekker med regex at ingen UUIDv4-værdier er dublerede.
3. **Obligatoriske blokke:** Sikrer at `(kicad_sch`, `(lib_symbols` og `(sheet_instances` alle er til stede.

---

## Eksempler på SPICE-filer

I mappen `examples/` findes klar-til-brug testfiler:

* `examples/sallen_key_lp_4th.cir` – 4. ordens Sallen-Key lavpasfilter (2 kaskadekoblede trin) til `spice_to_kicad10_filter.py`.
* `examples/universal_amplifier.cir` – Blandet SPICE-netliste med forsyning, BJT, modstande, kondensatorer og `.subckt`-reference til `spice_to_kicad10_universal.py`.

---

## Repository-struktur

```text
spice2kicad/
├── .github/
│   └── ISSUE_TEMPLATE/
│       └── bug_report.md
├── examples/
│   ├── sallen_key_lp_4th.cir
│   └── universal_amplifier.cir
├── .gitignore
├── CONTRIBUTING.md
├── LICENSE
├── README.md
├── requirements.txt
├── spice_to_kicad10_filter.py
└── spice_to_kicad10_universal.py
```

---

## Begrænsninger og kendte forhold

* **Footprints er tomme:** Symboler genereres med tom `Footprint`-property (`""`). Før PCB-layout i KiCad skal du tilknytte footprints via *Assign Footprints*.
* **Visuel topologi i universal-konverteren:** `spice_to_kicad10_universal.py` forbinder komponenter elektrisk korrekt via net-labels og GND-symboler i et gitter, men forsøger ikke at auto-route lange wires mellem vilkårlige knuder.
* **Diode/transistor-symboler:** I den universelle konverter bruger `Q`, `J` og `M` generiske boks-symboler med tydelige pinnavne (`C/B/E`, `D/G/S`, `D/G/S/B`) for at give høj elektrisk overensstemmelse med SPICE-pinrækkefølgen.
* **Filterparser:** `spice_to_kicad10_filter.py` fordeler `R`, `C` og `X` fortløbende i den rækkefølge, de optræder i filen. Kontrollér at komponentværdierne matcher det ønskede trin, hvis filen er skrevet i utraditionel rækkefølge.

---

## Fejlfinding

* **`ModuleNotFoundError: No module named 'PySide6'`:**
  Installér afhængighederne med `pip install -r requirements.txt` i det aktive Python-miljø.
* **KiCad melder om manglende symboler:**
  Kontrollér at du ikke har fjernet `(lib_symbols ...)`-blokken i `.kicad_sch`-filen. Alle symboler er indlejret direkte i filen.
* **Ingen komponenter fundet ved åbning:**
  Sørg for at SPICE-linjerne starter med gyldige præfikser (`R`, `C`, `L`, `D`, `Q`, `J`, `M`, `V`, `I`, `E`, `G`, `H`, `F`, `X`) og ikke er udkommenteret med `*`.

---

## Bidrag og udvikling

Bidrag er meget velkomne! Læs [CONTRIBUTING.md](CONTRIBUTING.md) for retningslinjer om fejlrettelser, pull requests og forslag til nye funktioner.

---

## Licens

Dette projekt er udgivet under **MIT-licensen**. Se [LICENSE](LICENSE) for den fulde licenstekst.

## Ekstra eksempel filer

orstaerker_50W_klasseAB.cir | Diskret 50 W klasse AB, ±35 V, 8 Ω, Darlington-udgang | 50,5 W, THD 0,13 %, hvilestrøm 121 mA |
| 02_forforstaerker_40dB.cir | Op-amp forforstærker, AC-koblet | 40,0 dB, THD 0,003 % |
| 03_praecisionsensretter.cir | Præcisions-dobbeltensretter (absolutværdi) | middelværdi 0,636 V (teori 0,637) |
| 04_wienbro_oscillator_diode_AGC.cir | Wien-bro oscillator med diode-AGC | 990 Hz, 6,4 Vpp |
| 05_faseskift_oscillator.cir | RC-faseskiftoscillator | ca. 990 Hz |
| 06_colpitts_oscillator_1MHz.cir | Colpitts-oscillator, 2N3904 | 1,02 MHz |
| 07_astabil_multivibrator.cir | Astabil multivibrator, 2 transistorer | 1,46 kHz |
| 08_funktionsgenerator_trekant_firkant.cir | Integrator + Schmitt-trigger | 492 Hz, trekant ±5,5 V |
| 09_PID_regulator.cir | Analog PID styrer 2. ordens proces | 0,9997 V ved setpunkt 1 V, intet oversving |
| 10_instrumenteringsforstaerker.cir | 3-op-amp INA, G = 101 | G = 100,4, CM-afvisning OK |
| 11_sallen_key_lavpas_1kHz.cir | Sallen-Key Butterworth 1 kHz | −39,6 dB ved 10 kHz |
| 12_spaendingsregulator_5V.cir | Lineær 5 V regulator m. strømbegrænsning | 5,003 V, 7,9 mVpp brum (1 Vpp ind) |


Bemærk: op-amp-kredsløbene bruger en generisk makromodel (`OPAMP_GEN`: 100 dB, 1 MHz GBW, 1 V/µs).
Transistormodellerne er generiske/typiske og ikke producentmodeller.
