# Transcribe tables (vision route) and compare routes

Pass D owns this step (see the pass table in `extract_flow.md`).

A table can have up to three routes. Which ones exist depends on what ingest found; each table in
`extractions/02_components.json` lists them in `extraction_routes` and names its image in
`image_path`:

| route | file | present when |
|---|---|---|
| JATS grid (`jats`) | `parsed/tables/<t>.csv`, cells in the table record | the paper has JATS XML |
| PDF text layer (`pdf_text`) | `parsed/tables/<t>.pdf_text.json` | a PDF was acquired and the table caption was found on a page |
| image (`publisher_image`, `pdf_image`) | `image_path`: the publisher's table graphic, else `parsed/tables/<t>.png` rendered from the PDF | the publisher ships a table graphic, or the PDF region could be rendered |

`compare_tables.py` reports both image routes as `vision`.

A JATS-only paper (no PDF, no table graphic) has only the grid: there is nothing to transcribe and
no route to compare; record the table's values from the grid (`table_cell`) and skip this step.
When no image file exists but `parsed/pages/page-NN.png` holds the page (the table record's
`page`), read the table from that page render.

1. If an image route exists, open it. Transcribe every cell (including ±, en-dashes, footnote
   markers, units) into `checks/table_transcriptions.json`:
   `{"table3": {"rows": [["", "A", "B"], ["x", "1.0 ± 0.8", "..."]], "notes": "..."}}`.
2. Run `python scripts/compare_tables.py WORK`. It aligns whichever routes exist (vision grid, JATS
   grid, PDF text) and writes `checks/table_routes.json` (a fragment of
   `transcription_discrepancy` findings) for any cell whose numbers differ between routes. A table
   without a JATS grid, or with fewer than two routes, is reported as "nothing to compare"
   (`checks/table_routes_report.json`).
3. A discrepancy is information, not an error to hide: the version of record (PDF image)
   and the accepted manuscript (JATS) can differ legitimately. Do not edit the routes to agree.
4. When extracting table values, cite the JATS cell (`table`, `cell`) for verification; if JATS
   is missing, cite the image (`figure_read`-style region evidence is not allowed for tables:
   use `table_cell` with the vision transcription and expect the reviewer to confirm it).
