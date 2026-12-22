#!/usr/bin/env python3
"""S2c (optional): the PDF's reference list from GROBID: entries split and parsed into fields (title, year, DOI,
raw text) by GROBID's trained models, which follow publisher layouts the text-layer rules do not (author-year lists,
unnumbered entries, lists that run across columns and pages).

GROBID runs locally, never with its external consolidation (Crossref) calls, so a private paper stays on the
machine. It is reached in one of two ways:
  $PAPERKG_GROBID_URL    a running GROBID service (e.g. http://localhost:8070); for a private paper only a
                         localhost URL is used
  $PAPERKG_GROBID_IMAGE  an Apptainer image of GROBID (the lab keeps one in group containers); the stage starts it
                         on a free port, sends the PDF, and stops it
Without either, or when GROBID fails, the stage is skipped and references come from the text layer's numbered list.

The result is checked, never silently trusted: extract_components compares GROBID's entry count with the numbering
printed in the paper and keeps the printed list when a complete numbered list disagrees with GROBID.

    python scripts/refs_pdf.py WORK/PAPER [--pdf PATH]
Writes parsed/pdf_references.json.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from pkglib import confidential, mark_stage, now_iso, read_json, read_privacy, write_json  # noqa: E402

TEI = "{http://www.tei-c.org/ns/1.0}"
ENV_URL, ENV_IMAGE = "PAPERKG_GROBID_URL", "PAPERKG_GROBID_IMAGE"
# every GROBID call goes direct: an http_proxy in the environment would otherwise carry a local request (and the
# paper) to the proxy host
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _text(el) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip() if el is not None else ""


def parse_tei(xml: str) -> list[dict]:
    """Entries of a GROBID TEI reference list, in printed order: raw text, label, title, year, DOI."""
    root = ET.fromstring(xml)
    out = []
    for bs in root.iterfind(f".//{TEI}listBibl/{TEI}biblStruct"):  # not a biblStruct of the TEI header
        raw = next((_text(n) for n in bs.iter(f"{TEI}note") if n.get("type") == "raw_reference"), "")
        title = _text(bs.find(f"{TEI}analytic/{TEI}title")) or _text(bs.find(f"{TEI}monogr/{TEI}title"))
        date = bs.find(f".//{TEI}imprint/{TEI}date")
        year = (date.get("when") or _text(date))[:4] if date is not None else ""
        doi = next((_text(i) for i in bs.iter(f"{TEI}idno") if (i.get("type") or "").upper() == "DOI"), "")
        label = next((_text(n) for n in bs.iter(f"{TEI}label")), "")
        if not raw:
            raw = _text(bs)
        e = {"raw_text": raw}
        if label:
            e["label"] = label
        if title:
            e["title"] = title
        if year.isdigit():
            e["year"] = int(year)
        if doi:
            e["doi"] = doi.lower()
        out.append(e)
    return out


def post_pdf(url: str, pdf: Path, timeout: float) -> str:
    b = uuid.uuid4().hex
    parts = []
    # no consolidation: GROBID would query Crossref with the paper's references
    for k, v in (("consolidateCitations", "0"), ("includeRawCitations", "1")):
        parts.append(f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    parts.append(f"--{b}\r\nContent-Disposition: form-data; name=\"input\"; filename=\"paper.pdf\"\r\n"
                 "Content-Type: application/pdf\r\n\r\n".encode() + pdf.read_bytes() + b"\r\n")
    parts.append(f"--{b}--\r\n".encode())
    req = urllib.request.Request(url.rstrip("/") + "/api/processReferences", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    with OPENER.open(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _alive(url: str) -> bool:
    try:
        with OPENER.open(url.rstrip("/") + "/api/isalive", timeout=5) as r:
            return r.read().strip().lower() == b"true"
    except Exception:  # noqa: BLE001  not up yet (refused, reset, a half-started server's bad reply)
        return False


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def apptainer() -> str | None:
    return shutil.which("apptainer") or shutil.which("singularity")


def start_image(image: Path, log: Path, wait: float) -> tuple[subprocess.Popen, str]:
    """Start the GROBID image on free local ports; returns (process, base URL)."""
    port, admin = _free_port(), _free_port()
    opts = f"-Ddw.server.applicationConnectors[0].port={port} -Ddw.server.adminConnectors[0].port={admin}"
    env = {**os.environ, "GROBID_SERVICE_OPTS": opts, "APPTAINERENV_GROBID_SERVICE_OPTS": opts}
    proc = subprocess.Popen([apptainer(), "exec", "--writable-tmpfs", "--pwd", "/opt/grobid", str(image),
                             "./grobid-service/bin/grobid-service"], stdout=log.open("w"), stderr=subprocess.STDOUT,
                            env=env, start_new_session=True)
    url = f"http://127.0.0.1:{port}"
    t = time.time()
    try:
        while time.time() - t < wait:
            if proc.poll() is not None:
                raise RuntimeError(f"GROBID exited with code {proc.returncode}")
            if _alive(url):
                return proc, url
            time.sleep(2)
        raise RuntimeError(f"GROBID did not start within {wait:.0f} s")
    except BaseException:  # never leave a started service behind (errors, Ctrl-C during the wait)
        stop(proc)
        raise


def stop(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, 15)
        proc.wait(timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            pass


def is_local(url: str) -> bool:
    return (urllib.parse.urlparse(url).hostname or "") in ("localhost", "127.0.0.1", "::1")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    ap.add_argument("--pdf", type=Path)
    a = ap.parse_args()
    w = a.work
    pdfp = read_json(w / "parsed" / "pdf_blocks.json", {}) or {}
    pdf = a.pdf or (Path(pdfp["source"]) if pdfp.get("source") else None)
    if pdf is not None and not pdf.is_absolute():
        pdf = w / pdf
    out_path = w / "parsed" / "pdf_references.json"
    out_path.unlink(missing_ok=True)  # never leave a file from an earlier PDF behind
    if pdf is None or not pdf.exists():
        print("references: no parsed PDF (JATS-only is fine)")
        return 0
    url, image = os.environ.get(ENV_URL, "").strip(), os.environ.get(ENV_IMAGE, "").strip()
    private = read_privacy(w) == "private" or confidential()
    if url and private and not is_local(url):
        print(f"references: ${ENV_URL} is not a localhost service; a private paper is not sent to it")
        url = ""
    if not url and not (image and Path(image).exists() and apptainer()):
        why = ("apptainer not on PATH" if image and Path(image).exists() else
               f"${ENV_URL} and ${ENV_IMAGE} are not set" if not image else f"no image at {image}")
        mark_stage(w, "references", "skipped", reason=f"GROBID not available ({why})")
        print(f"references: skipped (GROBID not available: {why}); references come from the text layer's numbered list")
        return 0
    timeout = float(os.environ.get("PAPERKG_GROBID_TIMEOUT", "600"))
    proc = None
    prev_term = signal.getsignal(signal.SIGTERM)

    def on_term(signum, frame):  # a cancelled job stops the service it started
        if proc is not None:
            stop(proc)
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, on_term)
    try:
        with tempfile.TemporaryDirectory(prefix="pkg-grobid-") as td:
            try:
                if not url:
                    proc, url = start_image(Path(image), Path(td) / "grobid.log", timeout)
                xml = post_pdf(url, pdf, timeout)
                version = ""
                try:
                    with OPENER.open(url.rstrip("/") + "/api/version", timeout=10) as r:
                        version = re.sub(r"[^\w.\-]", "", r.read().decode()[:80].split('"version":"')[-1].split('"')[0])
                except OSError:
                    pass
            finally:
                if proc is not None:  # stopped while its log directory still exists
                    stop(proc)
                    proc = None
        entries = parse_tei(xml)
    except Exception as e:  # noqa: BLE001  a failed optional layer never stops the run
        shown = "details withheld (confidential mode)" if confidential() else str(e)[-300:]
        mark_stage(w, "references", "failed", reason=shown)
        print(f"references: GROBID failed; references come from the text layer\n{shown}", file=sys.stderr)
        return 0
    finally:
        signal.signal(signal.SIGTERM, prev_term)
    write_json(out_path, {"source": pdfp.get("source"), "version": pdfp.get("version"), "made_at": now_iso(),
                          "tool": {"name": "grobid", "version": version, "consolidation": False},
                          "entries": entries})
    mark_stage(w, "references", "done", entries=len(entries))
    print(f"references: {len(entries)} entr{'y' if len(entries) == 1 else 'ies'} (grobid {version or '?'}, no consolidation)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
