# Transcribe tables (vision route) and compare routes

Each table may have up to three routes: the JATS grid (`parsed/tables/<t>.csv`), the PDF text
layer (`parsed/tables/<t>.pdf_text.json`) and the rendered image (`parsed/tables/<t>.png`).

1. Open the image. Transcribe every cell (including ±, en-dashes, footnote markers, units) into
   `checks/table_transcriptions.json`:
   `{"table3": {"rows": [["", "A", "B"], ["x", "1.0 ± 0.8", "..."]], "notes": "..."}}`.
2. Run `python scripts/compare_tables.py WORK`. It aligns the vision grid with the JATS grid
   and the PDF text, and writes `checks/table_routes.json` (a fragment of
   `transcription_discrepancy` findings) for any cell whose numbers differ between routes.
3. A discrepancy is information, not an error to hide: the version of record (PDF image)
   and the accepted manuscript (JATS) can differ legitimately. Do not edit the routes to agree.
4. When extracting table values, cite the JATS cell (`table`, `cell`) for verification; if JATS
   is missing, cite the image (`figure_read`-style region evidence is not allowed for tables:
   use `table_cell` with the vision transcription and expect the reviewer to confirm it).
