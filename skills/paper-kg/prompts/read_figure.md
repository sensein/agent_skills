# Read figures (S3/S5)

Open each `parsed/figures/<fig>.png` (and the page render in `parsed/pages/` when the crop is
unclear) with your image-reading tool. Read the caption first: it defines panels, symbols,
error bars and significance glyphs.

Record per figure (`extractions/45_figures.json`, key `figures` is already populated by
`02_components.json`; add `panels` by re-declaring the figure with the same id **only** in a
separate update fragment, or put panel-level content in `results`):

1. **Panels** (`FigurePanel`): label, `plot_type`, `x_axis`/`y_axis` as "label [unit] (min–max)",
   `series` (legend entries), `reading_tiers` used (a list).
2. **Tier 1, printed annotations** (`reading_tier: printed_annotation`): text and numbers printed
   inside the image: per-panel Ns, legend values (AUC = 0.79 [0.69, 0.89]), effect sizes over
   bars, significance glyphs. These are exact transcriptions: StatisticValue with
   `extraction_method: figure_read`, evidence `{"figure": "figK", "page": P, "quote": "<the printed text>"}`.
   Map glyphs through the caption legend and record the comparator (e.g. `p < .001`); the
   evidence `quote` is the glyph itself as printed (e.g. `"quote": "+"`) and `raw_text` names it.
3. **Tier 2, qualitative trends** (`qualitative_trend`): direction, ordering, crossings,
   saturation, which group is higher at which range. Record as a Result whose `statement_text`
   says what is visible, `extraction_method: figure_read`, evidence with the figure id.
   These are inputs to claim-vs-evidence checks.
4. **Tier 3, digitized values** (`digitized_value`): only for simple axis-aligned plots. Calibrate
   on two labeled ticks, state the calibration in `rationale`, and give `value_low`/`value_high`
   at least ±2% of the axis range (wider when markers are large or overlap). Never treat a
   digitized value as exact; checks use it with tolerance only.
5. **Inferences** (`extraction_method: inferred`): conclusions that need reasoning across panels
   (e.g. "differences appear only at scales above 5"), with a rationale and the figure evidence.

Do **not** digitize dense or overlapping series, 3-D plots, images without axes, micrographs or
gels (describe them instead, `reading_tier: descriptive`). Boxplot medians and quartiles are
approximate (tier 3).

**Where the tier goes.** Set `reading_tier` (one value) on every StatisticValue you read from a figure, and list the
tiers a panel used in its `reading_tiers`. The tier decides what `value_low`/`value_high` mean:

| tier | `value` | `value_low` / `value_high` |
|---|---|---|
| `printed_annotation` | the printed number | only a range the figure itself prints (e.g. "r = .28–.36"); never your own bounds |
| `digitized_value` | your best reading | your digitization uncertainty (at least ±2% of the axis range) |
| `qualitative_trend`, `descriptive` | omit | omit |

So a printed range and a digitization interval are never confused: the tier tells a reader
(and the checks) whether the bounds came from the paper or from you. A range printed in the
**text** is a text StatisticValue with `value_low`/`value_high` and no tier.

If a number printed in a figure disagrees with the text, extract both; the checks will flag it.
