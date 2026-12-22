# Testrapport: SPICE-standardkredsløb

Kørt 2026-12-22 01:00 med `koer_alle_tests.py`.

Hvert kredsløb er simuleret uændret i ngspice, LTspice og QSPICE og kontrolleret mod
elektriske krav. Derefter er det konverteret til KiCad 10 med `spice_to_kicad10_universal.py`
og kontrolleret med scriptets forbindelsesverifikation og KiCad-ERC (`kicad-cli`).

## Oversigt

| Kredsløb | ngspice | LTspice | QSPICE | KiCad-konvertering |
|---|---|---|---|---|
| 01_effektforstaerker_50W_klasseAB.cir | PASS | PASS | PASS | PASS (0 fejl / 0 adv.) |
| 02_forforstaerker_40dB.cir | PASS | PASS | PASS | PASS (0 fejl / 0 adv.) |
| 03_praecisionsensretter.cir | PASS | PASS | PASS | PASS (0 fejl / 0 adv.) |
| 04_wienbro_oscillator_diode_AGC.cir | PASS | PASS | PASS | PASS (0 fejl / 0 adv.) |
| 05_faseskift_oscillator.cir | PASS | PASS | PASS | PASS (0 fejl / 0 adv.) |
| 06_colpitts_oscillator_1MHz.cir | PASS | PASS | PASS | PASS (0 fejl / 0 adv.) |
| 07_astabil_multivibrator.cir | PASS | PASS | PASS | PASS (0 fejl / 0 adv.) |
| 08_funktionsgenerator_trekant_firkant.cir | PASS | PASS | PASS | PASS (0 fejl / 0 adv.) |
| 09_PID_regulator.cir | PASS | PASS | PASS | PASS (0 fejl / 0 adv.) |
| 10_instrumenteringsforstaerker.cir | PASS | PASS | PASS | PASS (0 fejl / 0 adv.) |
| 11_sallen_key_lavpas_1kHz.cir | PASS | PASS | PASS | PASS (0 fejl / 0 adv.) |
| 12_spaendingsregulator_5V.cir | PASS | PASS | PASS | PASS (0 fejl / 0 adv.) |

**Resultat: 12 af 12 kredsløb bestået i alle trin.**

## Detaljer

### 01_effektforstaerker_50W_klasseAB.cir

50 W klasse AB effektforstaerker (diskret, Lin-topologi, +/-35 V, 8 ohm)

| Krav | ngspice | LTspice | QSPICE | Grænser |
|---|---|---|---|---|
| Udgangseffekt i 8 ohm | PASS 50.53 | PASS 50.53 | PASS 50.53 | 50 … 70 W |
| Hvilestrøm (Q9) | PASS 121.3 | PASS 121.3 | PASS 121.3 | 50 … 200 mA |
| DC-offset på udgang | PASS -20.09 | PASS -20.1 | PASS -20.1 | -100 … 100 mV |
| Stabilitet (svingning i hvile) | PASS 5.679e-08 | PASS 1.863e-06 | PASS 5.094e-08 | 0 … 10 mVpp |
| THD ved 50 W, 1 kHz | PASS 0.1265 | PASS 0.1265 | PASS 0.1265 | 0 … 0.5 % |

KiCad: 37 komponenter, ark A1, forbindelsesverifikation OK, ERC 0 fejl / 0 adv..

### 02_forforstaerker_40dB.cir

Lavstoejs forforstaerker 40 dB (ikke-inverterende op-amp, +/-15 V)

| Krav | ngspice | LTspice | QSPICE | Grænser |
|---|---|---|---|---|
| Spændingsforstærkning 1 kHz | PASS 40.01 | PASS 40.01 | PASS 40.01 | 39.5 … 40.5 dB |
| THD | PASS 0.002896 | PASS 0.002955 | PASS 0.002894 | 0 … 0.1 % |

KiCad: 11 komponenter, ark A3, forbindelsesverifikation OK, ERC 0 fejl / 0 adv..

### 03_praecisionsensretter.cir

Praecisions-dobbeltensretter (absolutvaerdikreds) med to op-amps, +/-15 V

| Krav | ngspice | LTspice | QSPICE | Grænser |
|---|---|---|---|---|
| Middelværdi (1 Vpk sinus, teori 0,637 V) | PASS 0.6363 | PASS 0.6362 | PASS 0.6362 | 0.62 … 0.65 V |
| Laveste udgangsspænding | PASS -0.05044 | PASS -0.0479 | PASS -0.05011 | -0.1 … 0.05 V |
| Spidsværdi | PASS 0.9999 | PASS 0.9999 | PASS 0.9999 | 0.97 … 1.02 V |

KiCad: 13 komponenter, ark A3, forbindelsesverifikation OK, ERC 0 fejl / 0 adv..

### 04_wienbro_oscillator_diode_AGC.cir

Wien-bro oscillator 1 kHz med diode-amplitudestabilisering (+/-12 V)

| Krav | ngspice | LTspice | QSPICE | Grænser |
|---|---|---|---|---|
| Oscillationsfrekvens | PASS 989.6 | PASS 989.6 | PASS 989.6 | 950 … 1050 Hz |
| Amplitude (stabiliseret) | PASS 6.355 | PASS 6.354 | PASS 6.356 | 3 … 15 Vpp |
| THD | PASS 5.188 | PASS 5.225 | PASS 5.218 | 0 … 10 % |

KiCad: 13 komponenter, ark A3, forbindelsesverifikation OK, ERC 0 fejl / 0 adv..

### 05_faseskift_oscillator.cir

RC-faseskiftoscillator ca. 1 kHz (op-amp, tre hoejpasled, +/-12 V)

| Krav | ngspice | LTspice | QSPICE | Grænser |
|---|---|---|---|---|
| Oscillationsfrekvens | PASS 993 | PASS 993 | PASS 993 | 900 … 1100 Hz |
| Amplitude | PASS 4.018 | PASS 4.017 | PASS 4.019 | 1 … 22 Vpp |

KiCad: 14 komponenter, ark A3, forbindelsesverifikation OK, ERC 0 fejl / 0 adv..

### 06_colpitts_oscillator_1MHz.cir

Colpitts-oscillator ca. 1 MHz (faelles emitter, 2N3904, 12 V)

| Krav | ngspice | LTspice | QSPICE | Grænser |
|---|---|---|---|---|
| Oscillationsfrekvens | PASS 1.019 | PASS 1.022 | PASS 1.013 | 0.95 … 1.1 MHz |
| Amplitude på tankkreds | PASS 12.33 | PASS 12.37 | PASS 12.51 | 1 … 30 Vpp |

KiCad: 11 komponenter, ark A3, forbindelsesverifikation OK, ERC 0 fejl / 0 adv..

### 07_astabil_multivibrator.cir

Astabil multivibrator med to transistorer (9 V), f = 1/(1,386*R*C) ca. 1,5 kHz

| Krav | ngspice | LTspice | QSPICE | Grænser |
|---|---|---|---|---|
| Oscillationsfrekvens | PASS 1463 | PASS 1461 | PASS 1461 | 1300 … 1700 Hz |
| Kollektor lav (mætning) | PASS 0.04655 | PASS 0.05049 | PASS 0.0497 | 0 … 0.3 V |
| Kollektor høj | PASS 9.021 | PASS 9 | PASS 9.003 | 8.5 … 9.1 V |

KiCad: 9 komponenter, ark A3, forbindelsesverifikation OK, ERC 0 fejl / 0 adv..

### 08_funktionsgenerator_trekant_firkant.cir

Funktionsgenerator: integrator + Schmitt-trigger (trekant og firkant), +/-12 V

| Krav | ngspice | LTspice | QSPICE | Grænser |
|---|---|---|---|---|
| Frekvens | PASS 492.2 | PASS 492.2 | PASS 492.2 | 470 … 520 Hz |
| Trekant amplitude | PASS 11.09 | PASS 11.09 | PASS 11.09 | 10 … 12.5 Vpp |
| Firkant amplitude | PASS 22.11 | PASS 22.09 | PASS 22.11 | 20 … 23 Vpp |

KiCad: 9 komponenter, ark A2, forbindelsesverifikation OK, ERC 0 fejl / 0 adv..

### 09_PID_regulator.cir

Analog PID-regulator med op-amps, der styrer en 2. ordens proces (+/-12 V)

| Krav | ngspice | LTspice | QSPICE | Grænser |
|---|---|---|---|---|
| Procesværdi efter indsvingning (setpunkt 1 V) | PASS 0.9997 | PASS 0.9997 | PASS 0.9997 | 0.99 … 1.01 V |
| Oversving | PASS -0.02222 | PASS -0.0222 | PASS -0.0222 | -1 … 15 % |
| Stigetid til 90 % | PASS 24.43 | PASS 24.43 | PASS 24.43 | 0 … 50 ms |

KiCad: 31 komponenter, ark A2, forbindelsesverifikation OK, ERC 0 fejl / 0 adv..

### 10_instrumenteringsforstaerker.cir

Instrumenteringsforstaerker med tre op-amps, G = 1 + 2*10k/200 = 101 (+/-15 V)

| Krav | ngspice | LTspice | QSPICE | Grænser |
|---|---|---|---|---|
| Differentiel forstærkning (teori 101) | PASS 100.4 | PASS 100.4 | PASS 100.4 | 98 … 102 V/V |
| Fællessignal på udgang (2 V CM ind) | PASS -0.005657 | PASS 0.0001014 | PASS 9.989e-05 | -10 … 10 mV |

KiCad: 16 komponenter, ark A3, forbindelsesverifikation OK, ERC 0 fejl / 0 adv..

### 11_sallen_key_lavpas_1kHz.cir

Sallen-Key 2. ordens Butterworth-lavpasfilter, fc ca. 1 kHz, enhedsforstaerkning

| Krav | ngspice | LTspice | QSPICE | Grænser |
|---|---|---|---|---|
| DC-forstærkning (pasbånd) | PASS 1 | PASS 1 | PASS 1 | 0.98 … 1.02 V/V |
| Dæmpning ved 10 kHz (teori -40 dB) | PASS -39.63 | PASS -39.64 | PASS -39.63 | -43 … -37 dB |

KiCad: 10 komponenter, ark A3, forbindelsesverifikation OK, ERC 0 fejl / 0 adv..

### 12_spaendingsregulator_5V.cir

Lineaer 5 V spaendingsregulator: zenerreference, op-amp fejlforstaerker,

| Krav | ngspice | LTspice | QSPICE | Grænser |
|---|---|---|---|---|
| Udgangsspænding | PASS 5.003 | PASS 5.003 | PASS 5.003 | 4.9 … 5.1 V |
| Brum på udgang (1 Vpp ind) | PASS 7.906 | PASS 7.906 | PASS 7.906 | 0 … 20 mVpp |

KiCad: 14 komponenter, ark A3, forbindelsesverifikation OK, ERC 0 fejl / 0 adv..
