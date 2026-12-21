# Read figures (S3/S5)

Open each `parsed/figures/<fig>.png` (and the page render in `parsed/pages/` when the crop is
unclear) with your image-reading tool. Read the caption first: it defines panels, symbols,
error bars and significance glyphs.

Pass D owns this step. Record per figure in `extractions/45_figures.json`. The `figures` records
already exist (from `02_components.json`); to add `panels`, re-declare each figure in
`45_figures.json` with the same `id` and the `panels` list (copy the figure's other slots or leave
them out). **Merge rule:** a later declaration of a record may add slots the first one lacks and
items to list slots (panels are appended), but may not change a value already set; such a change is
reported as a conflict. Set `"_overlay": true` at the top of the fragment only when you mean to
replace records wholesale (the review overlay does this). Panel-level numbers go in `results`.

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
   digitized value as exact; checks use it with tolerance only (`same_quantity_equal` compares
   the `value_low`–`value_high` band, never a printed number).
   **Quote of a digitized value:** the evidence `quote` is the axis title or legend entry that
   names the quantity (e.g. "Hit rate (%)"), or no quote at all (figure region only:
   `{"figure": "fig3", "page": 6}`); **never a tick label**. `raw_text` describes the reading
   ("read off the y axis, calibrated on ticks 0 and 100"), not a number printed on the axis. The
   checks ignore a digitized value's quote and raw_text when locating numbers, so a tick label
   can never stand in for a reading.
5. **Inferences** (`extraction_method: inferred`): conclusions that need reasoning across panels
   (e.g. "differences appear only at scales above 5"), with a rationale and the figure evidence.

Do **not** digitize dense or overlapping series, 3-D plots, images without axes, micrographs or
gels (describe them instead, `reading_tier: descriptive`). Boxplot medians and quartiles are
approximate (tier 3).

**Where the tier goes.** Set `reading_tier` (one value) on every StatisticValue you digitize or read a number from, and list the
tiers a panel used in its `reading_tiers`. The tier decides what `value_low`/`value_high` mean:

| tier | `value` | `value_low` / `value_high` |
|---|---|---|
| `printed_annotation` | the printed number | only a range the figure itself prints (e.g. "r = .28–.36"); never your own bounds |
| `digitized_value` | your best reading | your digitization uncertainty (at least ±2% of the axis range) |
| `qualitative_trend`, `descriptive` | not a StatisticValue: no `value` to give | not a StatisticValue: nothing to bound |

A `qualitative_trend` or `descriptive` reading has no number, so it is never a StatisticValue (SHACL I5 requires a
`figure_read` value to carry either a printed quote or both `value_low` and `value_high`; the local figure pass only
offers `printed_annotation` and `digitized_value` as a value's tier). Write the trend in the Result's `statement_text`
(and `rationale`), with evidence that names the figure and page; the figure region alone is enough evidence for a
trend (`{"figure": "fig3", "page": 6}`). List the tier in the panel's `reading_tiers`.

So a printed range and a digitization interval are never confused: the tier tells a reader
(and the checks) whether the bounds came from the paper or from you. A range printed in the
**text** is a text StatisticValue with `value_low`/`value_high` and no tier.

If a number printed in a figure disagrees with the text, extract both; the checks will flag it.
