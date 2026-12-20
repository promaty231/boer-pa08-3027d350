#!/usr/bin/env python3
"""
Pre-flight PDF triage and diagnostic inspector for research PDF parsing.

Zero mandatory third-party dependencies: runs with Python 3 stdlib and
opportunistically uses pymupdf (fitz), pdfplumber, pypdf/PyPDF2,
pdftotext/pdfinfo, pdftoppm, and tesseract when available.

Usage:
    python scripts/pdf_triage.py <pdf_path> [--out triage.json] [--rules rules.json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CID_RE = re.compile(r"\(cid:\d+\)")
MATH_CHAR_SET = set(
    "αβγδεζηθικλμνξοπρστυφχψωΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩϑϕϖ"
    "±×÷−≤≥≠≈≡∞∂∫∑∏√∇∈∉⊂⊃⊆⊇∪∩→←↔⇒⇔∀∃°µ·⋅⊗⊕∅∧∨¬∝′″"
)

DEFAULT_THRESHOLDS = {
    "header_zone_ratio": 0.10,
    "footer_zone_ratio": 0.90,
    "footnote_zone_ratio": 0.76,
    "recurring_hf_min_page_ratio": 0.40,
    "scanned_min_chars_per_page": 40,
    "scanned_min_image_cover_ratio": 0.30,
    "garbled_ratio_warning": 0.03,
    "garbled_ratio_critical": 0.12,
    "min_column_gutter_ratio": 0.016,
    "spanning_block_width_ratio": 0.56,
    "paragraph_gap_multiplier": 1.42,
    "superscript_y_offset_ratio": -0.14,
    "subscript_y_offset_ratio": 0.12,
    "script_max_size_ratio": 0.88,
    "ocr_low_confidence_threshold": 70.0,
}

DEFAULT_SYMBOL_PUA_MAP = {
    "\uf02d": "\u2212",
    "\uf0b1": "\u00b1",
    "\uf0b4": "\u00d7",
    "\uf0b7": "\u2022",
    "\uf0b8": "\u00f7",
    "\uf0a3": "\u2264",
    "\uf0b3": "\u2265",
    "\uf0b9": "\u2260",
    "\uf0bb": "\u2248",
    "\uf0a5": "\u221e",
    "\uf0ae": "\u2192",
    "\uf0d6": "\u221a",
}


def load_rules(rules_path: Optional[str] = None) -> Dict[str, Any]:
    """Load symbol and layout rules JSON, falling back to bundled or defaults."""
    candidates: List[Path] = []
    if rules_path:
        candidates.append(Path(rules_path))
    script_dir = Path(__file__).resolve().parent
    candidates.append(script_dir.parent / "references" / "symbol_and_layout_rules.json")
    for cand in candidates:
        if cand.is_file():
            try:
                with cand.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
                merged = dict(DEFAULT_THRESHOLDS)
                merged.update(data.get("thresholds", {}))
                data["thresholds"] = merged
                return data
            except Exception:
                pass
    return {
        "schema_version": "1.0.0-fallback",
        "thresholds": dict(DEFAULT_THRESHOLDS),
        "ligature_map": {
            "\ufb00": "ff",
            "\ufb01": "fi",
            "\ufb02": "fl",
            "\ufb03": "ffi",
            "\ufb04": "ffl",
            "\u00ad": "",
            "\u00a0": " ",
            "\u200b": "",
        },
        "symbol_font_keywords": ["symbol", "standardsyml"],
        "math_font_keywords": ["cmmi", "cmsy", "symbol", "math", "stix"],
        "symbol_font_map": {},
        "patterns": {},
    }


def import_pymupdf():
    """Opportunistically import pymupdf (preferred) or legacy fitz."""
    try:
        import pymupdf  # type: ignore

        return pymupdf
    except Exception:
        try:
            import fitz  # type: ignore

            return fitz
        except Exception:
            return None


def detect_backends() -> Dict[str, Any]:
    """Detect available Python PDF libraries and CLI tools."""
    backends: Dict[str, Any] = {
        "pymupdf": False,
        "pdfplumber": False,
        "pypdf": False,
        "PyPDF2": False,
        "PIL": False,
        "pdftotext": None,
        "pdfinfo": None,
        "pdftoppm": None,
        "tesseract": None,
    }
    if import_pymupdf() is not None:
        backends["pymupdf"] = True
    for mod in ("pdfplumber", "pypdf", "PyPDF2", "PIL"):
        try:
            __import__(mod)
            backends[mod] = True
        except Exception:
            backends[mod] = False
    for cmd in ("pdftotext", "pdfinfo", "pdftoppm", "tesseract"):
        backends[cmd] = shutil.which(cmd)
    return backends


def select_primary_backend(backends: Dict[str, Any]) -> str:
    """Rank and select the best available PDF text/layout extraction backend."""
    if backends.get("pymupdf"):
        return "pymupdf"
    if backends.get("pdfplumber"):
        return "pdfplumber"
    if backends.get("pypdf"):
        return "pypdf"
    if backends.get("PyPDF2"):
        return "PyPDF2"
    if backends.get("pdftotext"):
        return "pdftotext"
    return "stdlib_raw"


def sha256_short(path: Path, n: int = 16) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()[:n]


def normalize_text(
    text: str,
    ligature_map: Optional[Dict[str, str]] = None,
    symbol_pua_map: Optional[Dict[str, str]] = None,
) -> str:
    """
    Normalize ligatures, invisible characters, Adobe/MS Symbol PUA codepoints
    (U+F020..U+F0FF), and Mathematical Alphanumeric Symbols (U+1D400..U+1D7FF)
    without altering scientific meaning or discarding Unicode math operators.
    """
    if not text:
        return ""
    out = text
    lmap = ligature_map or {}
    for k, v in lmap.items():
        if k in out:
            out = out.replace(k, v)
    pmap = symbol_pua_map if symbol_pua_map is not None else DEFAULT_SYMBOL_PUA_MAP
    if pmap and any("\uf000" <= ch <= "\uf0ff" for ch in out):
        out = "".join(pmap.get(ch, ch) for ch in out)
    # Normalize Mathematical Alphanumeric Symbols (e.g., italic math x/alpha) cleanly to standard Unicode
    if any(0x1D400 <= ord(ch) <= 0x1D7FF for ch in out):
        chars: List[str] = []
        for ch in out:
            cp = ord(ch)
            if 0x1D400 <= cp <= 0x1D7FF:
                chars.append(unicodedata.normalize("NFKC", ch))
            else:
                chars.append(ch)
        out = "".join(chars)
    return out


def count_garbled(
    text: str, symbol_pua_map: Optional[Dict[str, str]] = None
) -> Tuple[int, int, List[str]]:
    """
    Count likely garbled characters (replacement char, unmapped PUA, CID placeholders,
    stray C0 control characters). Known Symbol PUA characters mapped in symbol_pua_map
    are excluded from garbled counts because they decode deterministically.
    Returns: (garbled_count, non_space_count, sample_reasons)
    """
    if not text:
        return 0, 0, []
    pmap = symbol_pua_map if symbol_pua_map is not None else DEFAULT_SYMBOL_PUA_MAP
    reasons: List[str] = []
    cid_matches = CID_RE.findall(text)
    cid_count = len(cid_matches)
    if cid_count:
        reasons.append(f"cid_placeholders:{cid_count}")
    cleaned = CID_RE.sub("", text)
    non_space = 0
    bad_repl = 0
    bad_pua = 0
    bad_ctrl = 0
    for ch in cleaned:
        if ch.isspace():
            continue
        non_space += 1
        cp = ord(ch)
        if cp == 0xFFFD:
            bad_repl += 1
        elif (0xE000 <= cp <= 0xF8FF or 0xF0000 <= cp <= 0xFFFFD) and ch not in pmap:
            bad_pua += 1
        elif cp < 32 and ch not in ("\t", "\n", "\r"):
            bad_ctrl += 1
    if bad_repl:
        reasons.append(f"replacement_char:{bad_repl}")
    if bad_pua:
        reasons.append(f"private_use_area:{bad_pua}")
    if bad_ctrl:
        reasons.append(f"control_chars:{bad_ctrl}")
    total_garbled = cid_count + bad_repl + bad_pua + bad_ctrl
    denom = max(non_space + cid_count, 1)
    return total_garbled, denom, reasons


def estimate_columns_from_bboxes(
    line_bboxes: List[Tuple[float, float, float, float]], page_width: float
) -> str:
    """Fast heuristic column count estimator from line bounding boxes."""
    if not line_bboxes or page_width <= 0:
        return "unknown"
    narrow = [b for b in line_bboxes if (b[2] - b[0]) < 0.54 * page_width and (b[2] - b[0]) > 15]
    if len(narrow) < 6:
        return "1"
    left_only = sum(1 for b in narrow if b[2] < 0.52 * page_width)
    right_only = sum(1 for b in narrow if b[0] > 0.48 * page_width)
    center_cross = sum(1 for b in narrow if b[0] < 0.46 * page_width and b[2] > 0.54 * page_width)
    if left_only >= 3 and right_only >= 3 and center_cross <= max(2, int(0.18 * len(narrow))):
        # Check if 3-column
        c1 = sum(1 for b in narrow if b[2] < 0.36 * page_width)
        c2 = sum(1 for b in narrow if b[0] > 0.30 * page_width and b[2] < 0.70 * page_width)
        c3 = sum(1 for b in narrow if b[0] > 0.64 * page_width)
        if c1 >= 3 and c2 >= 3 and c3 >= 3:
            return "3"
        wide = sum(1 for b in line_bboxes if (b[2] - b[0]) >= 0.62 * page_width)
        return "mixed_2col" if wide >= 2 else "2"
    return "1"


def _stdlib_quick_scan(pdf_path: Path) -> Dict[str, Any]:
    """Minimal stdlib PDF scanner when no third-party library or CLI is installed."""
    raw = pdf_path.read_bytes()
    header_m = re.match(rb"%PDF-(\d+\.\d+)", raw[:32])
    version = header_m.group(1).decode("ascii", errors="replace") if header_m else "unknown"
    is_encrypted = b"/Encrypt" in raw
    page_markers = re.findall(rb"/Type\s*/Page\b(?!s)", raw)
    page_count = max(len(page_markers), 1)
    # Extract basic text from uncompressed or FlateDecode streams
    text_chunks: List[str] = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.DOTALL):
        payload = m.group(1)
        data = payload
        try:
            data = zlib.decompress(payload)
        except Exception:
            pass
        if b"BT" in data and b"ET" in data:
            for tm in re.findall(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)\s*Tj", data):
                try:
                    text_chunks.append(tm.decode("latin-1", errors="replace"))
                except Exception:
                    pass
    combined = " ".join(text_chunks)
    return {
        "pdf_version": version,
        "is_encrypted": is_encrypted,
        "page_count": page_count,
        "sample_text": combined,
    }


def _is_plausible_page_num(tok: str) -> bool:
    """Guard against years (1900-2099) or huge numbers being mistaken for page numbers."""
    s = tok.strip()
    if not s:
        return False
    if s.isdigit():
        val = int(s)
        if 1900 <= val <= 2099:
            return False
        return 1 <= val <= 9999
    # Roman numeral check (i..xxxix)
    return bool(re.match(r"^[ivxlcdm]{1,6}$", s, re.I))


def _extract_printed_page_number(
    lines: List[Tuple[str, Tuple[float, float, float, float]]], page_height: float
) -> Optional[str]:
    """Look for a printed page number in top 11% or bottom 11% of the page (standalone or header edge)."""
    pn_re = re.compile(
        r"^(?:-\s*|—\s*)?(?:page\s*|p\.\s*|第\s*)?(\d{1,4}|[ivxlcdm]{1,6})(?:\s*页|\s*(?:/|of)\s*\d{1,4})?(?:\s*-|\s*—)?$",
        re.I,
    )
    margin_lines: List[str] = []
    for txt, bbox in lines:
        y_mid = 0.5 * (bbox[1] + bbox[3])
        if y_mid <= 0.11 * page_height or y_mid >= 0.89 * page_height:
            s = txt.strip()
            m = pn_re.match(s)
            if m and _is_plausible_page_num(m.group(1)):
                return m.group(1)
            margin_lines.append(s)
    # Fallback: leading or trailing page number inside a running header/footer line
    for s in margin_lines:
        if len(s) > 140:
            continue
        m_lead = re.match(r"^(\d{1,4}|[ivxlcdm]{1,5})\s{2,}\S+", s, re.I)
        if m_lead and _is_plausible_page_num(m_lead.group(1)):
            return m_lead.group(1)
        m_trail = re.search(r"\S+\s{2,}(\d{1,4}|[ivxlcdm]{1,5})$", s, re.I)
        if m_trail and _is_plausible_page_num(m_trail.group(1)):
            return m_trail.group(1)
    return None


def triage_pdf(pdf_path: str, rules: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Run complete pre-flight triage on a PDF file."""
    rules = rules or load_rules()
    th = rules["thresholds"]
    path = Path(pdf_path)
    backends = detect_backends()
    selected = select_primary_backend(backends)

    report: Dict[str, Any] = {
        "schema_version": "1.0.0",
        "file": {
            "path": str(path),
            "filename": path.name,
            "exists": path.is_file(),
            "size_bytes": path.stat().st_size if path.is_file() else 0,
            "sha256_short": sha256_short(path) if path.is_file() else None,
        },
        "available_backends": backends,
        "selected_backend": selected,
        "pdf_metadata": {},
        "encryption": {
            "is_encrypted": False,
            "can_decrypt_empty_password": True,
            "status": "ok",
        },
        "page_count": 0,
        "page_labels": {
            "has_mismatch": False,
            "details": [],
        },
        "pages_summary": [],
        "anomalies": [],
        "recommended_pipeline_flags": {
            "enable_ocr": False,
            "strict_garbled_flagging": False,
            "expected_layout": "unknown",
            "can_proceed": True,
        },
    }

    if not path.is_file():
        report["anomalies"].append(
            {
                "code": "FILE_NOT_FOUND",
                "severity": "critical",
                "pages": [],
                "message": f"Input PDF does not exist: {pdf_path}",
                "manual_takeover_hint": "Verify input path in case.json or workspace.",
            }
        )
        report["recommended_pipeline_flags"]["can_proceed"] = False
        return report

    # Quick magic-byte check
    with path.open("rb") as fh:
        head = fh.read(16)
    if b"%PDF-" not in head:
        report["anomalies"].append(
            {
                "code": "INVALID_PDF_HEADER",
                "severity": "critical",
                "pages": [],
                "message": "File does not begin with a valid %PDF- header.",
                "manual_takeover_hint": "Confirm the file is a valid PDF and not HTML/DOCX/corrupted binary.",
            }
        )
        report["recommended_pipeline_flags"]["can_proceed"] = False
        return report

    scanned_pages: List[int] = []
    garbled_pages: List[int] = []
    image_table_candidate_pages: List[int] = []
    corrupt_pages: List[int] = []
    col_votes: Dict[str, int] = {}

    if selected == "pymupdf":
        pymupdf = import_pymupdf()
        try:
            doc = pymupdf.open(str(path))
        except Exception as exc:
            report["anomalies"].append(
                {
                    "code": "CORRUPT_OR_UNREADABLE_PDF",
                    "severity": "critical",
                    "pages": [],
                    "message": f"pymupdf failed to open PDF: {exc}",
                    "manual_takeover_hint": "Try repairing PDF or inspect source file.",
                }
            )
            report["recommended_pipeline_flags"]["can_proceed"] = False
            return report

        try:
            if doc.is_encrypted:
                report["encryption"]["is_encrypted"] = True
                unlocked = False
                try:
                    unlocked = bool(doc.authenticate(""))
                except Exception:
                    unlocked = False
                report["encryption"]["can_decrypt_empty_password"] = unlocked
                if unlocked:
                    report["encryption"]["status"] = "encrypted_unlocked_empty_password"
                else:
                    report["encryption"]["status"] = "encrypted_locked"
                    report["anomalies"].append(
                        {
                            "code": "ENCRYPTED_PDF",
                            "severity": "critical",
                            "pages": [],
                            "message": "PDF is password-protected and cannot be decrypted with an empty password.",
                            "manual_takeover_hint": "Provide a decrypted copy or password; refuse silently guessing content.",
                        }
                    )
                    report["recommended_pipeline_flags"]["can_proceed"] = False
                    return report

            meta = doc.metadata or {}
            report["pdf_metadata"] = {
                "title": meta.get("title") or "",
                "author": meta.get("author") or "",
                "subject": meta.get("subject") or "",
                "creator": meta.get("creator") or "",
                "producer": meta.get("producer") or "",
            }
            report["page_count"] = len(doc)

            mismatch_details: List[Dict[str, Any]] = []
            for p_idx in range(len(doc)):
                pno = p_idx + 1
                try:
                    page = doc[p_idx]
                    rect = page.rect
                    pw, ph = float(rect.width), float(rect.height)
                    pdict = page.get_text("dict")
                    raw_lines: List[Tuple[str, Tuple[float, float, float, float]]] = []
                    all_text_parts: List[str] = []
                    for blk in pdict.get("blocks", []):
                        if blk.get("type") == 0:
                            for ln in blk.get("lines", []):
                                sp_txt = "".join(sp.get("text", "") for sp in ln.get("spans", []))
                                if sp_txt.strip():
                                    raw_lines.append((sp_txt, tuple(ln["bbox"])))  # type: ignore
                                    all_text_parts.append(sp_txt)
                    full_txt = "\n".join(all_text_parts)
                    char_count = len(re.sub(r"\s+", "", full_txt))
                    word_count = len(full_txt.split())
                    g_cnt, g_den, g_reasons = count_garbled(full_txt, rules.get("symbol_pua_map"))
                    g_ratio = round(g_cnt / max(g_den, 1), 4)

                    # Image coverage
                    img_infos = page.get_image_info(xrefs=False) or []
                    img_count = len(img_infos)
                    max_img_cover = 0.0
                    large_img_boxes = []
                    page_area = max(pw * ph, 1.0)
                    for im in img_infos:
                        ib = im.get("bbox")
                        if ib:
                            area = max(0.0, (ib[2] - ib[0]) * (ib[3] - ib[1]))
                            cov = area / page_area
                            if cov > max_img_cover:
                                max_img_cover = cov
                            if (ib[2] - ib[0]) > 80 and (ib[3] - ib[1]) > 40:
                                large_img_boxes.append(ib)

                    # Detect potential image-based tables (including IEEE Roman TABLE I and Table S1 / 附表1)
                    has_table_caption = bool(
                        re.search(
                            r"(?:^|\n)\s*(?:(?:Supplementary|Extended\s+Data)\s+)?(?:Tab(?:le)?\.?\s*(?:[SA]\.?\d+|\d+|[IVXLCDM]+)|(?:附)?表\s*\d+)",
                            full_txt,
                            re.I,
                        )
                    )
                    if has_table_caption and large_img_boxes and char_count < 2500:
                        image_table_candidate_pages.append(pno)

                    est_col = estimate_columns_from_bboxes([b for _, b in raw_lines], pw)
                    col_votes[est_col] = col_votes.get(est_col, 0) + 1

                    # Logical / printed page label check
                    pdf_label = ""
                    try:
                        pdf_label = str(page.get_label() or "").strip()
                    except Exception:
                        pdf_label = ""
                    printed_pn = _extract_printed_page_number(raw_lines, ph)
                    effective_label = pdf_label or printed_pn or str(pno)
                    if effective_label != str(pno):
                        mismatch_details.append(
                            {
                                "physical_page": pno,
                                "pdf_label": pdf_label or None,
                                "printed_page": printed_pn,
                            }
                        )

                    # Classify page type
                    if char_count < th["scanned_min_chars_per_page"] and (
                        max_img_cover >= th["scanned_min_image_cover_ratio"] or img_count > 0
                    ):
                        ptype = "scanned_or_image_only"
                        scanned_pages.append(pno)
                    elif char_count == 0:
                        ptype = "empty"
                    elif g_ratio >= th["garbled_ratio_warning"]:
                        ptype = "garbled_encoding"
                        garbled_pages.append(pno)
                    elif img_count > 0 and max_img_cover >= 0.20:
                        ptype = "hybrid_text_and_image"
                    else:
                        ptype = "native_text"

                    report["pages_summary"].append(
                        {
                            "page": pno,
                            "width": round(pw, 2),
                            "height": round(ph, 2),
                            "char_count": char_count,
                            "word_count": word_count,
                            "image_count": img_count,
                            "max_image_cover_ratio": round(max_img_cover, 4),
                            "estimated_columns": est_col,
                            "garbled_char_count": g_cnt,
                            "garbled_ratio": g_ratio,
                            "garbled_reasons": g_reasons,
                            "printed_page": printed_pn,
                            "pdf_label": pdf_label or None,
                            "page_type": ptype,
                        }
                    )
                except Exception as exc:
                    corrupt_pages.append(pno)
                    report["pages_summary"].append(
                        {
                            "page": pno,
                            "page_type": "error",
                            "error": str(exc),
                        }
                    )
            if mismatch_details:
                report["page_labels"]["has_mismatch"] = True
                report["page_labels"]["details"] = mismatch_details
        finally:
            doc.close()

    elif selected == "pdfplumber":
        import pdfplumber  # type: ignore

        try:
            with pdfplumber.open(str(path)) as pdf:
                report["page_count"] = len(pdf.pages)
                for p_idx, page in enumerate(pdf.pages):
                    pno = p_idx + 1
                    try:
                        txt = page.extract_text() or ""
                        char_count = len(re.sub(r"\s+", "", txt))
                        g_cnt, g_den, g_reasons = count_garbled(txt, rules.get("symbol_pua_map"))
                        g_ratio = round(g_cnt / max(g_den, 1), 4)
                        imgs = page.images or []
                        ptype = "native_text"
                        if char_count < th["scanned_min_chars_per_page"] and len(imgs) > 0:
                            ptype = "scanned_or_image_only"
                            scanned_pages.append(pno)
                        elif g_ratio >= th["garbled_ratio_warning"]:
                            ptype = "garbled_encoding"
                            garbled_pages.append(pno)
                        report["pages_summary"].append(
                            {
                                "page": pno,
                                "width": round(float(page.width), 2),
                                "height": round(float(page.height), 2),
                                "char_count": char_count,
                                "word_count": len(txt.split()),
                                "image_count": len(imgs),
                                "estimated_columns": "unknown",
                                "garbled_char_count": g_cnt,
                                "garbled_ratio": g_ratio,
                                "garbled_reasons": g_reasons,
                                "page_type": ptype,
                            }
                        )
                    except Exception as exc:
                        corrupt_pages.append(pno)
                        report["pages_summary"].append({"page": pno, "page_type": "error", "error": str(exc)})
        except Exception as exc:
            msg = str(exc)
            code = "ENCRYPTED_PDF" if "encrypt" in msg.lower() or "password" in msg.lower() else "CORRUPT_OR_UNREADABLE_PDF"
            if code == "ENCRYPTED_PDF":
                report["encryption"]["is_encrypted"] = True
                report["encryption"]["can_decrypt_empty_password"] = False
                report["encryption"]["status"] = "encrypted_locked"
            report["anomalies"].append(
                {"code": code, "severity": "critical", "pages": [], "message": msg, "manual_takeover_hint": "Verify PDF decryption or integrity."}
            )
            report["recommended_pipeline_flags"]["can_proceed"] = False
            return report

    elif selected in ("pypdf", "PyPDF2"):
        mod = __import__(selected)
        try:
            reader = mod.PdfReader(str(path))
            if getattr(reader, "is_encrypted", False):
                report["encryption"]["is_encrypted"] = True
                try:
                    res = reader.decrypt("")
                    unlocked = bool(res)
                except Exception:
                    unlocked = False
                report["encryption"]["can_decrypt_empty_password"] = unlocked
                if not unlocked:
                    report["encryption"]["status"] = "encrypted_locked"
                    report["anomalies"].append(
                        {
                            "code": "ENCRYPTED_PDF",
                            "severity": "critical",
                            "pages": [],
                            "message": "PDF is encrypted and locked.",
                            "manual_takeover_hint": "Provide decrypted PDF or password.",
                        }
                    )
                    report["recommended_pipeline_flags"]["can_proceed"] = False
                    return report
                report["encryption"]["status"] = "encrypted_unlocked_empty_password"

            report["page_count"] = len(reader.pages)
            for p_idx, page in enumerate(reader.pages):
                pno = p_idx + 1
                try:
                    txt = page.extract_text() or ""
                    char_count = len(re.sub(r"\s+", "", txt))
                    g_cnt, g_den, g_reasons = count_garbled(txt, rules.get("symbol_pua_map"))
                    g_ratio = round(g_cnt / max(g_den, 1), 4)
                    mb = page.mediabox
                    pw, ph = float(mb.width), float(mb.height)
                    ptype = "native_text"
                    if char_count < th["scanned_min_chars_per_page"]:
                        ptype = "scanned_or_image_only"
                        scanned_pages.append(pno)
                    elif g_ratio >= th["garbled_ratio_warning"]:
                        ptype = "garbled_encoding"
                        garbled_pages.append(pno)
                    report["pages_summary"].append(
                        {
                            "page": pno,
                            "width": round(pw, 2),
                            "height": round(ph, 2),
                            "char_count": char_count,
                            "word_count": len(txt.split()),
                            "image_count": 0,
                            "estimated_columns": "unknown",
                            "garbled_char_count": g_cnt,
                            "garbled_ratio": g_ratio,
                            "garbled_reasons": g_reasons,
                            "page_type": ptype,
                        }
                    )
                except Exception as exc:
                    corrupt_pages.append(pno)
                    report["pages_summary"].append({"page": pno, "page_type": "error", "error": str(exc)})
        except Exception as exc:
            report["anomalies"].append(
                {"code": "CORRUPT_OR_UNREADABLE_PDF", "severity": "critical", "pages": [], "message": str(exc)}
            )
            report["recommended_pipeline_flags"]["can_proceed"] = False
            return report

    elif selected == "pdftotext":
        try:
            proc = subprocess.run(
                [backends["pdftotext"], str(path), "-"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            if proc.returncode != 0 and ("password" in proc.stderr.lower() or "encrypt" in proc.stderr.lower()):
                report["encryption"]["is_encrypted"] = True
                report["encryption"]["can_decrypt_empty_password"] = False
                report["encryption"]["status"] = "encrypted_locked"
                report["anomalies"].append(
                    {"code": "ENCRYPTED_PDF", "severity": "critical", "pages": [], "message": proc.stderr.strip()}
                )
                report["recommended_pipeline_flags"]["can_proceed"] = False
                return report
            pages_txt = proc.stdout.split("\f")
            if pages_txt and not pages_txt[-1].strip():
                pages_txt = pages_txt[:-1]
            report["page_count"] = len(pages_txt)
            for p_idx, txt in enumerate(pages_txt):
                pno = p_idx + 1
                char_count = len(re.sub(r"\s+", "", txt))
                g_cnt, g_den, g_reasons = count_garbled(txt, rules.get("symbol_pua_map"))
                g_ratio = round(g_cnt / max(g_den, 1), 4)
                ptype = "scanned_or_image_only" if char_count < th["scanned_min_chars_per_page"] else (
                    "garbled_encoding" if g_ratio >= th["garbled_ratio_warning"] else "native_text"
                )
                if ptype == "scanned_or_image_only":
                    scanned_pages.append(pno)
                elif ptype == "garbled_encoding":
                    garbled_pages.append(pno)
                report["pages_summary"].append(
                    {
                        "page": pno,
                        "char_count": char_count,
                        "word_count": len(txt.split()),
                        "garbled_char_count": g_cnt,
                        "garbled_ratio": g_ratio,
                        "garbled_reasons": g_reasons,
                        "page_type": ptype,
                    }
                )
        except Exception as exc:
            report["anomalies"].append(
                {"code": "BACKEND_ERROR", "severity": "critical", "pages": [], "message": str(exc)}
            )
            report["recommended_pipeline_flags"]["can_proceed"] = False
            return report

    else:
        # Pure stdlib emergency fallback
        scan = _stdlib_quick_scan(path)
        report["pdf_metadata"]["pdf_version"] = scan["pdf_version"]
        report["page_count"] = scan["page_count"]
        if scan["is_encrypted"]:
            report["encryption"]["is_encrypted"] = True
            report["encryption"]["can_decrypt_empty_password"] = False
            report["encryption"]["status"] = "encrypted_locked"
            report["anomalies"].append(
                {
                    "code": "ENCRYPTED_PDF",
                    "severity": "critical",
                    "pages": [],
                    "message": "PDF contains /Encrypt dictionary; stdlib fallback cannot decrypt.",
                    "manual_takeover_hint": "Install pymupdf/pypdf or supply a decrypted PDF.",
                }
            )
            report["recommended_pipeline_flags"]["can_proceed"] = False
            return report
        char_count = len(re.sub(r"\s+", "", scan["sample_text"]))
        report["pages_summary"].append(
            {
                "page": 1,
                "char_count": char_count,
                "page_type": "native_text" if char_count >= th["scanned_min_chars_per_page"] else "scanned_or_image_only",
            }
        )
        if char_count < th["scanned_min_chars_per_page"]:
            scanned_pages.append(1)

    # Synthesize anomalies
    if scanned_pages:
        has_ocr = bool(backends.get("tesseract") and (backends.get("pymupdf") or backends.get("pdftoppm")))
        report["anomalies"].append(
            {
                "code": "SCANNED_NO_TEXT_LAYER",
                "severity": "warning" if has_ocr else "high",
                "pages": scanned_pages,
                "message": f"Detected {len(scanned_pages)} scanned or image-only page(s) with < {th['scanned_min_chars_per_page']} chars.",
                "ocr_available": has_ocr,
                "manual_takeover_hint": (
                    "Pipeline will attempt tesseract OCR fallback."
                    if has_ocr
                    else "No tesseract OCR binary available; mark these pages as unreadable/manual-review required."
                ),
            }
        )
        report["recommended_pipeline_flags"]["enable_ocr"] = True

    if garbled_pages:
        report["anomalies"].append(
            {
                "code": "GARBLED_FONT_ENCODING",
                "severity": "high",
                "pages": garbled_pages,
                "message": f"Detected elevated garbled/PUA/CID character ratios on {len(garbled_pages)} page(s).",
                "manual_takeover_hint": "Inspect flagged formula/text spans visually; do not guess garbled math symbols.",
            }
        )
        report["recommended_pipeline_flags"]["strict_garbled_flagging"] = True

    if image_table_candidate_pages:
        report["anomalies"].append(
            {
                "code": "POTENTIAL_IMAGE_TABLES",
                "severity": "info",
                "pages": image_table_candidate_pages,
                "message": f"Pages {image_table_candidate_pages} contain both Table captions and large embedded images; pipeline will verify text vs image-only tables.",
                "manual_takeover_hint": "If table body is an image with zero text layer, use OCR or visual inspection.",
            }
        )

    if report["page_labels"]["has_mismatch"]:
        report["anomalies"].append(
            {
                "code": "PAGE_NUMBER_MISMATCH",
                "severity": "info",
                "pages": [d["physical_page"] for d in report["page_labels"]["details"]],
                "message": "Physical PDF page indices differ from printed/logical page labels (e.g., journal page range or Roman numerals).",
                "manual_takeover_hint": "Report both physical PDF page and printed page label in citations.",
            }
        )

    if corrupt_pages:
        report["anomalies"].append(
            {
                "code": "CORRUPT_PAGE",
                "severity": "high",
                "pages": corrupt_pages,
                "message": f"Failed to inspect page(s): {corrupt_pages}.",
                "manual_takeover_hint": "Inspect failed pages separately.",
            }
        )

    if col_votes:
        dominant = max(col_votes.items(), key=lambda kv: kv[1])[0]
        report["recommended_pipeline_flags"]["expected_layout"] = dominant

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Pre-flight PDF triage inspector.")
    parser.add_argument("pdf_path", help="Path to input PDF file")
    parser.add_argument("--out", help="Optional output JSON path")
    parser.add_argument("--rules", help="Optional path to symbol_and_layout_rules.json")
    args = parser.parse_args()

    rules = load_rules(args.rules)
    report = triage_pdf(args.pdf_path, rules=rules)

    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(serialized, encoding="utf-8")
        print(f"[pdf_triage] Wrote triage report to {out_path}")
    else:
        print(serialized)

    return 0 if report["recommended_pipeline_flags"]["can_proceed"] else 2


if __name__ == "__main__":
    sys.exit(main())
