#!/usr/bin/env python3
"""S6: verify every quote and every number against the parsed source. Drop what fails.

For each evidence item with a quote:
  - literal substring of a block's raw text           -> verified_exact
  - substring after pkg-norm-v1 normalization          -> verified_normalized
    (also tried across adjacent blocks of one version, for quotes spanning a break)
  - either one, where the quote holds a glyph read from the page image (parsed/glyph_map.json) -> verified_ocr
  - evidence pointing at a table cell is checked against THAT cell
  - evidence pointing at a figure whose quote is not in any text layer
    (printed text inside an image)                      -> visual_region (reviewer checks it)
  - otherwise                                           -> unverified
Block id, page, section path and character offsets are filled from the match.

For each record whose numeric fields (value, n, ci_low, ...) come from text or a
table, at least one of its evidence quotes (or its table cell) must contain the
number (rounding-aware; percent vs proportion accepted). Records read from text,
tables or captions with no verified evidence, and records whose numbers are not
in their evidence, and `inferred` records lacking a rationale or any located
supporting evidence, are DROPPED and counted, never repaired. References to
dropped records are removed and listed. Nothing is paraphrased into place.

    python scripts/verify_quotes.py WORK/PAPER
Reads extractions/merged.json; writes extractions/verified.json and
extractions/verification_report.json.
"""
from __future__ import annotations

import argparse
import copy
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from claim_refs import link_claim_references  # noqa: E402
from pkglib import (GEN_DIR, NORMALIZATION, float_key, mark_stage, normalize_loose, normalize_text, now_iso,  # noqa: E402
                    number_tokens, read_json, say, write_json)

RDFMAP = read_json(GEN_DIR / "rdf_map.json")
TEXTUAL = {"text_stated", "table_cell", "caption_stated"}
NUMERIC_SLOTS = ("value", "n", "numeric_value", "total_n", "ci_low", "ci_high", "n_screened", "n_enrolled", "n_analyzed")
VERIFIED = {"verified_exact", "verified_normalized", "verified_ocr", "judge_confirmed"}


def ocr_dependent(quote: str | None, b: dict, normalized: bool, start: int | None = None) -> bool:
    """Whether a quote located in block b relies on a glyph read from the page image (b["ocr_glyphs"] and
    b["ocr_offsets"], set by parse_pdf/structure_pdf from parsed/glyph_map.json): such a quote is verified_ocr,
    never verified_exact. An exact match at `start` is checked against the read offsets; any other match (after
    normalization, across blocks) counts when it holds a read character at all (a read "−" matches a quoted "-")."""
    read = b.get("ocr_glyphs") or []
    if not read:
        return False
    q = quote if quote is not None else b["text"]
    offs = b.get("ocr_offsets")
    if not normalized and offs is not None and start is not None and start >= 0:
        return any(start <= o < start + len(q) for o in offs)
    if any(g in q for g in read):
        return True
    qn = normalize_text(q)
    return normalized and any(normalize_text(g) and normalize_text(g) in qn for g in read)


def table_key(label: str) -> str:
    return float_key(label, "table") if label else ""


class Corpus:
    def __init__(self, doc: dict):
        self.blocks = doc.get("blocks", [])
        self.by_version = defaultdict(list)
        for b in self.blocks:
            self.by_version[b["version"]].append(b)
        self.cells = {}
        for b in self.blocks:
            if b["kind"] == "table_cell" and b.get("table_label"):
                self.cells[(table_key(b["table_label"]), b["cell"])] = b
        # concatenated normalized text per version for cross-block matches
        self.concat = {}
        for v, bl in self.by_version.items():
            parts, offs, pos = [], [], 0
            for b in bl:
                offs.append((pos, b))
                parts.append(b["text_norm"])
                pos += len(b["text_norm"]) + 1
            self.concat[v] = (" ".join(parts), offs)

    def find(self, quote: str, prefer: str | None = None) -> tuple[str, dict | None, int, int, int]:
        """Return (status, block, start, end, n_occurrences); a match across blocks leaves them in span_blocks."""
        self.span_blocks: list[dict] = []
        order = sorted(self.blocks, key=lambda b: (b["version"] != prefer, b["kind"] == "table_cell"))
        exact = [(b, b["text"].find(quote)) for b in order if quote and quote in b["text"]]
        if exact:
            b, i = exact[0]
            return "verified_exact", b, i, i + len(quote), len(exact)
        qn = normalize_text(quote)
        if not qn:
            return "unverified", None, -1, -1, 0
        norm = [(b, b["text_norm"].find(qn)) for b in order if qn in b["text_norm"]]
        if norm:
            b, i = norm[0]
            return "verified_normalized", b, i, i + len(qn), len(norm)
        for v in ([prefer] if prefer in self.concat else []) + [x for x in self.concat if x != prefer]:
            text, offs = self.concat[v]
            i = text.find(qn)
            if i >= 0:
                blk = max((o for o in offs if o[0] <= i), key=lambda o: o[0])[1]
                # every block the match covers (a read glyph may sit in a later one)
                self.span_blocks = [b for start, b in offs if start < i + len(qn) and start + len(b["text_norm"]) >= i]
                return "verified_normalized", blk, -1, -1, text.count(qn)
        return "unverified", None, -1, -1, 0

    def loose_hit(self, quote: str) -> dict | None:
        q = normalize_loose(quote)
        if len(q) < 15:
            return None
        for b in self.blocks:
            if q in normalize_loose(b["text"]):
                return b
        return None


def num_matches(value: float, texts: list[str]) -> bool:
    """The number must be one whole token of the text, equal to it: 12.4 does not match "12", 3 does not match
    "300", 0.4 does not match "Figure 0". Accepted readings: a proportion recorded for a printed percentage (0.45
    for "45%"), a number written as words (17 for "seventeen"), scientific forms ("1.2 × 10−5"), the decimal
    middle dot ("2·5") and, for a lone "d,dd", the decimal-comma reading (pkglib.number_tokens has the rules)."""
    if value is None:
        return True
    for tok in (tok for t in texts for tok in number_tokens(t)):
        for x in (tok.value,) + tuple(tok.alts):
            for target in ((value, value * 100) if tok.pct else (value,)):
                if math.isclose(target, x, rel_tol=1e-9, abs_tol=1e-12):
                    return True
    return False


def verify_evidence(ev: dict, corpus: Corpus, stats: Counter, notes: list) -> None:
    # a status is the pipeline's to set: merge.py strips any value a fragment supplies, so one present here was
    # set by this stage on an earlier run (judge_confirmed is set by no script today; it would be kept the same way)
    if ev.get("verification") in ("judge_confirmed",):
        stats["judge_confirmed_kept"] += 1
        return
    q = ev.get("quote")
    if q is not None and not normalize_text(q):
        q = None
        ev.pop("quote", None)
    if ev.get("cell") and "/cell/" in str(ev["cell"]):  # accept the cell id form "table1/cell/3,2"
        ev["cell"] = str(ev["cell"]).split("/cell/")[-1]
    if ev.get("table") and ev.get("cell") and (ev["table"], ev["cell"]) in corpus.cells:
        b = corpus.cells[(ev["table"], ev["cell"])]
        # the quote must be the cell text or a part of it; a short cell ("3", "NA") never vouches for a longer quote
        if q is None or normalize_text(q) in b["text_norm"]:
            exact = q is None or q in b["text"]
            at = 0 if q is None else b["text"].find(q)
            ev["verification"] = ("verified_ocr" if ocr_dependent(q, b, not exact, at) else
                                  "verified_exact" if exact else "verified_normalized")
            ev.setdefault("quote", b["text"])
            ev["block_id"], ev["source_version"] = b["block_id"], b["version"]
            if b.get("page"):
                ev.setdefault("page", b["page"])
            stats["cell_verified"] += 1
            return
    if not q:
        if ev.get("figure") or ev.get("table"):
            ev["verification"] = ev.get("verification") or "visual_region"
            stats["region_only"] += 1
        else:
            ev["verification"] = "unverified"
            stats["empty"] += 1
        return
    if ev.get("figure") and len(q.strip()) < 4:
        # a glyph or short label printed inside a figure: matching it in the text layer would
        # only find an unrelated occurrence, so it stays a visual transcription of the figure
        ev["verification"] = "visual_region"
        stats["visual_transcription"] += 1
        return
    status, b, s, e, n = corpus.find(q, ev.get("source_version"))
    if b is not None and any(ocr_dependent(q, x, status == "verified_normalized", s if x is b else None)
                             for x in (corpus.span_blocks or [b])):
        if status == "verified_normalized":
            ev["normalization"] = NORMALIZATION
        status = "verified_ocr"
    if b is not None:
        ev["verification"] = status
        ev["block_id"], ev["source_version"] = b["block_id"], b["version"]
        if b.get("page") and not ev.get("page"):
            ev["page"] = b["page"]
        if b.get("section_path") and not ev.get("section_path"):
            ev["section_path"] = b["section_path"]
        if s >= 0:
            ev["char_start"], ev["char_end"] = s, e
        if status == "verified_normalized":
            ev["normalization"] = NORMALIZATION
        stats[status] += 1
        if n > 1 and len(q) < 25:
            notes.append(f"short quote occurs {n}x, location ambiguous: {q!r}")
        return
    if ev.get("figure"):
        ev["verification"] = "visual_region"
        stats["visual_transcription"] += 1
        return
    ev["verification"] = "unverified"
    stats["unverified"] += 1
    hb = corpus.loose_hit(q)
    notes.append(f"unverified quote{' (loose match in ' + hb['block_id'] + ': check transcription)' if hb else ''}: {q[:120]!r}")


def walk(rec: dict, cls: str, fn) -> None:
    fn(rec, cls)
    for sname, val in rec.items():
        m = RDFMAP["slots"].get(cls, {}).get(sname)
        if m and m["kind"] == "inlined":
            for v in (val if isinstance(val, list) else [val]):
                if isinstance(v, dict):
                    walk(v, m["range"], fn)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    w = a.work
    kg = read_json(w / "extractions" / "merged.json")
    if kg is None:
        sys.exit("run merge.py first")
    corpus = Corpus(read_json(w / "parsed" / "document.json", {"blocks": []}))
    stats, notes = Counter(), []
    dropped: list[dict] = []
    cc = {k: v["range"] for k, v in RDFMAP["slots"]["PaperKG"].items() if v["kind"] == "inlined"}
    evidenced = {c for c, m in RDFMAP["classes"].items() if "EvidencedNode" in m["ancestors"]}

    def check_record(rec: dict, cls: str) -> None:
        for ev in rec.get("evidence") or []:
            verify_evidence(ev, corpus, stats, notes)
        for ev in rec.get("citing_evidence") or []:
            verify_evidence(ev, corpus, stats, notes)

    for key, val in kg.items():
        if key in cc:
            for r in (val if isinstance(val, list) else [val]):
                if isinstance(r, dict):
                    walk(r, cc[key], check_record)

    def keep(rec: dict, cls: str) -> tuple[bool, str]:
        if cls not in evidenced:
            return True, ""
        m = rec.get("extraction_method")
        evs = rec.get("evidence") or []
        if m in TEXTUAL and not any(e.get("verification") in VERIFIED for e in evs):
            return False, "no verified evidence for a text/table/caption-stated record"
        if m == "inferred":
            # an inference is the model's reading: it must say why (rationale) and point at
            # something in the paper that supports it (any located evidence)
            if not (rec.get("rationale") or "").strip():
                return False, "inferred record without a rationale"
            if not any(e.get("verification") not in (None, "unverified") for e in evs):
                return False, "inferred record without located supporting evidence"
        if m in TEXTUAL:
            texts = [e.get("quote") or "" for e in evs if e.get("verification") in VERIFIED]
            for s in NUMERIC_SLOTS:
                v = rec.get(s)
                if isinstance(v, (int, float)) and not isinstance(v, bool) and not num_matches(float(v), texts):
                    return False, f"{s}={v} does not occur in its verified evidence"
        return True, ""

    removed_ids: set[str] = set()

    def prune(rec: dict, cls: str) -> None:
        for sname, val in list(rec.items()):
            m = RDFMAP["slots"].get(cls, {}).get(sname)
            if not m or m["kind"] != "inlined" or not isinstance(val, list):
                continue
            kept = []
            for v in val:
                ok, why = keep(v, m["range"]) if isinstance(v, dict) else (True, "")
                if ok:
                    prune(v, m["range"])
                    kept.append(v)
                else:
                    removed_ids.add(v.get("id", ""))
                    dropped.append({"id": v.get("id"), "class": m["range"], "reason": why, "inlined_in": rec.get("id")})
            rec[sname] = kept

    out = copy.deepcopy(kg)
    for key, val in list(out.items()):
        if key not in cc:
            continue
        cls = cc[key]
        if isinstance(val, list):
            kept = []
            for r in val:
                ok, why = keep(r, cls)
                if ok:
                    prune(r, cls)
                    kept.append(r)
                else:
                    removed_ids.add(r.get("id", ""))
                    dropped.append({"id": r.get("id"), "class": cls, "reason": why})
            out[key] = kept
        elif isinstance(val, dict):
            prune(val, cls)
    # remove references to dropped records; drop links whose endpoints are gone
    cleaned = []

    def scrub(rec: dict, cls: str) -> None:
        for sname, val in list(rec.items()):
            m = RDFMAP["slots"].get(cls, {}).get(sname)
            if not m or m["kind"] != "ref":
                continue
            if isinstance(val, list):
                nv = [x for x in val if x not in removed_ids]
                if len(nv) != len(val):
                    cleaned.append(f"{rec.get('id')}.{sname}")
                rec[sname] = nv
            elif val in removed_ids:
                cleaned.append(f"{rec.get('id')}.{sname}")
                rec.pop(sname)

    for key, val in out.items():
        if key in cc:
            for r in (val if isinstance(val, list) else [val]):
                if isinstance(r, dict):
                    walk(r, cc[key], scrub)
    links = out.get("evidence_links", [])
    out["evidence_links"] = [l for l in links if l.get("link_subject") and l.get("link_object")]
    for l in links:
        if l not in out["evidence_links"]:
            dropped.append({"id": l.get("id"), "class": "EvidenceLink", "reason": "endpoint dropped"})
    # citation links of literature claims, read only from the spans verified above (claim_refs.py)
    cite_links = link_claim_references(out, read_json(w / "parsed" / "document.json", {"blocks": []}),
                                       read_json(w / "parsed" / "jats.json", None))
    write_json(w / "extractions" / "verified.json", out)
    by_class = Counter(d["class"] for d in dropped)
    total_ev = sum(stats[k] for k in ("verified_exact", "verified_normalized", "verified_ocr", "cell_verified", "unverified", "visual_transcription", "region_only", "empty"))
    rep = {"at": now_iso(), "normalization": NORMALIZATION, "evidence": dict(stats), "evidence_total": total_ev,
           "dropped_records": len(dropped), "dropped_by_class": dict(by_class), "dropped": dropped,
           "references_removed": cleaned, "citation_links": cite_links, "notes": notes}
    write_json(w / "extractions" / "verification_report.json", rep)
    mark_stage(w, "verify", "done", dropped=len(dropped), unverified=stats["unverified"])
    print(f"evidence: {dict(stats)}")
    print(f"dropped {len(dropped)} record(s) {dict(by_class)}; references removed: {len(cleaned)}")
    print(f"citation links ({cite_links['mode']}): {cite_links['claims_linked']} literature claim(s) linked to {cite_links['links']} "
          f"reference(s); {len(cite_links['unconfirmed_removed'])} extractor link(s) no marker in the verified span confirms "
          "were removed (such a claim needs a rationale, I22)")
    for d in dropped[:25]:
        say(f"  - {d['class']} {d['id']}: {d['reason']}",
            quiet=f"  - {d['class']} {d['id']}: {re.sub(r'=[^ ]+', '=<value>', d['reason'])}")
    for n in notes[:15]:
        say("  note:", n)  # notes quote the paper
    if notes:
        say(quiet=f"  notes: {len(notes)} (text withheld: confidential mode; see extractions/verification_report.json)")
    if len(dropped) > 25 or len(notes) > 15:
        print(f"  (console shows the first 25 dropped / 15 notes; all {len(dropped)} / {len(notes)} are in "
              "extractions/verification_report.json)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
