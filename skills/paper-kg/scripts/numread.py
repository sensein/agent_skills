#!/usr/bin/env python3
"""One reader for printed numbers, shared by quote verification (pkglib, verify_quotes, compare_tables) and the
statistics checks (checks/stats_core, run_checks), so a number that verifies is the number a check computes with.
Standard library only, so checks/stats_core.py can use it on its own."""
from __future__ import annotations

import math
import re

_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−"), "-")


# Printed numbers. Rules (deliberate, documented in references/graph_model.md "Numbers in quotes"):
#  - a comma or a thin/no-break space is a thousands separator only when groups of exactly three digits follow
#    ("1,234", "1 234" with U+2009/U+202F/U+00A0); otherwise it separates numbers: "F(2,57)" is 2 and 57,
#    "[80.1,90.3]" is 80.1 and 90.3, "groups 1,2,3" is 1, 2 and 3 (never 123);
#  - right after "(" or "[" a comma never groups thousands: "F(1,234)" is 1 and 234 (a df pair), never 1234;
#  - a decimal comma ("1,5") is read as two numbers (1 and 5) and never as 1.5: "F(2,57)", "[80,90]" and
#    "conditions 1,5" look the same, and a false match is worse than a false miss (a requote fixes a miss);
#  - a group of zeros never starts a thousands number: "0,036" is a decimal comma (0 and 36 by the rule above),
#    never 36; the statistics checks do not compute with either part (checks/stats_core.parse_number refuses it);
#  - a middle dot between digits is a decimal point ("2·5" = 2.5, the Lancet style);
#  - scientific forms: "1.2e-5", "1.2 e-5", "1.2 × 10−5", "1.2 × 10 − 5" (a superscript flattened by a PDF text
#    layer: a true minus sign only), "1.2x10^-5", "1.2*10^-5", "1.2⋅10^-5", "1.2 × 10⁻⁵" are 1.2e-5; "5 x 10 - 3"
#    (ASCII minus) and a bare "10 − 5" are arithmetic; a spaced "e" needs a decimal mantissa ("Fig 3 e-4" is not);
#  - a sign set apart from its number after "=", "(", "[", "<", ">", ":" or a comma ("n = − 1", "r = − .32") is
#    the number's sign;
#  - number words ("seventeen", "twenty-five", "two hundred") are numbers too, flagged as words, but only as a
#    whole numeric phrase: "two thousand", "twenty-five hundred", "one-sided", "two-way" and the pronoun "one"
#    ("one of the mice", "no one") are not numbers.
_SUP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
_THOU_SEP = ",   "
NUM_RE = re.compile(
    r"(?<![\w.·])(?P<sign>[-+])?"
    r"(?:(?P<thou>(?!0+[" + _THOU_SEP + r"])\d{1,3}(?:[" + _THOU_SEP + r"]\d{3})+)(?![\d])(?:\.(?P<tfrac>\d+))?"
    r"|(?P<int>\d+)(?:[.·](?P<frac>\d+))?"
    r"|\.(?P<lead>\d+))"
    r"(?:[eE](?P<e>[-+]?\d+)|\s?e\s?(?P<e5>[-+]\s?\d+)"
    r"|\s*[x×*⋅∙]\s*10\s*(?:\^\s*(?P<e2>[-+]?\d+)|(?P<e3>[-+]\s?\d+)|(?P<e4>[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)))?"
    r"(?![\d])")
_UNITS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                     "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * i for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()) if w != "_"}
_W = "|".join(sorted(list(_UNITS) + list(_TENS), key=len, reverse=True))
WORD_NUM_RE = re.compile(rf"\b(?:(?P<h>{_W})[\s-]+hundred(?:[\s-]+(?:and[\s-]+)?(?=(?:{_W})\b))?)?"
                         rf"(?:(?P<t>{'|'.join(_TENS)})(?:[\s-]+(?P<u1>{'|'.join(k for k in _UNITS if _UNITS[k] < 10 and k != 'zero')}))?"
                         rf"|(?P<u>{'|'.join(sorted(_UNITS, key=len, reverse=True))}))?\b", re.I)


class NumTok(tuple):
    """One printed number: value, the matched text, span, percent sign after it, the unit of its last printed digit,
    alternative readings accepted only for matching (decimal comma), and whether it was written as words."""
    __slots__ = ()
    _fields = ("value", "text", "start", "end", "pct", "unit", "alts", "word")

    def __new__(cls, *a):
        return tuple.__new__(cls, a)

    value = property(lambda s: s[0]); text = property(lambda s: s[1]); start = property(lambda s: s[2])  # noqa: E702
    end = property(lambda s: s[3]); pct = property(lambda s: s[4]); unit = property(lambda s: s[5])  # noqa: E702
    alts = property(lambda s: s[6]); word = property(lambda s: s[7])  # noqa: E702


def _pct_after(t: str, end: int) -> bool:
    tail = t[end:end + 9].lstrip().lower()
    return tail.startswith("%") or tail.startswith("percent")


_DETACHED_SIGN = re.compile(r"[=(\[<>≤≥:,;]\s*([-+])\s+$")
_SCALE_AFTER = re.compile(r"[\s-]*(?:hundred|thousand|million|billion|trillion|dozen)\b", re.I)
_HYPHEN_WORD = re.compile(r"-[a-z]", re.I)
_PRONOUN_BEFORE = re.compile(r"\b(?:no|each|any|every|this|that|which|the|someone|anyone|everyone)\s+$", re.I)


def whole_number_phrase(t: str, m) -> bool:
    """A number-word match counts only as a complete numeric phrase: not followed by a scale word it did not take
    ("two thousand", "twenty-five hundred"), not a hyphenated compound ("one-sided", "two-way"), and "one" not
    used as a pronoun ("one of", "no one", "one." at a clause end)."""
    tail = t[m.end():]
    if _SCALE_AFTER.match(tail) or _HYPHEN_WORD.match(tail):
        return False
    if m.group(0).strip().lower() == "one":
        if re.match(r"\s+of\b", tail, re.I) or re.match(r"\s*(?:[.,;:)]|$)", tail) or _PRONOUN_BEFORE.search(t[:m.start()]):
            return False
    return True


def _spaced_exponent_ok(m, raw: str) -> bool:
    """The spaced forms are powers only where a text layer flattened one: "1.2 × 10 − 5" with a true minus sign
    (U+2212; "5 x 10 - 3" is arithmetic) and "3.88 e-3" after a mantissa with a decimal point ("Fig 3 e-4" is not
    a number)."""
    if m["e3"] and " " in m["e3"] and raw[m.start("e3")] != "\u2212":
        return False
    if m["e5"] and not (m["frac"] or m["tfrac"] or m["lead"]):
        return False
    s = m.group(0)
    return not (m["e3"] and re.search(r"10\s+[-+]", s) and raw[m.start("e3")] not in "\u2212")


def number_tokens(text: str, words: bool = True, _offset: int = 0, _raw: str | None = None) -> list[NumTok]:
    """Every printed number of `text` (dashes folded to '-'), in order. See the rules above NUM_RE."""
    raw = text or ""
    t = raw.translate(_DASHES)
    out: list[NumTok] = []
    for m in NUM_RE.finditer(t):
        if (m["e3"] or m["e5"]) and not _spaced_exponent_ok(m, raw):
            # not a power: read the mantissa, then the rest of the match ("5 x 10 - 3" is 5, 10 and 3)
            cut = m.end("tfrac") if m["tfrac"] else m.end("thou") if m["thou"] else m.end("frac") if m["frac"] \
                else m.end("int") if m["int"] else m.end("lead")
            out += number_tokens(raw[:cut], words=False)[-1:]
            out += [NumTok(n.value, n.text, n.start + cut, n.end + cut, n.pct, n.unit, n.alts, n.word)
                    for n in number_tokens(raw[cut:m.end()] + raw[m.end():m.end() + 1], words=False)
                    if n.start + cut < m.end()]
            continue
        if m["thou"] and "," in m["thou"] and re.search(r"[(\[]\s*$", t[:m.start()]):
            # "(1,234" / "[80,900": a df pair or an interval, not a thousands group: emit each part on its own
            pos = m.start() + (1 if m["sign"] else 0)
            parts = m["thou"].split(",")
            for k, part in enumerate(parts):
                frac = (m["tfrac"] or "") if k == len(parts) - 1 else ""
                end = pos + len(part) + (len(frac) + 1 if frac else 0)
                sg = -1.0 if (k == 0 and m["sign"] == "-") else 1.0
                out.append(NumTok(sg * float(f"{part}.{frac or 0}"), t[pos:end], pos, end, _pct_after(t, end),
                                  10.0 ** -len(frac), (), False))
                pos += len(part) + 1
            continue
        if m["thou"]:
            ip, frac = re.sub("[" + _THOU_SEP + "]", "", m["thou"]), m["tfrac"] or ""
        elif m["int"]:
            ip, frac = m["int"], m["frac"] or ""
        else:
            ip, frac = "0", m["lead"]
        es = m["e"] or m["e5"] or m["e2"] or m["e3"] or (m["e4"].translate(_SUP) if m["e4"] else None)
        exp = int(es.replace(" ", "")) if es else 0
        sign = -1.0 if m["sign"] == "-" else 1.0
        start, end = m.start(), m.end()
        detached = None if m["sign"] else _DETACHED_SIGN.search(t[:start])
        if detached:  # "n = − 1": the minus set apart belongs to the number
            sign, start = (-1.0 if detached.group(1) == "-" else 1.0), detached.start(1)
        sup = re.match(r"[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+", t[end:])
        if ip == "10" and not frac and not es and sup:  # "10⁻⁵"
            ip, exp, end = "1", int(sup.group(0).translate(_SUP)), end + sup.end()
        val = sign * float(f"{ip}.{frac or 0}e{exp}")
        unit = 10.0 ** (exp - len(frac))
        alts: tuple = ()  # kept for callers; no alternative readings are offered (see the rules above)
        out.append(NumTok(val, t[start:end], start, end, _pct_after(t, end), unit, alts, False))
    if words:
        for m in WORD_NUM_RE.finditer(t):
            if not m.group(0).strip():
                continue
            v = 0
            if m["h"]:
                v += 100 * _UNITS.get(m["h"].lower(), 0) if m["h"].lower() in _UNITS else 0
            if m["t"]:
                v += _TENS[m["t"].lower()] + (_UNITS[m["u1"].lower()] if m["u1"] else 0)
            elif m["u"]:
                v += _UNITS[m["u"].lower()]
            if not (m["h"] or m["t"] or m["u"]) or not whole_number_phrase(t, m):
                continue
            out.append(NumTok(float(v), m.group(0), m.start(), m.end(), _pct_after(t, m.end()), 1.0, (), True))
        out.sort(key=lambda n: n.start)
    return out


def _num_str(n: NumTok) -> str:
    if "e" in n.text.lower() or "10" in n.text and any(c in n.text for c in "x×^⁻⁺⁰¹²³⁴⁵⁶⁷⁸⁹"):
        return f"{n.value:.6g}" if abs(n.value) >= 1e-300 else "0"
    dec = max(0, -int(round(math.log10(n.unit)))) if n.unit < 1 else 0
    return f"{n.value:.{dec}f}" if dec else str(int(round(n.value)))


def numbers_in(s: str) -> list[str]:
    """Printed numbers of `s` as plain numeric strings ("1,234" -> "1234", "2·5" -> "2.5", "1.2 × 10−5" ->
    "1.2e-05"); number words are not included."""
    return [_num_str(n) for n in number_tokens(s, words=False)]
