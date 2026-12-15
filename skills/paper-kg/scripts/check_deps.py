#!/usr/bin/env python3
"""Report which runtime dependencies are present and what each missing one disables."""
from __future__ import annotations

import importlib
import shutil
import sys

PY = [("rdflib", "graph build, validation, CQs"), ("pyshacl", "SHACL validation"), ("jsonschema", "fragment validation"),
      ("yaml", "profiles and guidelines (pyyaml)"), ("requests", "identifier resolution, acquisition, artifact probes"),
      ("lxml", "JATS parsing"), ("pdfplumber", "PDF parsing"), ("pypdf", "PDF metadata"), ("numpy", "checks"),
      ("scipy", "p-value recomputation in checks"), ("linkml", "regenerating schema/generated (optional)")]
BIN = [("pdftoppm", "figure/table crops and page renders (poppler-utils)"), ("pdftotext", "fallback text layer (optional)")]


def _ver(mod: str) -> str:
    from importlib import metadata
    try:
        return metadata.version({"yaml": "pyyaml"}.get(mod, mod))
    except Exception:  # noqa: BLE001
        return ""


def main() -> int:
    missing = 0
    print(f"python {sys.version.split()[0]}")
    if sys.version_info < (3, 10):
        print("  ! Python >= 3.10 is required")
        missing += 1
    for mod, why in PY:
        try:
            m = importlib.import_module(mod)
            print(f"  ok  {mod:11s} {_ver(mod)}")
        except Exception:  # noqa: BLE001
            opt = "optional" in why
            print(f"  {'--' if opt else '!!'}  {mod:11s} missing: {why}")
            missing += 0 if opt else 1
    for b, why in BIN:
        p = shutil.which(b)
        print(f"  {'ok' if p else ('--' if 'optional' in why else '!!')}  {b:11s} {p or 'missing: ' + why}")
        missing += 0 if p or "optional" in why else 1
    print("all required dependencies present" if not missing else f"{missing} required dependency(ies) missing; "
          "pip install -r requirements.txt")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
