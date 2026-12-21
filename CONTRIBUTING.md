# Sådan bidrager du til spice2kicad

Tak for din interesse i at forbedre **spice2kicad**!

## Rapportering af fejl

Opret et issue på GitHub med:
- En kort beskrivelse af problemet
- Hvilket script det drejer sig om (`spice_to_kicad10_filter.py` eller `spice_to_kicad10_universal.py`)
- En minimal SPICE-fil (`.cir`), der kan reproducere fejlen
- Python-version, PySide6-version og KiCad-version

## Pull Requests

1. Fork repository'et og opret en ny branch fra `main`.
2. Hold ændringer fokuserede og veldokumenterede.
3. Sørg for at genererede `.kicad_sch`-filer består `validate_kicad_sexpr()` og kan åbnes uden fejl i KiCad 10.
4. Opret en pull request med en tydelig beskrivelse af ændringen.

## Licens for bidrag

Ved at indsende et bidrag accepterer du, at det udgives under projektets MIT-licens.