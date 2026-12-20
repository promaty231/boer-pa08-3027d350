#!/usr/bin/env python3
"""
End-to-end research PDF parsing pipeline for the Research PDF Parsing Skill.

Capabilities:
  - Multi-backend extraction ladder: pymupdf -> pdfplumber -> pypdf/PyPDF2 ->
    pdftotext (-bbox-layout) -> pure-Python stdlib fallback.
  - Pre-flight triage for encryption, scanned pages, garbled fonts, and logical
    vs physical page numbering mismatches.
  - Running header/footer isolation (preserved separately with provenance).
  - Band-aware multi-column reading order (recursive horizontal band slicing +
    gutter histogram + spanning block isolation + footnote separation).
  - Complex table reconstruction: ruled tables + academic three-line (booktabs)
    tables + multi-row spanning headers (rowspan/colspan) + cross-page
    continuation merging + image-only table detection + Markdown/HTML/JSON export.
  - Span-geometry formula & sub/superscript reconstruction + legacy Symbol font
    restoration + equation number alignment + garbled-glyph provenance guarding.
  - Automatic OCR fallback via tesseract TSV (when installed) on scanned pages,
    or honest partial/unverifiable reporting when OCR is unavailable.
  - Cross-column and cross-page paragraph continuation stitching.
  - Deterministic provenance per block (page, printed_page, bbox, column, method,
    confidence) and compact provenance_index.json for token-efficient Agent review.

Usage:
    python scripts/pdf_parse_pipeline.py <pdf_path> --out-dir <output_dir>
        [--pages 1-10] [--ocr auto|always|never] [--ocr-lang eng+chi_sim]
        [--render-anomalies] [--rules references/symbol_and_layout_rules.json]
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

# Ensure sibling scripts can be imported regardless of current working directory
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from pdf_triage import (  # noqa: E402
    MATH_CHAR_SET,
    _is_plausible_page_num,
    count_garbled,
    detect_backends,
    import_pymupdf,
    load_rules,
    normalize_text,
    select_primary_backend,
    sha256_short,
    triage_pdf,
)
from validate_and_package import audit_parsed_document  # noqa: E402


def parse_page_spec(spec: Optional[str], total_pages: int) -> List[int]:
    """Parse 1-indexed page specification like '1-5,8,10-12'."""
    if not spec or spec.strip().lower() == "all":
        return list(range(1, total_pages + 1))
    selected: Set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a_s, b_s = part.split("-", 1)
            a = max(1, int(a_s.strip()))
            b = min(total_pages, int(b_s.strip()))
            for p in range(a, b + 1):
                selected.add(p)
        else:
            p = int(part)
            if 1 <= p <= total_pages:
                selected.add(p)
    return sorted(selected)


def _round_bbox(bbox: Tuple[float, float, float, float]) -> List[float]:
    return [round(float(bbox[0]), 2), round(float(bbox[1]), 2), round(float(bbox[2]), 2), round(float(bbox[3]), 2)]


def _bbox_union(bboxes: List[List[float]]) -> List[float]:
    if not bboxes:
        return [0.0, 0.0, 0.0, 0.0]
    return [
        round(min(b[0] for b in bboxes), 2),
        round(min(b[1] for b in bboxes), 2),
        round(max(b[2] for b in bboxes), 2),
        round(max(b[3] for b in bboxes), 2),
    ]


def _bbox_overlap_ratio(a: List[float], b: List[float]) -> float:
    """Fraction of box `a`'s area overlapping with box `b`."""
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max((a[2] - a[0]) * (a[3] - a[1]), 1e-6)
    return inter / area_a


def _is_cjk_char(ch: str) -> bool:
    if not ch:
        return False
    cp = ord(ch)
    return (0x4E00 <= cp <= 0x9FFF) or (0x3400 <= cp <= 0x4DBF) or (0x3000 <= cp <= 0x303F)


def _translate_symbol_font(text: str, font_name: str, rules: Dict[str, Any]) -> Tuple[str, bool]:
    """Translate ASCII characters rendered in legacy Adobe Symbol font to Unicode."""
    fl = (font_name or "").lower()
    if not any(kw in fl for kw in rules.get("symbol_font_keywords", [])):
        return text, False
    smap = rules.get("symbol_font_map", {})
    changed = False
    out_chars: List[str] = []
    for ch in text:
        if ch in smap:
            out_chars.append(smap[ch])
            changed = True
        else:
            out_chars.append(ch)
    return "".join(out_chars), changed


def _is_math_font(font_name: str, rules: Dict[str, Any]) -> bool:
    fl = (font_name or "").lower()
    return any(kw in fl for kw in rules.get("math_font_keywords", []))


def reconstruct_line_from_spans(
    spans: List[Dict[str, Any]], rules: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Reconstruct a single line from spans:
      - Normalizes ligatures, Symbol font characters, Symbol PUA (U+F020..U+F0FF),
        and Mathematical Alphanumeric Symbols while preserving Unicode math operators
      - Drop-cap safe baseline & body-size estimation
      - Reconstructs superscripts ^{...} and subscripts _{...} via baseline & size geometry
      - Detects and records genuine garbled/unmapped-PUA/CID spans verbatim without guessing
    """
    th = rules["thresholds"]
    lmap = rules.get("ligature_map", {})
    pmap = rules.get("symbol_pua_map")
    valid_spans = [s for s in spans if s.get("text", "")]
    if not valid_spans:
        return {
            "text": "",
            "raw_text": "",
            "bbox": [0.0, 0.0, 0.0, 0.0],
            "font_size": 10.0,
            "is_bold": False,
            "is_italic": False,
            "has_math_font": False,
            "has_scripts": False,
            "garbled_spans": [],
            "spans": [],
        }

    valid_spans.sort(key=lambda s: (s["bbox"][0], s["bbox"][1]))

    # Character-weighted median size FIRST so a single-letter IEEE/Nature drop-cap
    # never inflates max_size and turns the entire first line into a subscript!
    all_size_samples: List[float] = []
    for s in valid_spans:
        st = s["text"].strip()
        if st:
            w = max(1, min(len(st), 30))
            all_size_samples.extend([float(s.get("size", 10.0))] * w)
    prelim_median = statistics.median(all_size_samples) if all_size_samples else 10.0

    # Exclude tiny scripts (< 0.85 * prelim) and single-char oversized drop-caps (> 1.45 * prelim & len <= 2)
    body_candidates = [
        s for s in valid_spans
        if s["text"].strip()
        and 0.85 * prelim_median <= float(s.get("size", 10.0)) <= (1.45 * prelim_median if len(s["text"].strip()) <= 2 else 1e6)
    ]
    if not body_candidates:
        body_candidates = valid_spans

    size_samples: List[float] = []
    origin_samples: List[float] = []
    ymid_samples: List[float] = []
    for s in body_candidates:
        w = max(1, min(len(s["text"].strip()), 25))
        size_samples.extend([float(s.get("size", 10.0))] * w)
        origin_samples.extend([float(s.get("origin_y", s["bbox"][3]))] * w)
        ymid_samples.extend([0.5 * (float(s["bbox"][1]) + float(s["bbox"][3]))] * w)
    body_size = statistics.median(size_samples) if size_samples else prelim_median
    body_baseline = statistics.median(origin_samples) if origin_samples else valid_spans[0]["bbox"][3]
    body_ymid = statistics.median(ymid_samples) if ymid_samples else 0.5 * (valid_spans[0]["bbox"][1] + valid_spans[0]["bbox"][3])

    raw_parts: List[str] = []
    recon_parts: List[str] = []
    garbled_spans: List[Dict[str, Any]] = []
    has_scripts = False
    has_math_font = False
    bold_chars = 0
    italic_chars = 0
    total_chars = 0

    prev_x1: Optional[float] = None
    prev_end_char = ""
    for sp in valid_spans:
        raw_t = sp["text"]
        font_name = sp.get("font", "")
        sp_size = float(sp.get("size", body_size))
        sp_origin_y = float(sp.get("origin_y", sp["bbox"][3]))
        sp_bbox = _round_bbox(sp["bbox"])
        is_mfont = _is_math_font(font_name, rules)
        if is_mfont:
            has_math_font = True

        n_ch = len(raw_t.strip())
        total_chars += n_ch
        if sp.get("is_bold"):
            bold_chars += n_ch
        if sp.get("is_italic"):
            italic_chars += n_ch

        # Symbol font translation + Symbol PUA + ligature + math Unicode normalization
        sym_t, _ = _translate_symbol_font(raw_t, font_name, rules)
        norm_t = normalize_text(sym_t, lmap, pmap)

        # Garbled check AFTER deterministic Symbol/PUA normalization
        g_cnt, g_den, g_reasons = count_garbled(norm_t, pmap)
        if g_cnt > 0:
            is_severe = any(r.startswith(("cid_placeholders:", "replacement_char:", "control_chars:")) for r in g_reasons) or g_cnt >= 2
            garbled_spans.append(
                {
                    "raw_text": raw_t,
                    "font": font_name,
                    "bbox": sp_bbox,
                    "garbled_count": g_cnt,
                    "non_space_count": g_den,
                    "severe": is_severe,
                    "reasons": g_reasons,
                }
            )

        # Determine script (superscript/subscript) with length guard so prose is never wrapped
        script_kind: Optional[str] = None
        stripped = norm_t.strip()
        if stripped and len(stripped) <= 24 and len(valid_spans) >= 2 and body_size > 1.0:
            dy_ratio = (sp_origin_y - body_baseline) / body_size
            size_ratio = sp_size / body_size
            is_smaller = size_ratio <= th["script_max_size_ratio"]
            is_short_shifted = (
                len(stripped) <= 10
                and size_ratio <= 1.05
                and (
                    dy_ratio <= th["superscript_y_offset_ratio"] * 1.4
                    or dy_ratio >= th["subscript_y_offset_ratio"] * 1.4
                )
            )
            if is_smaller or is_short_shifted:
                if dy_ratio <= th["superscript_y_offset_ratio"]:
                    script_kind = "sup"
                elif dy_ratio >= th["subscript_y_offset_ratio"]:
                    script_kind = "sub"
                elif is_smaller and abs(dy_ratio) < 0.08:
                    # Fallback for PyMuPDF spans with a synthetic leading space whose origin_y stays on body baseline
                    sp_ymid = 0.5 * (sp_bbox[1] + sp_bbox[3])
                    ymid_ratio = (sp_ymid - body_ymid) / body_size
                    if ymid_ratio <= th["superscript_y_offset_ratio"] * 1.1:
                        script_kind = "sup"
                    elif ymid_ratio >= th["subscript_y_offset_ratio"] * 1.1:
                        script_kind = "sub"

        # Spacing between adjacent spans
        need_space = False
        if prev_x1 is not None and script_kind is None:
            gap = sp_bbox[0] - prev_x1
            first_ch = norm_t[0] if norm_t else ""
            if gap > max(0.20 * body_size, 1.8):
                if (
                    prev_end_char
                    and not prev_end_char.isspace()
                    and first_ch
                    and not first_ch.isspace()
                    and not (_is_cjk_char(prev_end_char) and _is_cjk_char(first_ch) and gap < 0.6 * body_size)
                ):
                    need_space = True

        if need_space:
            raw_parts.append(" ")
            recon_parts.append(" ")

        raw_parts.append(raw_t)
        if script_kind == "sup":
            has_scripts = True
            if recon_parts and recon_parts[-1].endswith(" "):
                recon_parts[-1] = recon_parts[-1].rstrip(" ")
            recon_parts.append(f"^{{{stripped}}}")
        elif script_kind == "sub":
            has_scripts = True
            if recon_parts and recon_parts[-1].endswith(" "):
                recon_parts[-1] = recon_parts[-1].rstrip(" ")
            recon_parts.append(f"_{{{stripped}}}")
        else:
            recon_parts.append(norm_t)

        prev_x1 = sp_bbox[2]
        if norm_t:
            prev_end_char = norm_t[-1]

    raw_line = "".join(raw_parts).strip()
    recon_line = re.sub(r"[ \t]{2,}", " ", "".join(recon_parts)).strip()
    line_bbox = _bbox_union([_round_bbox(s["bbox"]) for s in valid_spans])

    return {
        "text": recon_line,
        "raw_text": raw_line,
        "bbox": line_bbox,
        "font_size": round(body_size, 2),
        "is_bold": (bold_chars / max(total_chars, 1)) >= 0.60,
        "is_italic": (italic_chars / max(total_chars, 1)) >= 0.60,
        "has_math_font": has_math_font,
        "has_scripts": has_scripts,
        "garbled_spans": garbled_spans,
        "spans": [
            {
                "text": normalize_text(_translate_symbol_font(s["text"], s.get("font", ""), rules)[0], lmap, pmap),
                "raw_text": s["text"],
                "bbox": _round_bbox(s["bbox"]),
                "size": round(float(s.get("size", body_size)), 2),
                "font": s.get("font", ""),
                "origin_y": round(float(s.get("origin_y", s["bbox"][3])), 2),
            }
            for s in valid_spans
        ],
    }


def _merge_same_y_lines(
    lines: List[Dict[str, Any]], rules: Dict[str, Any], page_width: float = 595.0
) -> List[Dict[str, Any]]:
    """
    Gutter-safe merger for fragmented spans that pymupdf splits into separate lines
    on the same visual baseline (e.g., inline superscripts/subscripts or right-aligned
    equation numbers), strictly preserving tight 12-18pt IEEE/Nature/CNKI column gutters!
    """
    if len(lines) <= 1:
        return lines

    # Group lines into visual rows by vertical midpoint proximity (no brittle y/6 bucket edge splits)
    sorted_by_y = sorted(lines, key=lambda ln: (0.5 * (ln["bbox"][1] + ln["bbox"][3]), ln["bbox"][0]))
    y_rows: List[List[Dict[str, Any]]] = []
    for ln in sorted_by_y:
        ym = 0.5 * (ln["bbox"][1] + ln["bbox"][3])
        lh = max(ln["bbox"][3] - ln["bbox"][1], ln["font_size"], 6.0)
        placed = False
        # Check recent open rows (at most last 3) for genuine vertical overlap
        for row in reversed(y_rows[-3:]):
            r_y0 = min(x["bbox"][1] for x in row)
            r_y1 = max(x["bbox"][3] for x in row)
            r_ym = 0.5 * (r_y0 + r_y1)
            r_h = max(r_y1 - r_y0, 6.0)
            y_ov = min(r_y1, ln["bbox"][3]) - max(r_y0, ln["bbox"][1])
            if y_ov >= 0.30 * min(r_h, lh) or abs(ym - r_ym) <= 0.42 * max(r_h, lh):
                row.append(ln)
                placed = True
                break
        if not placed:
            y_rows.append([ln])

    eq_num_re = re.compile(r"^[\(（](?:[A-Za-z]\.)?\d+(?:[.\-]\d+)*[a-zA-Z]?[\)）]$")
    merged: List[Dict[str, Any]] = []

    for row in y_rows:
        row.sort(key=lambda ln: ln["bbox"][0])
        row_out: List[Dict[str, Any]] = []
        for ln in row:
            if not row_out:
                row_out.append(ln)
                continue
            prev = row_out[-1]
            gap_x = ln["bbox"][0] - prev["bbox"][2]
            min_fs = min(prev["font_size"], ln["font_size"])
            is_tiny_script = (
                len(ln["text"].strip()) <= 8
                and ln["font_size"] <= 0.85 * prev["font_size"]
            ) or (
                len(prev["text"].strip()) <= 8
                and prev["font_size"] <= 0.85 * ln["font_size"]
            )
            # Tight inline threshold: never fuse across a 12-18pt IEEE/Nature/CNKI column gutter!
            inline_thresh = max(0.82 * min_fs, 7.2) if not is_tiny_script else max(0.95 * prev["font_size"], 8.5)
            crosses_center_gutter = (
                page_width > 0
                and prev["bbox"][2] <= 0.51 * page_width
                and ln["bbox"][0] >= 0.49 * page_width
                and gap_x >= 8.5
            )
            is_eq_num = bool(eq_num_re.match(ln["text"].strip()))
            prev_is_mathy = bool(
                prev.get("has_math_font")
                or prev.get("has_scripts")
                or any(ch in prev["text"] for ch in ("=", "≈", "≤", "≥", "∑", "∫", "→"))
            )
            can_attach_eq = (
                is_eq_num
                and gap_x > 0
                and (not crosses_center_gutter or (prev_is_mathy and prev["bbox"][0] >= 0.15 * page_width))
                and (prev_is_mathy or gap_x <= 0.38 * page_width)
            )
            if ((-4.0 <= gap_x <= inline_thresh) and not crosses_center_gutter) or can_attach_eq:
                method = prev.get("extraction_method") or ln.get("extraction_method") or "pymupdf_spans"
                combined_spans = prev.get("spans", []) + ln.get("spans", [])
                if combined_spans:
                    rebuilt = reconstruct_line_from_spans(combined_spans, rules)
                    rebuilt["extraction_method"] = method
                    row_out[-1] = rebuilt
                else:
                    prev["text"] = f"{prev['text']} {ln['text']}".strip()
                    prev["raw_text"] = f"{prev['raw_text']} {ln['raw_text']}".strip()
                    prev["bbox"] = _bbox_union([prev["bbox"], ln["bbox"]])
            else:
                row_out.append(ln)
        merged.extend(row_out)

    return merged


def _ocr_page_with_tesseract(
    pdf_path: Path,
    pno: int,
    page_w: float,
    page_h: float,
    backends: Dict[str, Any],
    ocr_lang: str,
    rules: Dict[str, Any],
    work_dir: Path,
) -> Tuple[List[Dict[str, Any]], float, Optional[str]]:
    """
    Render a single PDF page to PNG, optionally preprocess with PIL, and run
    tesseract TSV OCR to recover word bounding boxes and confidence scores.
    Returns (lines, mean_confidence, error_msg).
    """
    tesseract_bin = backends.get("tesseract")
    if not tesseract_bin:
        return [], 0.0, "tesseract_not_installed"

    ocr_tmp = work_dir / "_ocr_tmp"
    ocr_tmp.mkdir(parents=True, exist_ok=True)
    img_path = ocr_tmp / f"page_{pno:04d}.png"
    dpi = 250
    img_w = img_h = 0

    try:
        if backends.get("pymupdf"):
            pymupdf = import_pymupdf()
            doc = pymupdf.open(str(pdf_path))
            try:
                page = doc[pno - 1]
                pix = page.get_pixmap(dpi=dpi)
                pix.save(str(img_path))
                img_w, img_h = pix.width, pix.height
            finally:
                doc.close()
        elif backends.get("pdftoppm"):
            prefix = ocr_tmp / f"ppm_{pno:04d}"
            subprocess.run(
                [backends["pdftoppm"], "-png", "-r", str(dpi), "-f", str(pno), "-l", str(pno), str(pdf_path), str(prefix)],
                check=True,
                capture_output=True,
                timeout=60,
            )
            matches = sorted(ocr_tmp.glob(f"ppm_{pno:04d}*.png"))
            if not matches:
                return [], 0.0, "pdftoppm_no_output"
            img_path = matches[0]
        else:
            return [], 0.0, "no_pdf_renderer_available"

        # Optional PIL preprocessing (grayscale + autocontrast)
        if backends.get("PIL"):
            from PIL import Image, ImageOps  # type: ignore

            with Image.open(img_path) as im:
                img_w, img_h = im.size
                gray = ImageOps.grayscale(im)
                enhanced = ImageOps.autocontrast(gray)
                enhanced.save(img_path)

        if img_w <= 0 or img_h <= 0:
            img_w = int(page_w * dpi / 72.0)
            img_h = int(page_h * dpi / 72.0)

        # Attempt requested language; fall back to eng if lang pack missing
        proc = subprocess.run(
            [tesseract_bin, str(img_path), "stdout", "-l", ocr_lang, "--psm", "3", "tsv"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
        )
        if proc.returncode != 0 and ocr_lang != "eng":
            proc = subprocess.run(
                [tesseract_bin, str(img_path), "stdout", "-l", "eng", "--psm", "3", "tsv"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
        if proc.returncode != 0:
            return [], 0.0, f"tesseract_failed:{proc.stderr.strip()[:200]}"

        sx = page_w / max(img_w, 1)
        sy = page_h / max(img_h, 1)

        line_groups: Dict[Tuple[int, int, int], List[Dict[str, Any]]] = {}
        confs: List[float] = []
        rows = proc.stdout.splitlines()
        for row in rows[1:]:
            cols = row.split("\t")
            if len(cols) < 12:
                continue
            txt = cols[11].strip()
            if not txt:
                continue
            try:
                conf = float(cols[10])
                left = float(cols[6]) * sx
                top = float(cols[7]) * sy
                w = float(cols[8]) * sx
                h = float(cols[9]) * sy
                key = (int(cols[2]), int(cols[3]), int(cols[4]))
            except ValueError:
                continue
            if conf >= 0:
                confs.append(conf)
            line_groups.setdefault(key, []).append(
                {
                    "text": txt,
                    "bbox": [left, top, left + w, top + h],
                    "size": max(h * 0.85, 8.0),
                    "origin_y": top + h * 0.85,
                    "font": "OCR",
                    "is_bold": False,
                    "is_italic": False,
                    "conf": conf,
                }
            )

        out_lines: List[Dict[str, Any]] = []
        for _, words in sorted(line_groups.items()):
            words.sort(key=lambda w: w["bbox"][0])
            ln = reconstruct_line_from_spans(words, rules)
            w_confs = [w["conf"] for w in words if w["conf"] >= 0]
            ln["ocr_confidence"] = round(sum(w_confs) / max(len(w_confs), 1), 2) if w_confs else 0.0
            ln["extraction_method"] = "tesseract_tsv"
            out_lines.append(ln)

        mean_conf = round(sum(confs) / max(len(confs), 1), 2) if confs else 0.0
        return out_lines, mean_conf, None
    except Exception as exc:
        return [], 0.0, f"ocr_exception:{exc}"


def _extract_pages_pymupdf(
    pdf_path: Path, page_nums: List[int], rules: Dict[str, Any]
) -> List[Dict[str, Any]]:
    pymupdf = import_pymupdf()
    doc = pymupdf.open(str(pdf_path))
    pages_data: List[Dict[str, Any]] = []
    try:
        if doc.is_encrypted:
            doc.authenticate("")
        for pno in page_nums:
            try:
                page = doc[pno - 1]
                pw, ph = float(page.rect.width), float(page.rect.height)
                pdict = page.get_text("dict")
                raw_lines: List[Dict[str, Any]] = []
                rotated_lines: List[Dict[str, Any]] = []

                for blk in pdict.get("blocks", []):
                    if blk.get("type") != 0:
                        continue
                    for ln in blk.get("lines", []):
                        ldir = ln.get("dir") or (1.0, 0.0)
                        is_rot = abs(float(ldir[1])) > 0.70
                        spans_norm: List[Dict[str, Any]] = []
                        for sp in ln.get("spans", []):
                            txt = sp.get("text", "")
                            if not txt:
                                continue
                            flags = int(sp.get("flags", 0))
                            font_name = sp.get("font", "")
                            origin = sp.get("origin") or (sp["bbox"][0], sp["bbox"][3])
                            is_bold = bool(flags & 16) or ("bold" in font_name.lower()) or ("black" in font_name.lower())
                            is_italic = bool(flags & 2) or ("italic" in font_name.lower()) or ("oblique" in font_name.lower())
                            spans_norm.append(
                                {
                                    "text": txt,
                                    "bbox": sp["bbox"],
                                    "origin_y": float(origin[1]),
                                    "size": float(sp.get("size", 10.0)),
                                    "font": font_name,
                                    "is_bold": is_bold,
                                    "is_italic": is_italic,
                                }
                            )
                        if spans_norm:
                            reconstructed = reconstruct_line_from_spans(spans_norm, rules)
                            if reconstructed["text"]:
                                reconstructed["extraction_method"] = "pymupdf_spans"
                                reconstructed["is_rotated"] = is_rot
                                if is_rot:
                                    rotated_lines.append(reconstructed)
                                else:
                                    raw_lines.append(reconstructed)

                raw_lines = _merge_same_y_lines(raw_lines, rules, page_width=pw)
                raw_lines.extend(rotated_lines)

            # Extract vector horizontal and vertical rules for table & footnote detection
                h_rules: List[List[float]] = []
                v_rules: List[List[float]] = []
                try:
                    for drw in page.get_drawings() or []:
                        for item in drw.get("items", []):
                            kind = item[0]
                            if kind == "l":
                                p1, p2 = item[1], item[2]
                                dx = abs(p2.x - p1.x)
                                dy = abs(p2.y - p1.y)
                                if dy <= 2.0 and dx >= 15.0:
                                    h_rules.append([round(min(p1.x, p2.x), 2), round(0.5 * (p1.y + p2.y), 2), round(max(p1.x, p2.x), 2), round(0.5 * (p1.y + p2.y), 2)])
                                elif dx <= 2.0 and dy >= 12.0:
                                    v_rules.append([round(0.5 * (p1.x + p2.x), 2), round(min(p1.y, p2.y), 2), round(0.5 * (p1.x + p2.x), 2), round(max(p1.y, p2.y), 2)])
                            elif kind == "re":
                                r = item[1]
                                rw, rh = abs(r.width), abs(r.height)
                                if rh <= 3.0 and rw >= 15.0:
                                    y_mid = round(0.5 * (r.y0 + r.y1), 2)
                                    h_rules.append([round(r.x0, 2), y_mid, round(r.x1, 2), y_mid])
                                elif rw <= 3.0 and rh >= 12.0:
                                    x_mid = round(0.5 * (r.x0 + r.x1), 2)
                                    v_rules.append([x_mid, round(r.y0, 2), x_mid, round(r.y1, 2)])
                                elif rw >= 20.0 and rh >= 10.0:
                                    # Rectangle borders can form ruled table cells
                                    h_rules.append([round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y0, 2)])
                                    h_rules.append([round(r.x0, 2), round(r.y1, 2), round(r.x1, 2), round(r.y1, 2)])
                                    v_rules.append([round(r.x0, 2), round(r.y0, 2), round(r.x0, 2), round(r.y1, 2)])
                                    v_rules.append([round(r.x1, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)])
                except Exception:
                    pass

                # Embedded images
                images: List[Dict[str, Any]] = []
                try:
                    for im in page.get_image_info(xrefs=False) or []:
                        ib = im.get("bbox")
                        if ib:
                            images.append(
                                {
                                    "bbox": _round_bbox(ib),
                                    "width": int(im.get("width", 0)),
                                    "height": int(im.get("height", 0)),
                                }
                            )
                except Exception:
                    pass

                # Native pymupdf table finder (opportunistic)
                native_tables: List[Dict[str, Any]] = []
                if hasattr(page, "find_tables"):
                    try:
                        tf = page.find_tables()
                        for tb in getattr(tf, "tables", []) or []:
                            rows_data = tb.extract() or []
                            if len(rows_data) >= 2 and max((len(r) for r in rows_data), default=0) >= 2:
                                native_tables.append(
                                    {
                                        "bbox": _round_bbox(tb.bbox),
                                        "rows": [[(c or "").strip() for c in r] for r in rows_data],
                                        "method": "pymupdf_find_tables",
                                    }
                                )
                    except Exception:
                        pass

                pdf_label = ""
                try:
                    pdf_label = str(page.get_label() or "").strip()
                except Exception:
                    pdf_label = ""

                pages_data.append(
                    {
                        "page": pno,
                        "pdf_label": pdf_label or None,
                        "width": round(pw, 2),
                        "height": round(ph, 2),
                        "lines": raw_lines,
                        "h_rules": h_rules,
                        "v_rules": v_rules,
                        "images": images,
                        "native_tables": native_tables,
                    }
                )
            except Exception as exc:
                pages_data.append(
                    {
                        "page": pno,
                        "pdf_label": None,
                        "width": 595.0,
                        "height": 842.0,
                        "lines": [],
                        "h_rules": [],
                        "v_rules": [],
                        "images": [],
                        "native_tables": [],
                        "corrupt_error": str(exc),
                    }
                )
    finally:
        doc.close()
    return pages_data


def _extract_pages_pdfplumber(
    pdf_path: Path, page_nums: List[int], rules: Dict[str, Any]
) -> List[Dict[str, Any]]:
    import pdfplumber  # type: ignore

    pages_data: List[Dict[str, Any]] = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        for pno in page_nums:
            page = pdf.pages[pno - 1]
            pw, ph = float(page.width), float(page.height)
            words = page.extract_words(extra_attrs=["fontname", "size"]) or []
            # Group words into lines by vertical overlap
            words.sort(key=lambda w: (round(float(w["top"]), 1), float(w["x0"])))
            grouped: List[List[Dict[str, Any]]] = []
            for w in words:
                sp = {
                    "text": w["text"],
                    "bbox": [float(w["x0"]), float(w["top"]), float(w["x1"]), float(w["bottom"])],
                    "origin_y": float(w["bottom"]),
                    "size": float(w.get("size", 10.0)),
                    "font": str(w.get("fontname", "")),
                    "is_bold": "bold" in str(w.get("fontname", "")).lower(),
                    "is_italic": "italic" in str(w.get("fontname", "")).lower(),
                }
                if grouped and abs(grouped[-1][0]["bbox"][1] - sp["bbox"][1]) <= 3.5:
                    grouped[-1].append(sp)
                else:
                    grouped.append([sp])
            raw_lines = []
            for grp in grouped:
                ln = reconstruct_line_from_spans(grp, rules)
                if ln["text"]:
                    ln["extraction_method"] = "pdfplumber_words"
                    raw_lines.append(ln)

            h_rules = [
                [round(float(l["x0"]), 2), round(float(l["top"]), 2), round(float(l["x1"]), 2), round(float(l["top"]), 2)]
                for l in (page.lines or [])
                if abs(float(l["bottom"]) - float(l["top"])) <= 2.5 and abs(float(l["x1"]) - float(l["x0"])) >= 15.0
            ]
            v_rules = [
                [round(float(l["x0"]), 2), round(float(l["top"]), 2), round(float(l["x0"]), 2), round(float(l["bottom"]), 2)]
                for l in (page.lines or [])
                if abs(float(l["x1"]) - float(l["x0"])) <= 2.5 and abs(float(l["bottom"]) - float(l["top"])) >= 12.0
            ]
            images = [
                {"bbox": _round_bbox((im["x0"], im["top"], im["x1"], im["bottom"])), "width": int(im.get("width", 0)), "height": int(im.get("height", 0))}
                for im in (page.images or [])
            ]
            native_tables = []
            try:
                for tb in page.find_tables() or []:
                    rows_data = tb.extract() or []
                    if len(rows_data) >= 2:
                        native_tables.append(
                            {
                                "bbox": _round_bbox(tb.bbox),
                                "rows": [[(c or "").strip() for c in r] for r in rows_data],
                                "method": "pdfplumber_find_tables",
                            }
                        )
            except Exception:
                pass
            pages_data.append(
                {
                    "page": pno,
                    "pdf_label": None,
                    "width": round(pw, 2),
                    "height": round(ph, 2),
                    "lines": raw_lines,
                    "h_rules": h_rules,
                    "v_rules": v_rules,
                    "images": images,
                    "native_tables": native_tables,
                }
            )
    return pages_data


def _extract_pages_pypdf(
    pdf_path: Path, page_nums: List[int], rules: Dict[str, Any], mod_name: str = "pypdf"
) -> List[Dict[str, Any]]:
    mod = __import__(mod_name)
    reader = mod.PdfReader(str(pdf_path))
    if getattr(reader, "is_encrypted", False):
        reader.decrypt("")
    lmap = rules.get("ligature_map", {})
    pages_data: List[Dict[str, Any]] = []
    for pno in page_nums:
        page = reader.pages[pno - 1]
        pw, ph = float(page.mediabox.width), float(page.mediabox.height)
        txt = page.extract_text() or ""
        text_lines = [ln for ln in txt.splitlines() if ln.strip()]
        raw_lines: List[Dict[str, Any]] = []
        step = max(ph / max(len(text_lines) + 2, 1), 12.0)
        for idx, t in enumerate(text_lines):
            y0 = min(ph - 12.0, 36.0 + idx * step)
            norm = normalize_text(t, lmap, rules.get("symbol_pua_map")).strip()
            g_cnt, _, g_reasons = count_garbled(norm, rules.get("symbol_pua_map"))
            raw_lines.append(
                {
                    "text": norm,
                    "raw_text": t,
                    "bbox": [36.0, round(y0, 2), round(pw - 36.0, 2), round(y0 + 11.0, 2)],
                    "font_size": 10.0,
                    "is_bold": False,
                    "is_italic": False,
                    "has_math_font": False,
                    "has_scripts": False,
                    "garbled_spans": [{"raw_text": t, "font": "unknown", "bbox": [36.0, round(y0, 2), round(pw - 36.0, 2), round(y0 + 11.0, 2)], "garbled_count": g_cnt, "reasons": g_reasons}] if g_cnt else [],
                    "spans": [],
                    "extraction_method": f"{mod_name}_text",
                }
            )
        pages_data.append(
            {
                "page": pno,
                "pdf_label": None,
                "width": round(pw, 2),
                "height": round(ph, 2),
                "lines": raw_lines,
                "h_rules": [],
                "v_rules": [],
                "images": [],
                "native_tables": [],
            }
        )
    return pages_data


def _extract_pages_pdftotext(
    pdf_path: Path, page_nums: List[int], rules: Dict[str, Any], pdftotext_bin: str
) -> List[Dict[str, Any]]:
    proc = subprocess.run(
        [pdftotext_bin, "-bbox-layout", str(pdf_path), "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    pages_data: List[Dict[str, Any]] = []
    if proc.returncode != 0 or "<page" not in proc.stdout:
        return pages_data
    root = ET.fromstring(proc.stdout)
    # Strip namespaces if present
    page_elems = [el for el in root.iter() if el.tag.endswith("page")]
    for pno in page_nums:
        if pno > len(page_elems):
            continue
        pel = page_elems[pno - 1]
        pw = float(pel.attrib.get("width", 612.0))
        ph = float(pel.attrib.get("height", 792.0))
        raw_lines: List[Dict[str, Any]] = []
        for lel in [el for el in pel.iter() if el.tag.endswith("line")]:
            spans = []
            for wel in [el for el in lel.iter() if el.tag.endswith("word")]:
                wtxt = (wel.text or "").strip()
                if not wtxt:
                    continue
                x0 = float(wel.attrib.get("xMin", 0))
                y0 = float(wel.attrib.get("yMin", 0))
                x1 = float(wel.attrib.get("xMax", 0))
                y1 = float(wel.attrib.get("yMax", 0))
                spans.append(
                    {
                        "text": wtxt,
                        "bbox": [x0, y0, x1, y1],
                        "origin_y": y1,
                        "size": max(y1 - y0, 8.0),
                        "font": "",
                        "is_bold": False,
                        "is_italic": False,
                    }
                )
            if spans:
                ln = reconstruct_line_from_spans(spans, rules)
                if ln["text"]:
                    ln["extraction_method"] = "pdftotext_bbox"
                    raw_lines.append(ln)
        pages_data.append(
            {
                "page": pno,
                "pdf_label": None,
                "width": round(pw, 2),
                "height": round(ph, 2),
                "lines": raw_lines,
                "h_rules": [],
                "v_rules": [],
                "images": [],
                "native_tables": [],
            }
        )
    return pages_data


def _extract_pages_stdlib(pdf_path: Path, page_nums: List[int], rules: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Zero-dependency fallback extractor for uncompressed/FlateDecode PDFs."""
    raw = pdf_path.read_bytes()
    lmap = rules.get("ligature_map", {})
    lines_found: List[str] = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\n?endstream", raw, re.DOTALL):
        payload = m.group(1)
        data = payload
        try:
            data = zlib.decompress(payload)
        except Exception:
            pass
        if b"BT" in data and b"ET" in data:
            for block in re.findall(rb"BT(.*?)ET", data, re.DOTALL):
                parts: List[str] = []
                for tok in re.finditer(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)|<([0-9A-Fa-f]{2,})>", block):
                    if tok.group(1) is not None:
                        s = tok.group(1).decode("latin-1", errors="replace")
                        parts.append(s.replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\"))
                    elif tok.group(2) is not None:
                        hx = tok.group(2)
                        if len(hx) % 2 == 0:
                            try:
                                bts = bytes.fromhex(hx.decode("ascii"))
                                s = bts.decode("latin-1", errors="ignore")
                                if any(c.isprintable() and not c.isspace() for c in s):
                                    parts.append(s)
                            except Exception:
                                pass
                txt = "".join(parts).strip()
                if txt:
                    lines_found.append(normalize_text(txt, lmap))
    raw_lines = [
        {
            "text": t,
            "raw_text": t,
            "bbox": [36.0, round(40.0 + i * 14.0, 2), 576.0, round(52.0 + i * 14.0, 2)],
            "font_size": 10.0,
            "is_bold": False,
            "is_italic": False,
            "has_math_font": False,
            "has_scripts": False,
            "garbled_spans": [],
            "spans": [],
            "extraction_method": "stdlib_raw",
        }
        for i, t in enumerate(lines_found)
    ]
    return [
        {
            "page": 1,
            "pdf_label": None,
            "width": 612.0,
            "height": 792.0,
            "lines": raw_lines,
            "h_rules": [],
            "v_rules": [],
            "images": [],
            "native_tables": [],
        }
    ]


# ---------------------------------------------------------------------------
# Running Header / Footer Isolation
# ---------------------------------------------------------------------------

def _normalize_hf_signature(text: str) -> str:
    s = re.sub(r"\d+", "#", text.strip().lower())
    s = re.sub(r"\s+", " ", s)
    return s


def isolate_headers_footers(
    pages_data: List[Dict[str, Any]], rules: Dict[str, Any]
) -> Tuple[List[Dict[str, Any]], Dict[int, Optional[str]]]:
    """
    Identify and strip running headers & footers across pages while preserving
    them in a dedicated metadata list with exact provenance.
    Also extracts printed page numbers per physical page.
    """
    th = rules["thresholds"]
    pn_re = re.compile(
        rules.get("patterns", {}).get(
            "page_number_only",
            r"^(?:-\s*)?(?:page\s*)?(\d{1,4}|[ivxlcdm]{1,6})(?:\s*/\s*\d{1,4})?(?:\s*-)?$",
        ),
        re.I,
    )
    journal_hf_re = re.compile(
        r"(?:arxiv:|biorxiv|medrxiv|preprint|vol\.\s*\d+|no\.\s*\d+|doi:|copyright|©|ieee\s+trans|proceedings\s+of|journal\s+of|第\s*\d+\s*卷|第\s*\d+\s*期)",
        re.I,
    )
    side_stamp_re = re.compile(
        rules.get("patterns", {}).get(
            "side_margin_stamp",
            r"(?:arxiv:|biorxiv|medrxiv|ssrn|authorized\s+licensed\s+use|downloaded\s+on|downloaded\s+from|preprint\s+submitted)",
        ),
        re.I,
    )

    n_pages = len(pages_data)
    sig_pages: Dict[Tuple[str, str], Set[int]] = {}
    for pd in pages_data:
        ph = pd["height"]
        for ln in pd["lines"]:
            if ln.get("is_rotated"):
                continue
            y_mid = 0.5 * (ln["bbox"][1] + ln["bbox"][3])
            zone = "header" if y_mid <= th["header_zone_ratio"] * ph else (
                "footer" if y_mid >= th["footer_zone_ratio"] * ph else None
            )
            if zone:
                sig = _normalize_hf_signature(ln["text"])
                if sig:
                    sig_pages.setdefault((zone, sig), set()).add(pd["page"])

    min_recur = max(2, math.ceil(n_pages * th["recurring_hf_min_page_ratio"]))
    headers_footers: List[Dict[str, Any]] = []
    printed_page_map: Dict[int, Optional[str]] = {}

    for pd in pages_data:
        pno = pd["page"]
        pw = pd["width"]
        ph = pd["height"]
        kept: List[Dict[str, Any]] = []
        printed_pn: Optional[str] = pd.get("pdf_label")

        for ln in pd["lines"]:
            txt = ln["text"].strip()
            lb = ln["bbox"]
            # Isolate vertical/rotated side-margin stamps (e.g., arXiv/IEEE/bioRxiv watermarks)
            in_side_margin = lb[2] <= 0.085 * pw or lb[0] >= 0.915 * pw
            if in_side_margin and (ln.get("is_rotated") or side_stamp_re.search(txt)):
                headers_footers.append(
                    {
                        "page": pno,
                        "zone": "side_margin",
                        "text": txt,
                        "bbox": lb,
                        "reason": "rotated_side_margin_stamp" if ln.get("is_rotated") else "side_margin_stamp",
                    }
                )
                continue

            y_mid = 0.5 * (lb[1] + lb[3])
            zone = "header" if y_mid <= th["header_zone_ratio"] * ph else (
                "footer" if y_mid >= th["footer_zone_ratio"] * ph else None
            )
            if not zone:
                kept.append(ln)
                continue

            sig = _normalize_hf_signature(txt)
            m_pn = pn_re.match(txt)
            is_pn = bool(m_pn and _is_plausible_page_num(m_pn.group(1)))
            if is_pn and m_pn and not printed_pn:
                printed_pn = m_pn.group(1)

            is_recurring = n_pages >= 2 and len(sig_pages.get((zone, sig), set())) >= min_recur
            is_extreme_journal = (
                (y_mid <= 0.08 * ph or y_mid >= 0.92 * ph)
                and bool(journal_hf_re.search(txt))
                and len(txt) <= 160
            )
            # Catch plausible page number at leading/trailing edge of running header (guard against years like 2025!)
            if (is_recurring or is_extreme_journal) and not printed_pn:
                m_tail = re.search(r"(?:^|\s)(\d{1,4}|[ivxlcdm]{1,5})$", txt, re.I)
                m_lead = re.match(r"^(\d{1,4}|[ivxlcdm]{1,5})\s{2,}\S+", txt, re.I)
                if m_tail and _is_plausible_page_num(m_tail.group(1)):
                    printed_pn = m_tail.group(1)
                elif m_lead and _is_plausible_page_num(m_lead.group(1)):
                    printed_pn = m_lead.group(1)

            if is_pn or is_recurring or is_extreme_journal:
                headers_footers.append(
                    {
                        "page": pno,
                        "zone": zone,
                        "text": txt,
                        "bbox": lb,
                        "reason": "page_number" if is_pn else ("recurring_band" if is_recurring else "margin_journal_meta"),
                    }
                )
            else:
                kept.append(ln)

        pd["lines"] = kept
        printed_page_map[pno] = printed_pn or str(pno)

    return headers_footers, printed_page_map


# ---------------------------------------------------------------------------
# Complex Table Extractor (Ruled + Academic Three-Line + Cross-Page Merge)
# ---------------------------------------------------------------------------

def _dedup_h_rules(h_rules: List[List[float]]) -> List[List[float]]:
    """Merge collinear horizontal rule segments at nearly identical Y coordinates."""
    if not h_rules:
        return []
    sorted_r = sorted(h_rules, key=lambda r: (round(r[1], 1), r[0]))
    merged: List[List[float]] = []
    for r in sorted_r:
        if not merged:
            merged.append(list(r))
            continue
        prev = merged[-1]
        if abs(r[1] - prev[1]) <= 2.5 and r[0] <= prev[2] + 6.0:
            prev[0] = min(prev[0], r[0])
            prev[2] = max(prev[2], r[2])
            prev[1] = round(0.5 * (prev[1] + r[1]), 2)
            prev[3] = prev[1]
        else:
            merged.append(list(r))
    return merged


def _split_line_into_cell_tokens(ln: Dict[str, Any], v_rules_x: List[float]) -> List[Dict[str, Any]]:
    """
    Split a table line into horizontal cell tokens using either vertical rules
    or whitespace gaps between spans/word clusters.
    """
    spans = ln.get("spans") or []
    fsize = max(float(ln.get("font_size", 9.0)), 6.0)
    if not spans:
        # Fallback: split text by 2+ spaces
        parts = [p.strip() for p in re.split(r"\s{2,}|\t+", ln["text"]) if p.strip()]
        if len(parts) <= 1:
            return [{"text": ln["text"].strip(), "bbox": ln["bbox"]}]
        w = max(ln["bbox"][2] - ln["bbox"][0], 10.0)
        step = w / len(parts)
        return [
            {
                "text": p,
                "bbox": [round(ln["bbox"][0] + i * step, 2), ln["bbox"][1], round(ln["bbox"][0] + (i + 1) * step, 2), ln["bbox"][3]],
            }
            for i, p in enumerate(parts)
        ]

    # Sort spans left to right and group into cell tokens
    spans_sorted = sorted(spans, key=lambda s: s["bbox"][0])
    tokens: List[Dict[str, Any]] = []
    gap_thresh = max(1.15 * fsize, 8.5)

    for sp in spans_sorted:
        txt = sp.get("text", "").strip()
        if not txt:
            continue
        sb = sp["bbox"]
        if not tokens:
            tokens.append({"text": txt, "bbox": list(sb)})
            continue
        prev = tokens[-1]
        gap = sb[0] - prev["bbox"][2]
        crossed_vrule = any(prev["bbox"][2] - 1.5 <= vx <= sb[0] + 1.5 for vx in v_rules_x)
        if crossed_vrule or gap >= gap_thresh:
            tokens.append({"text": txt, "bbox": list(sb)})
        else:
            sep = " " if gap >= max(0.18 * fsize, 1.5) else ""
            prev["text"] = f"{prev['text']}{sep}{txt}".strip()
            prev["bbox"] = _bbox_union([prev["bbox"], sb])
    return tokens


def _infer_column_intervals(row_tokens_list: List[List[Dict[str, Any]]]) -> List[Tuple[float, float]]:
    """Cluster X-intervals from table data rows to infer logical column boundaries."""
    raw_intervals: List[Tuple[float, float]] = []
    for row_toks in row_tokens_list:
        for tok in row_toks:
            raw_intervals.append((tok["bbox"][0], tok["bbox"][2]))
    if not raw_intervals:
        return []
    min_x = min(iv[0] for iv in raw_intervals)
    max_x = max(iv[1] for iv in raw_intervals)
    total_w = max(max_x - min_x, 1.0)
    # Exclude outlier full-width spanning tokens when clustering data columns
    intervals = [iv for iv in raw_intervals if (iv[1] - iv[0]) <= 0.65 * total_w]
    if not intervals:
        intervals = raw_intervals
    intervals.sort(key=lambda iv: (iv[0], iv[1]))
    clusters: List[List[float]] = []
    for x0, x1 in intervals:
        if not clusters:
            clusters.append([x0, x1])
            continue
        # Merge if horizontal overlap exists (with tiny 2pt tolerance)
        if x0 <= clusters[-1][1] + 2.0:
            clusters[-1][1] = max(clusters[-1][1], x1)
        else:
            clusters.append([x0, x1])
    return [(round(c[0], 2), round(c[1], 2)) for c in clusters]


def _build_structured_table_grid(
    table_lines: List[Dict[str, Any]],
    h_rules_in_box: List[List[float]],
    v_rules_in_box: List[List[float]],
    page_no: int,
) -> Optional[Dict[str, Any]]:
    """Reconstruct cell grid with rowspan/colspan from table lines and ruling lines."""
    if len(table_lines) < 2:
        return None
    v_xs = sorted({round(0.5 * (vr[0] + vr[2]), 1) for vr in v_rules_in_box})

    # Group table_lines into visual rows by Y overlap
    sorted_lines = sorted(table_lines, key=lambda l: (l["bbox"][1], l["bbox"][0]))
    visual_rows: List[List[Dict[str, Any]]] = []
    for ln in sorted_lines:
        if not visual_rows:
            visual_rows.append([ln])
            continue
        prev_y0 = min(x["bbox"][1] for x in visual_rows[-1])
        prev_y1 = max(x["bbox"][3] for x in visual_rows[-1])
        y_ov = min(prev_y1, ln["bbox"][3]) - max(prev_y0, ln["bbox"][1])
        min_h = max(min(prev_y1 - prev_y0, ln["bbox"][3] - ln["bbox"][1]), 6.0)
        if y_ov >= 0.35 * min_h:
            visual_rows[-1].append(ln)
        else:
            visual_rows.append([ln])

    row_tokens: List[Tuple[float, float, List[Dict[str, Any]]]] = []
    for vrow in visual_rows:
        toks: List[Dict[str, Any]] = []
        for ln in sorted(vrow, key=lambda x: x["bbox"][0]):
            toks.extend(_split_line_into_cell_tokens(ln, v_xs))
        toks.sort(key=lambda t: t["bbox"][0])
        if toks:
            ry0 = min(t["bbox"][1] for t in toks)
            ry1 = max(t["bbox"][3] for t in toks)
            row_tokens.append((ry0, ry1, toks))

    if len(row_tokens) < 2:
        return None

    # Determine header boundary via internal horizontal midrule (booktabs three-line style!)
    top_y = row_tokens[0][0]
    bot_y = row_tokens[-1][1]
    internal_h_ys = sorted(
        {r[1] for r in h_rules_in_box if top_y + 4.0 < r[1] < bot_y - 4.0}
    )
    header_row_count = 1
    if internal_h_ys:
        # First full-width internal rule below top header rows is typically the midrule
        box_w = max(max(t["bbox"][2] for _, _, ts in row_tokens for t in ts) - min(t["bbox"][0] for _, _, ts in row_tokens for t in ts), 1.0)
        full_midrules = [
            r[1]
            for r in h_rules_in_box
            if top_y + 4.0 < r[1] < bot_y - 4.0 and (r[2] - r[0]) >= 0.72 * box_w
        ]
        if full_midrules:
            mid_y = min(full_midrules)
            cnt = sum(1 for ry0, ry1, _ in row_tokens if 0.5 * (ry0 + ry1) < mid_y)
            if 1 <= cnt <= min(4, len(row_tokens) - 1):
                header_row_count = cnt

    # Infer column intervals from data rows (avoid spanning headers merging columns!)
    data_tok_rows = [ts for _, _, ts in row_tokens[header_row_count:]]
    col_intervals = _infer_column_intervals(data_tok_rows)
    if len(col_intervals) < 2:
        col_intervals = _infer_column_intervals([ts for _, _, ts in row_tokens])
    if len(col_intervals) < 2:
        return None

    n_cols = len(col_intervals)
    n_rows = len(row_tokens)

    # Build expanded midpoint column zones for accurate centered spanning-header mapping
    col_zones: List[Tuple[float, float]] = []
    for ci in range(n_cols):
        zx0 = col_intervals[ci][0] - 12.0 if ci == 0 else 0.5 * (col_intervals[ci - 1][1] + col_intervals[ci][0])
        zx1 = col_intervals[ci][1] + 12.0 if ci == n_cols - 1 else 0.5 * (col_intervals[ci][1] + col_intervals[ci + 1][0])
        col_zones.append((zx0, zx1))

    # Map every token to column span [c_start, c_end]
    grid_text: List[List[Optional[str]]] = [["" for _ in range(n_cols)] for _ in range(n_rows)]
    colspans: List[List[int]] = [[1 for _ in range(n_cols)] for _ in range(n_rows)]
    rowspans: List[List[int]] = [[1 for _ in range(n_cols)] for _ in range(n_rows)]
    occupied: List[List[bool]] = [[False for _ in range(n_cols)] for _ in range(n_rows)]

    for r_idx, (_, _, toks) in enumerate(row_tokens):
        is_hdr = r_idx < header_row_count
        for tok in toks:
            tx0, tx1 = tok["bbox"][0], tok["bbox"][2]
            tmid = 0.5 * (tx0 + tx1)
            target_boxes = col_zones if is_hdr else col_intervals
            overlapped: List[int] = []
            for c_idx, (cx0, cx1) in enumerate(target_boxes):
                ov = min(tx1, cx1) - max(tx0, cx0)
                min_req = 6.0 if is_hdr else 0.0
                if ov > min_req:
                    overlapped.append(c_idx)
            if not overlapped:
                # Nearest column center
                c_best = min(range(n_cols), key=lambda ci: abs(tmid - 0.5 * (col_intervals[ci][0] + col_intervals[ci][1])))
                overlapped = [c_best]

            c0, c1 = overlapped[0], overlapped[-1]
            # Only treat as multi-column colspan if header row or genuinely wide span across >1 col
            if c1 > c0 and (is_hdr or (tx1 - tx0) > 1.2 * (col_intervals[c0][1] - col_intervals[c0][0])):
                span = c1 - c0 + 1
                if not occupied[r_idx][c0]:
                    grid_text[r_idx][c0] = (grid_text[r_idx][c0] + " " + tok["text"]).strip() if grid_text[r_idx][c0] else tok["text"]
                    colspans[r_idx][c0] = span
                    for cc in range(c0, c1 + 1):
                        occupied[r_idx][cc] = True
                    for cc in range(c0 + 1, c1 + 1):
                        grid_text[r_idx][cc] = None
            else:
                # Single column placement (pick column with largest overlap)
                c_best = max(overlapped, key=lambda ci: min(tx1, col_intervals[ci][1]) - max(tx0, col_intervals[ci][0]))
                if grid_text[r_idx][c_best] is None:
                    # Fallback if slot was covered
                    grid_text[r_idx][c_best] = tok["text"]
                else:
                    grid_text[r_idx][c_best] = (grid_text[r_idx][c_best] + " " + tok["text"]).strip() if grid_text[r_idx][c_best] else tok["text"]
                occupied[r_idx][c_best] = True

    # Detect vertical rowspans inside multi-row headers (empty slot directly below a header cell)
    if header_row_count > 1:
        for r_idx in range(header_row_count - 1):
            for c_idx in range(n_cols):
                if grid_text[r_idx][c_idx] and grid_text[r_idx][c_idx] != "":
                    cspan = colspans[r_idx][c_idx]
                    next_r = r_idx + 1
                    while next_r < header_row_count:
                        if all(grid_text[next_r][cc] == "" for cc in range(c_idx, c_idx + cspan)):
                            rowspans[r_idx][c_idx] += 1
                            for cc in range(c_idx, c_idx + cspan):
                                grid_text[next_r][cc] = None
                            next_r += 1
                        else:
                            break

    cells: List[Dict[str, Any]] = []
    for r_idx in range(n_rows):
        for c_idx in range(n_cols):
            val = grid_text[r_idx][c_idx]
            if val is None:
                continue
            cells.append(
                {
                    "row": r_idx,
                    "col": c_idx,
                    "rowspan": rowspans[r_idx][c_idx],
                    "colspan": colspans[r_idx][c_idx],
                    "text": val,
                    "is_header": r_idx < header_row_count,
                    "page": page_no,
                }
            )

    return {
        "header_rows": header_row_count,
        "row_count": n_rows,
        "col_count": n_cols,
        "cells": cells,
    }


def render_table_markdown_and_html(
    cells: List[Dict[str, Any]], row_count: int, col_count: int, header_rows: int
) -> Tuple[str, str]:
    """Serialize structured cell grid into both clean Markdown and HTML with rowspan/colspan."""
    # Expand logical grid for Markdown
    md_grid = [["" for _ in range(col_count)] for _ in range(row_count)]
    for cell in cells:
        r0, c0 = cell["row"], cell["col"]
        rs, cs = cell.get("rowspan", 1), cell.get("colspan", 1)
        txt = cell.get("text", "").replace("|", "\\|").replace("\n", " ").strip()
        for rr in range(r0, min(r0 + rs, row_count)):
            for cc in range(c0, min(c0 + cs, col_count)):
                if rr == r0 and cc == c0:
                    md_grid[rr][cc] = txt
                elif cell.get("is_header") and cs > 1 and rr == r0:
                    md_grid[rr][cc] = txt  # Repeat spanning header label in Markdown for unambiguous col alignment

    # Collapse multi-row header into single Markdown header row using " / "
    if header_rows > 1 and row_count >= header_rows:
        merged_hdr: List[str] = []
        for cc in range(col_count):
            parts: List[str] = []
            for rr in range(header_rows):
                v = md_grid[rr][cc].strip()
                if v and (not parts or parts[-1] != v):
                    parts.append(v)
            merged_hdr.append(" / ".join(parts))
        md_rows = [merged_hdr] + md_grid[header_rows:]
    else:
        md_rows = md_grid

    md_lines: List[str] = []
    if md_rows:
        md_lines.append("| " + " | ".join(md_rows[0]) + " |")
        md_lines.append("| " + " | ".join(["---"] * col_count) + " |")
        for r in md_rows[1:]:
            md_lines.append("| " + " | ".join(r) + " |")
    md_str = "\n".join(md_lines)

    # Faithful HTML with exact rowspan & colspan
    by_row: Dict[int, List[Dict[str, Any]]] = {}
    for cell in cells:
        by_row.setdefault(cell["row"], []).append(cell)
    html_parts = ["<table>"]
    if header_rows > 0:
        html_parts.append("  <thead>")
        for r_idx in range(min(header_rows, row_count)):
            html_parts.append("    <tr>")
            for cell in sorted(by_row.get(r_idx, []), key=lambda x: x["col"]):
                attrs = ""
                if cell.get("rowspan", 1) > 1:
                    attrs += f' rowspan="{cell["rowspan"]}"'
                if cell.get("colspan", 1) > 1:
                    attrs += f' colspan="{cell["colspan"]}"'
                html_parts.append(f"      <th{attrs}>{html_lib.escape(cell.get('text', ''))}</th>")
            html_parts.append("    </tr>")
        html_parts.append("  </thead>")
    html_parts.append("  <tbody>")
    for r_idx in range(header_rows, row_count):
        html_parts.append("    <tr>")
        for cell in sorted(by_row.get(r_idx, []), key=lambda x: x["col"]):
            attrs = ""
            if cell.get("rowspan", 1) > 1:
                attrs += f' rowspan="{cell["rowspan"]}"'
            if cell.get("colspan", 1) > 1:
                attrs += f' colspan="{cell["colspan"]}"'
            html_parts.append(f"      <td{attrs}>{html_lib.escape(cell.get('text', ''))}</td>")
        html_parts.append("    </tr>")
    html_parts.append("  </tbody>")
    html_parts.append("</table>")
    return md_str, "\n".join(html_parts)


def _extract_table_number_key(label: str) -> Optional[str]:
    """Normalize table keys across Arabic ('1', '2.1'), Supplementary ('s1', 'a.1'), and IEEE Roman ('i'..'xx')."""
    s = (label or "").strip()
    if not s:
        return None
    m_sup = re.search(r"\b([SA]\.?\d+(?:[.\-]\d+)*[a-zA-Z]?)\b", s, re.I)
    if m_sup:
        return m_sup.group(1).lower().replace(".", "")
    m_num = re.search(r"(\d+(?:[.\-]\d+)*[a-zA-Z]?)", s)
    if m_num:
        return m_num.group(1).lower()
    m_rom = re.search(r"\b([IVXLCDM]{1,6})\b", s)
    if m_rom:
        return f"roman_{m_rom.group(1).lower()}"
    return None


def extract_page_tables(
    pd: Dict[str, Any], rules: Dict[str, Any]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Set[int]]:
    """
    Detect tables on a page (three-line booktabs + ruled + native find_tables),
    associate captions, detect image-only tables, and return:
      (tables, anomalies, consumed_line_indices)
    """
    pno = pd["page"]
    pw, ph = pd["width"], pd["height"]
    lines = pd["lines"]
    h_rules = _dedup_h_rules(pd.get("h_rules", []))
    v_rules = pd.get("v_rules", [])
    images = pd.get("images", [])
    pat = rules.get("patterns", {})
    tab_cap_re = re.compile(
        pat.get("table_caption", r"^((?:Tab(?:le)?\.?)\s*\d+|表\s*\d+)\s*(.*)$"),
        re.I,
    )

    # Locate all table captions on the page
    caption_indices: List[Tuple[int, re.Match]] = []
    for idx, ln in enumerate(lines):
        m = tab_cap_re.match(ln["text"].strip())
        if m:
            caption_indices.append((idx, m))

    tables: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    consumed_lines: Set[int] = set()
    claimed_boxes: List[List[float]] = []

    # 1. Three-line / ruled horizontal rule stacks
    wide_rules = [r for r in h_rules if (r[2] - r[0]) >= max(0.28 * pw, 120.0)]
    wide_rules.sort(key=lambda r: (r[1], r[0]))
    used_rule_ids: Set[int] = set()
    caption_ys = [0.5 * (lines[ci]["bbox"][1] + lines[ci]["bbox"][3]) for ci, _ in caption_indices]

    def _has_break_between_rules(y_top: float, y_bot: float, x_lo: float, x_hi: float) -> bool:
        """Return True if a table caption or a large blank vertical gap separates two horizontal rules."""
        if y_bot - y_top <= 24.0:
            return False
        # Break if a new Table caption appears between y_top and y_bot
        if any(y_top + 2.0 < cy < y_bot - 2.0 for cy in caption_ys):
            return True
        # Break if there is a blank vertical gap > 36pt with no lines inside [x_lo, x_hi]
        mid_lines = sorted(
            [
                ln["bbox"]
                for ln in lines
                if y_top - 2.0 <= 0.5 * (ln["bbox"][1] + ln["bbox"][3]) <= y_bot + 2.0
                and ln["bbox"][0] >= x_lo - 15.0
                and ln["bbox"][2] <= x_hi + 15.0
            ],
            key=lambda b: b[1],
        )
        if not mid_lines:
            return (y_bot - y_top) > 36.0
        if mid_lines[0][1] - y_top > 36.0:
            return True
        for k in range(1, len(mid_lines)):
            if mid_lines[k][1] - mid_lines[k - 1][3] > 36.0:
                return True
        if y_bot - mid_lines[-1][3] > 36.0:
            return True
        return False

    for i in range(len(wide_rules)):
        if i in used_rule_ids:
            continue
        r0 = wide_rules[i]
        group = [i]
        gx0, gx1 = r0[0], r0[2]
        last_y = r0[1]
        for j in range(i + 1, len(wide_rules)):
            if j in used_rule_ids:
                continue
            rj = wide_rules[j]
            ov = min(gx1, rj[2]) - max(gx0, rj[0])
            min_w = max(min(gx1 - gx0, rj[2] - rj[0]), 1.0)
            if (
                ov / min_w >= 0.55
                and (rj[1] - last_y) <= 0.45 * ph
                and not _has_break_between_rules(last_y, rj[1], min(gx0, rj[0]), max(gx1, rj[2]))
            ):
                group.append(j)
                gx0 = min(gx0, rj[0])
                gx1 = max(gx1, rj[2])
                last_y = rj[1]
            elif (rj[1] - last_y) > 0.45 * ph:
                break
        if len(group) >= 2:
            top_y = wide_rules[group[0]][1]
            bot_y = wide_rules[group[-1]][1]
            if bot_y - top_y < 22.0:
                continue
            cand_box = [round(gx0 - 6.0, 2), round(top_y - 3.0, 2), round(gx1 + 6.0, 2), round(bot_y + 3.0, 2)]
            inside_idxs = [
                idx
                for idx, ln in enumerate(lines)
                if idx not in consumed_lines
                and (top_y - 4.0) <= 0.5 * (ln["bbox"][1] + ln["bbox"][3]) <= (bot_y + 4.0)
                and ln["bbox"][0] >= gx0 - 12.0
                and ln["bbox"][2] <= gx1 + 12.0
            ]
            if len(inside_idxs) >= 2:
                # Filter rules inside candidate box
                box_h_rules = [r for r in h_rules if top_y - 4.0 <= r[1] <= bot_y + 4.0 and r[0] >= gx0 - 12.0 and r[2] <= gx1 + 12.0]
                box_v_rules = [r for r in v_rules if gx0 - 12.0 <= r[0] <= gx1 + 12.0 and r[1] <= bot_y + 4.0 and r[3] >= top_y - 4.0]
                grid = _build_structured_table_grid([lines[k] for k in inside_idxs], box_h_rules, box_v_rules, pno)
                if grid:
                    md, htm = render_table_markdown_and_html(
                        grid["cells"], grid["row_count"], grid["col_count"], grid["header_rows"]
                    )
                    tables.append(
                        {
                            "page": pno,
                            "bbox": cand_box,
                            "header_rows": grid["header_rows"],
                            "row_count": grid["row_count"],
                            "col_count": grid["col_count"],
                            "cells": grid["cells"],
                            "markdown": md,
                            "html": htm,
                            "extraction_method": "geometric_ruled_or_booktabs",
                            "confidence": 0.93,
                            "caption": "",
                            "label": "",
                            "caption_bbox": None,
                        }
                    )
                    for k in inside_idxs:
                        consumed_lines.add(k)
                    for gid in group:
                        used_rule_ids.add(gid)
                    claimed_boxes.append(cand_box)

    # 2. Opportunistic native tables (for borderless or boxed grids not yet claimed)
    for ntb in pd.get("native_tables", []):
        nb = ntb["bbox"]
        if any(_bbox_overlap_ratio(nb, cb) >= 0.45 for cb in claimed_boxes):
            continue
        rows = ntb.get("rows", [])
        if len(rows) < 2:
            continue
        n_cols = max(len(r) for r in rows)
        if n_cols < 2:
            continue
        # Guard against pymupdf.find_tables() falsely absorbing 2-column prose boxes
        flat_cells = [str(c or "").strip() for r in rows for c in r]
        non_empty = [c for c in flat_cells if c]
        if not non_empty:
            continue
        empty_ratio = 1.0 - (len(non_empty) / max(len(flat_cells), 1))
        avg_cell_len = sum(len(c) for c in non_empty) / len(non_empty)
        near_tab_cap = any(
            (-15.0 <= nb[1] - lines[ci]["bbox"][3] <= 75.0 or -15.0 <= lines[ci]["bbox"][1] - nb[3] <= 50.0)
            for ci, _ in caption_indices
        )
        if not near_tab_cap and (empty_ratio > 0.65 or avg_cell_len > 170.0):
            continue
        cells = []
        for r_i, row in enumerate(rows):
            for c_i in range(n_cols):
                txt = row[c_i] if c_i < len(row) else ""
                cells.append(
                    {
                        "row": r_i,
                        "col": c_i,
                        "rowspan": 1,
                        "colspan": 1,
                        "text": txt,
                        "is_header": r_i == 0,
                        "page": pno,
                    }
                )
        md, htm = render_table_markdown_and_html(cells, len(rows), n_cols, 1)
        tables.append(
            {
                "page": pno,
                "bbox": nb,
                "header_rows": 1,
                "row_count": len(rows),
                "col_count": n_cols,
                "cells": cells,
                "markdown": md,
                "html": htm,
                "extraction_method": ntb.get("method", "native_find_tables"),
                "confidence": 0.88,
                "caption": "",
                "label": "",
                "caption_bbox": None,
            }
        )
        for idx, ln in enumerate(lines):
            if _bbox_overlap_ratio(ln["bbox"], nb) >= 0.50:
                consumed_lines.add(idx)
        claimed_boxes.append(nb)

    # 3. Associate Table Captions with tables & detect IMAGE_TABLE_DETECTED
    used_captions: Set[int] = set()
    for tb in tables:
        tb_box = tb["bbox"]
        best_cap: Optional[Tuple[float, int, re.Match]] = None
        for c_idx, m in caption_indices:
            if c_idx in used_captions or c_idx in consumed_lines:
                continue
            cb = lines[c_idx]["bbox"]
            # Horizontal alignment check
            x_ov = min(cb[2], tb_box[2]) - max(cb[0], tb_box[0])
            if x_ov < -20.0:
                continue
            # Prefer caption just above table (within 60pt), or just below (within 40pt)
            dist_above = tb_box[1] - cb[3]
            dist_below = cb[1] - tb_box[3]
            if -6.0 <= dist_above <= 65.0:
                score = abs(dist_above)
            elif -6.0 <= dist_below <= 40.0:
                score = abs(dist_below) + 15.0
            else:
                continue
            if best_cap is None or score < best_cap[0]:
                best_cap = (score, c_idx, m)
        if best_cap:
            _, c_idx, m = best_cap
            used_captions.add(c_idx)
            tb["label"] = m.group(1).strip()
            tb["caption"] = lines[c_idx]["text"].strip()
            tb["caption_bbox"] = lines[c_idx]["bbox"]
            # Check multi-line caption continuation immediately below caption line and above table
            cap_lines = [lines[c_idx]["text"].strip()]
            cap_boxes = [lines[c_idx]["bbox"]]
            consumed_lines.add(c_idx)
            for nxt in range(c_idx + 1, min(c_idx + 4, len(lines))):
                if nxt in consumed_lines:
                    continue
                nb = lines[nxt]["bbox"]
                if nb[1] - cap_boxes[-1][3] <= 5.0 and nb[3] <= tb_box[1] + 2.0 and abs(nb[0] - cap_boxes[0][0]) <= 30.0:
                    cap_lines.append(lines[nxt]["text"].strip())
                    cap_boxes.append(nb)
                    consumed_lines.add(nxt)
                else:
                    break
            tb["caption"] = " ".join(cap_lines)
            tb["caption_bbox"] = _bbox_union(cap_boxes)

    # Check unmatched table captions for image-only tables OR borderless whitespace-aligned tables!
    for c_idx, m in caption_indices:
        if c_idx in used_captions:
            continue
        cb = lines[c_idx]["bbox"]
        is_image_table = False
        for im in images:
            ib = im["bbox"]
            iw, ih = ib[2] - ib[0], ib[3] - ib[1]
            if iw < 70.0 or ih < 30.0:
                continue
            dist_below = ib[1] - cb[3]
            dist_above = cb[1] - ib[3]
            x_ov = min(cb[2], ib[2]) - max(cb[0], ib[0])
            if x_ov >= -15.0 and ((-10.0 <= dist_below <= 70.0) or (-10.0 <= dist_above <= 50.0)):
                inner_chars = sum(
                    len(ln["text"].strip())
                    for idx, ln in enumerate(lines)
                    if idx != c_idx and _bbox_overlap_ratio(ln["bbox"], ib) >= 0.45
                )
                if inner_chars < 15:
                    anomalies.append(
                        {
                            "code": "IMAGE_TABLE_DETECTED",
                            "severity": "high",
                            "page": pno,
                            "bbox": ib,
                            "caption": lines[c_idx]["text"].strip(),
                            "reason": f"Table caption '{lines[c_idx]['text'].strip()[:80]}' is paired with a raster image containing {inner_chars} text chars.",
                            "manual_takeover_hint": "Do not fabricate cell values; inspect rendered image or apply table OCR.",
                        }
                    )
                    is_image_table = True
                    break
        if is_image_table:
            continue

        # Fallback: borderless whitespace-aligned table immediately below an unmatched caption
        cand_rows: List[Tuple[int, List[Dict[str, Any]]]] = []
        last_y = cb[3]
        for idx, ln in sorted(enumerate(lines), key=lambda kv: (kv[1]["bbox"][1], kv[1]["bbox"][0])):
            if idx == c_idx or idx in consumed_lines:
                continue
            lb = ln["bbox"]
            if lb[1] < cb[3] - 2.0:
                continue
            if lb[1] - last_y > 22.0:
                if len(cand_rows) >= 3:
                    break
                if lb[1] - cb[3] > 42.0:
                    break
            toks = _split_line_into_cell_tokens(ln, [])
            if len(toks) >= 2 and (lb[2] - lb[0]) <= 0.96 * pw:
                cand_rows.append((idx, toks))
                last_y = max(last_y, lb[3])
            elif cand_rows:
                break
        if len(cand_rows) >= 3:
            row_idxs = [ri for ri, _ in cand_rows]
            grid = _build_structured_table_grid([lines[k] for k in row_idxs], [], [], pno)
            if grid and grid["col_count"] >= 2 and grid["row_count"] >= 3:
                tb_bbox = _bbox_union([lines[k]["bbox"] for k in row_idxs])
                if not any(_bbox_overlap_ratio(tb_bbox, ex) >= 0.45 for ex in claimed_boxes):
                    md, htm = render_table_markdown_and_html(
                        grid["cells"], grid["row_count"], grid["col_count"], grid["header_rows"]
                    )
                    tables.append(
                        {
                            "page": pno,
                            "bbox": tb_bbox,
                            "header_rows": grid["header_rows"],
                            "row_count": grid["row_count"],
                            "col_count": grid["col_count"],
                            "cells": grid["cells"],
                            "markdown": md,
                            "html": htm,
                            "extraction_method": "whitespace_aligned_borderless",
                            "confidence": 0.84,
                            "caption": lines[c_idx]["text"].strip(),
                            "label": m.group(1).strip(),
                            "caption_bbox": cb,
                        }
                    )
                    used_captions.add(c_idx)
                    consumed_lines.add(c_idx)
                    for k in row_idxs:
                        consumed_lines.add(k)
                    claimed_boxes.append(tb_bbox)

    return tables, anomalies, consumed_lines


def merge_continuation_tables(
    all_page_tables: List[Dict[str, Any]], page_heights: Dict[int, float], rules: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """
    Merge cross-page continuation tables (e.g., 'Table 2 (continued)' / '表2（续）'
    or header-less matching-column continuation at top of next page) while
    preserving per-page raw bounding boxes and per-cell source page provenance.
    """
    if not all_page_tables:
        return []
    cont_kws = [k.lower() for k in rules.get("patterns", {}).get("continuation_keywords", ["continued", "cont.", "续"])]
    sorted_tbs = sorted(all_page_tables, key=lambda t: (t["page"], t["bbox"][1]))
    merged: List[Dict[str, Any]] = []

    for tb in sorted_tbs:
        entry = {
            "table_id": "",
            "logical_table_key": _extract_table_number_key(tb.get("label", "")) or "",
            "label": tb.get("label", ""),
            "caption": tb.get("caption", ""),
            "pages": [tb["page"]],
            "bboxes": [{"page": tb["page"], "bbox": tb["bbox"]}],
            "is_continuation_merged": False,
            "header_rows": tb["header_rows"],
            "row_count": tb["row_count"],
            "col_count": tb["col_count"],
            "cells": list(tb["cells"]),
            "markdown": tb["markdown"],
            "html": tb["html"],
            "extraction_method": tb["extraction_method"],
            "confidence": tb["confidence"],
            "anomalies": [],
        }

        if merged:
            prev = merged[-1]
            prev_page = prev["pages"][-1]
            cur_page = tb["page"]
            ph_prev = page_heights.get(prev_page, 792.0)
            ph_cur = page_heights.get(cur_page, 792.0)
            prev_last_bbox = prev["bboxes"][-1]["bbox"]

            is_next_page = cur_page == prev_page + 1
            prev_near_bottom = prev_last_bbox[3] >= 0.42 * ph_prev
            cur_near_top = tb["bbox"][1] <= 0.42 * ph_cur
            cap_lower = (tb.get("caption") or "").lower()
            has_cont_kw = any(kw in cap_lower for kw in cont_kws)
            same_key = (
                bool(entry["logical_table_key"])
                and entry["logical_table_key"] == prev["logical_table_key"]
            )
            no_new_cap = not tb.get("caption")
            same_cols = tb["col_count"] == prev["col_count"]

            should_merge = False
            if is_next_page and same_cols:
                if has_cont_kw and (same_key or not entry["logical_table_key"]):
                    should_merge = True
                elif same_key and (prev_near_bottom or cur_near_top):
                    should_merge = True
                elif prev_near_bottom and cur_near_top and no_new_cap:
                    should_merge = True

            if should_merge:
                # Check whether top header row(s) of continuation repeat prev's header row
                prev_hdr_texts = [
                    re.sub(r"\s+", " ", c["text"].strip().lower())
                    for c in prev["cells"]
                    if c["row"] == 0
                ]
                cur_hdr_texts = [
                    re.sub(r"\s+", " ", c["text"].strip().lower())
                    for c in tb["cells"]
                    if c["row"] == 0
                ]
                skip_rows = 0
                if prev_hdr_texts and cur_hdr_texts and prev_hdr_texts == cur_hdr_texts:
                    skip_rows = tb["header_rows"]

                row_offset = prev["row_count"] - skip_rows
                for cell in tb["cells"]:
                    if cell["row"] < skip_rows:
                        continue
                    new_cell = dict(cell)
                    new_cell["row"] = cell["row"] + row_offset
                    new_cell["is_header"] = False
                    prev["cells"].append(new_cell)

                prev["row_count"] += tb["row_count"] - skip_rows
                prev["pages"].append(cur_page)
                prev["bboxes"].append({"page": cur_page, "bbox": tb["bbox"]})
                prev["is_continuation_merged"] = True
                md, htm = render_table_markdown_and_html(
                    prev["cells"], prev["row_count"], prev["col_count"], prev["header_rows"]
                )
                prev["markdown"] = md
                prev["html"] = htm
                continue

        merged.append(entry)

    for idx, tb in enumerate(merged, start=1):
        tb["table_id"] = f"tbl_{idx:03d}"
    return merged


# ---------------------------------------------------------------------------
# Band-Aware Multi-Column Reading Order (XY-Cut + Gutter Histogram)
# ---------------------------------------------------------------------------

def detect_column_gutters(
    lines: List[Dict[str, Any]], page_width: float, rules: Dict[str, Any]
) -> List[Tuple[float, float]]:
    """
    Detect vertical column gutters via 1D X-occupancy histogram of narrow lines.
    Returns list of gutter (x_start, x_end) intervals sorted left-to-right.
    """
    th = rules["thresholds"]
    if page_width <= 0:
        return []
    narrow = [
        ln for ln in lines
        if 15.0 < (ln["bbox"][2] - ln["bbox"][0]) < th["spanning_block_width_ratio"] * page_width
    ]
    if len(narrow) < 6:
        return []

    n_bins = 200
    bin_w = page_width / n_bins
    occ = [0] * n_bins
    for ln in narrow:
        b0 = max(0, min(n_bins - 1, int(ln["bbox"][0] / bin_w)))
        b1 = max(0, min(n_bins - 1, int(ln["bbox"][2] / bin_w)))
        for b in range(b0, b1 + 1):
            occ[b] += 1

    min_gutter_bins = max(2, int(th["min_column_gutter_ratio"] * n_bins))
    max_cross = max(1, int(0.05 * len(narrow)))

    def find_best_gutter(lo_frac: float, hi_frac: float) -> Optional[Tuple[float, float]]:
        b_lo = int(lo_frac * n_bins)
        b_hi = int(hi_frac * n_bins)
        best: Optional[Tuple[int, int, int]] = None  # (len, start, end)
        cur_start: Optional[int] = None
        for b in range(b_lo, b_hi + 1):
            if occ[b] <= max_cross:
                if cur_start is None:
                    cur_start = b
            else:
                if cur_start is not None:
                    glen = b - cur_start
                    if glen >= min_gutter_bins:
                        if best is None or glen > best[0]:
                            best = (glen, cur_start, b)
                    cur_start = None
        if cur_start is not None:
            glen = (b_hi + 1) - cur_start
            if glen >= min_gutter_bins and (best is None or glen > best[0]):
                best = (glen, cur_start, b_hi + 1)
        if not best:
            return None
        return (round(best[1] * bin_w, 2), round(best[2] * bin_w, 2))

    # Try 3-column first (two gutters near 1/3 and 2/3)
    g3_left = find_best_gutter(0.27, 0.40)
    g3_right = find_best_gutter(0.60, 0.73)
    if g3_left and g3_right:
        c1 = sum(1 for ln in narrow if ln["bbox"][2] <= g3_left[1] + 4)
        c2 = sum(1 for ln in narrow if ln["bbox"][0] >= g3_left[0] - 4 and ln["bbox"][2] <= g3_right[1] + 4)
        c3 = sum(1 for ln in narrow if ln["bbox"][0] >= g3_right[0] - 4)
        if c1 >= 3 and c2 >= 3 and c3 >= 3:
            return [g3_left, g3_right]

    # Try 2-column gutter near page center
    g2 = find_best_gutter(0.38, 0.62)
    if g2:
        g_mid = 0.5 * (g2[0] + g2[1])
        left_cnt = sum(1 for ln in narrow if ln["bbox"][2] <= g2[1] + 6)
        right_cnt = sum(1 for ln in narrow if ln["bbox"][0] >= g2[0] - 6)
        if left_cnt >= 3 and right_cnt >= 3 and min(left_cnt, right_cnt) >= 0.12 * len(narrow):
            return [g2]
    return []


def _assign_line_column(
    ln: Dict[str, Any], gutters: List[Tuple[float, float]], page_width: float, rules: Dict[str, Any]
) -> str:
    """Assign a line to 'full' (spanning across columns) or 'col_0', 'col_1', ..."""
    if not gutters:
        return "full"
    x0, _, x1, _ = ln["bbox"]
    w = x1 - x0
    if w >= rules["thresholds"]["spanning_block_width_ratio"] * page_width:
        return "full"
    # Check if line crosses any gutter significantly on both sides
    for gx0, gx1 in gutters:
        if x0 < gx0 - 10.0 and x1 > gx1 + 10.0:
            return "full"
    x_mid = 0.5 * (x0 + x1)
    for idx, (gx0, gx1) in enumerate(gutters):
        if x_mid < 0.5 * (gx0 + gx1):
            return f"col_{idx}"
    return f"col_{len(gutters)}"


def order_page_items_band_aware(
    prose_lines: List[Dict[str, Any]],
    page_tables: List[Dict[str, Any]],
    h_rules: List[List[float]],
    page_width: float,
    page_height: float,
    rules: Dict[str, Any],
    fallback_gutters: Optional[List[Tuple[float, float]]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Tuple[float, float]]]:
    """
    Order all lines and table anchors on a page using band-aware XY-cut:
      - Separates footnotes at the bottom of columns/page
      - Inherits document-level dominant gutters on sparse table/figure-heavy pages
      - Slices the page horizontally at spanning items (title, abstract, wide tables)
      - Keeps consecutive spanning prose lines in the same band so full-width paragraphs merge cleanly
      - Reads each multi-column band strictly column-by-column, top-to-bottom.
    Returns: (ordered_stream_items, extracted_footnotes, detected_gutters)
    """
    th = rules["thresholds"]
    fn_re = re.compile(rules.get("patterns", {}).get("footnote_start", r"^(\[?\d{1,2}\]?|[\*†‡§¶]|[①-⑩])\s+\S+"))

    gutters = detect_column_gutters(prose_lines, page_width, rules)
    if not gutters and fallback_gutters:
        # Inherit dominant document gutters on sparse pages if narrow lines respect the gutter
        narrow_p = [ln for ln in prose_lines if 15.0 < (ln["bbox"][2] - ln["bbox"][0]) < th["spanning_block_width_ratio"] * page_width]
        if len(narrow_p) >= 2:
            g0, g1 = fallback_gutters[0]
            crossing = sum(1 for ln in narrow_p if ln["bbox"][0] < g0 - 8.0 and ln["bbox"][2] > g1 + 8.0)
            left_n = sum(1 for ln in narrow_p if ln["bbox"][2] <= g1 + 8.0)
            right_n = sum(1 for ln in narrow_p if ln["bbox"][0] >= g0 - 8.0)
            if crossing == 0 and left_n >= 1 and right_n >= 1:
                gutters = list(fallback_gutters)
    col_names = ["full"] if not gutters else [f"col_{i}" for i in range(len(gutters) + 1)]
    col_labels_human = {
        "full": "full",
        "col_0": "left" if len(gutters) == 1 else "col_1",
        "col_1": "right" if len(gutters) == 1 else "col_2",
        "col_2": "col_3",
    }

    # Estimate body font size on page
    f_sizes = [ln["font_size"] for ln in prose_lines if len(ln["text"]) >= 12]
    body_font_size = statistics.median(f_sizes) if f_sizes else 10.0

    # Find short horizontal footnote separator rules in bottom 28% of page
    fn_sep_ys: List[Tuple[float, float, float]] = []  # (y, x0, x1)
    for hr in h_rules:
        rw = hr[2] - hr[0]
        if hr[1] >= 0.70 * page_height and 25.0 <= rw <= 0.45 * page_width:
            fn_sep_ys.append((hr[1], hr[0], hr[2]))

    # Separate footnotes from body prose
    footnotes: List[Dict[str, Any]] = []
    body_items: List[Dict[str, Any]] = []
    for ln in prose_lines:
        col_key = _assign_line_column(ln, gutters, page_width, rules)
        y0 = ln["bbox"][1]
        is_fn = False
        if y0 >= th["footnote_zone_ratio"] * page_height:
            below_sep = any(
                y0 >= sy - 2.0 and ln["bbox"][0] >= sx0 - 15.0 and ln["bbox"][0] <= sx1 + 40.0
                for sy, sx0, sx1 in fn_sep_ys
            )
            small_font = ln["font_size"] <= 0.90 * body_font_size
            matches_fn = bool(fn_re.match(ln["text"].strip()))
            if (below_sep and (small_font or matches_fn)) or (small_font and matches_fn and y0 >= 0.80 * page_height):
                is_fn = True
        item = {
            "kind": "line",
            "line": ln,
            "bbox": ln["bbox"],
            "col_key": col_key,
            "column": col_labels_human.get(col_key, col_key),
        }
        if is_fn:
            footnotes.append(item)
        else:
            body_items.append(item)

    # Add table placeholders so tables appear in reading order
    for tb in page_tables:
        tb_col = _assign_line_column({"bbox": tb["bbox"]}, gutters, page_width, rules)
        body_items.append(
            {
                "kind": "table_anchor",
                "table_ref": tb,
                "bbox": tb["bbox"],
                "col_key": tb_col,
                "column": col_labels_human.get(tb_col, tb_col),
            }
        )

    if not gutters:
        body_items.sort(key=lambda it: (it["bbox"][1], it["bbox"][0]))
        for it in body_items:
            it["band_index"] = 0
        return body_items, footnotes, gutters

    # Band slicing by spanning ('full') items
    spanning = sorted([it for it in body_items if it["col_key"] == "full"], key=lambda it: (it["bbox"][1], it["bbox"][0]))
    col_items = [it for it in body_items if it["col_key"] != "full"]

    ordered: List[Dict[str, Any]] = []
    band_idx = 0
    prev_y_cut = -1e6
    in_spanning_band = False

    for sp in spanning:
        sp_y0 = sp["bbox"][1]
        # Multi-column band strictly above this spanning item
        band_col = [it for it in col_items if prev_y_cut <= 0.5 * (it["bbox"][1] + it["bbox"][3]) < sp_y0]
        if band_col:
            if in_spanning_band:
                band_idx += 1
                in_spanning_band = False
            for ck in col_names:
                c_list = sorted([it for it in band_col if it["col_key"] == ck], key=lambda it: (it["bbox"][1], it["bbox"][0]))
                for it in c_list:
                    it["band_index"] = band_idx
                    ordered.append(it)
            band_idx += 1

        if sp["kind"] == "table_anchor":
            if in_spanning_band:
                band_idx += 1
                in_spanning_band = False
            sp["band_index"] = band_idx
            ordered.append(sp)
            band_idx += 1
        else:
            sp["band_index"] = band_idx
            ordered.append(sp)
            in_spanning_band = True
        prev_y_cut = max(prev_y_cut, sp["bbox"][3] - 2.0)

    # Trailing multi-column band below the last spanning item
    tail_col = [it for it in col_items if 0.5 * (it["bbox"][1] + it["bbox"][3]) >= prev_y_cut]
    if tail_col:
        if in_spanning_band:
            band_idx += 1
        for ck in col_names:
            c_list = sorted([it for it in tail_col if it["col_key"] == ck], key=lambda it: (it["bbox"][1], it["bbox"][0]))
            for it in c_list:
                it["band_index"] = band_idx
                ordered.append(it)

    return ordered, footnotes, gutters


# ---------------------------------------------------------------------------
# Semantic Block Grouping, Structure, Formulas, Figures, References
# ---------------------------------------------------------------------------

def _classify_line_role(
    ln: Dict[str, Any],
    body_font_size: float,
    rules: Dict[str, Any],
    in_references: bool,
) -> Tuple[str, Dict[str, Any]]:
    """Classify a single line into heading / caption / formula / reference / prose."""
    txt = ln["text"].strip()
    pat = rules.get("patterns", {})
    fig_re = re.compile(pat.get("figure_caption", r"^((?:Fig(?:ure)?\.?)\s*\d+|图\s*\d+)\s*[:.：\-—]?\s*(.*)$"), re.I)
    tab_re = re.compile(pat.get("table_caption", r"^((?:Tab(?:le)?\.?)\s*\d+|表\s*\d+)\s*(.*)$"), re.I)
    eq_num_re = re.compile(pat.get("equation_number_trailing", r"(?:\s+|\t)([\(（](?:[A-Za-z]\.)?\d+(?:[.\-]\d+)*[\)）])\s*$"))
    num_hdg_re = re.compile(pat.get("numbered_heading", r"^(?:(\d+(?:\.\d+){0,3})\.?|([IVXLCDM]+)\.|([A-Z])\.)\s+([^\n]{2,140})$"))
    zh_hdg_re = re.compile(pat.get("chinese_heading", r"^(第[一二三四五六七八九十百]+[章节部分]|\d+(?:\.\d+){0,3}|[一二三四五六七八九十]+、)\s*([^\n]{1,120})$"))
    ref_re = re.compile(pat.get("reference_entry", r"^(?:\[(\d+)\]|(\d+)\.)\s+(.+)$"))
    canon_hdgs = set(h.lower() for h in pat.get("canonical_headings", []))

    # Figure / Table caption
    mf = fig_re.match(txt)
    if mf and len(txt) <= 500:
        return "caption_figure", {"label": mf.group(1).strip()}
    mt = tab_re.match(txt)
    if mt and len(txt) <= 500:
        return "caption_table", {"label": mt.group(1).strip()}

    # Reference entry when inside References section
    if in_references:
        mr = ref_re.match(txt)
        if mr:
            return "reference", {"marker": mr.group(1) or mr.group(2)}

    # Canonical section heading (e.g., Abstract, Introduction, References, 摘要, 引言, 参考文献)
    clean_canon = re.sub(r"[:：.\s]+$", "", txt).lower()
    if clean_canon in canon_hdgs and len(txt) <= 50:
        return "heading", {"level": 1, "number": "", "title": txt.rstrip(":：")}

    # Numbered heading (must be reasonably short, not a sentence with trailing period or math equation)
    if len(txt) <= 110 and not txt.endswith(".") and "=" not in txt:
        mnh = num_hdg_re.match(txt)
        if mnh:
            num_tok = mnh.group(1) or mnh.group(2) or mnh.group(3) or ""
            title_tok = mnh.group(4).strip()
            is_canon_sub = re.sub(r"[:：.\s]+$", "", title_tok).lower() in canon_hdgs
            if (ln["is_bold"] or ln["font_size"] >= body_font_size + 0.4 or (is_canon_sub and ln["font_size"] >= body_font_size - 0.1)):
                if not re.match(r"^(19|20)\d{2}$", num_tok) and not in_references:
                    level = min(4, num_tok.count(".") + 1) if mnh.group(1) else 1
                    return "heading", {"level": level, "number": num_tok, "title": title_tok}
        mzh = zh_hdg_re.match(txt)
        if mzh and not in_references:
            num_tok = mzh.group(1).strip()
            title_tok = mzh.group(2).strip()
            is_canon_zh = re.sub(r"[:：.\s]+$", "", title_tok).lower() in canon_hdgs
            if (ln["is_bold"] or ln["font_size"] >= body_font_size + 0.4 or (is_canon_zh and ln["font_size"] >= body_font_size - 0.1)):
                if not re.match(r"^(19|20)\d{2}$", num_tok) and len(title_tok) >= 1:
                    level = min(4, num_tok.count(".") + 1) if num_tok[0].isdigit() else 1
                    return "heading", {"level": level, "number": num_tok, "title": title_tok}

    # Display formula detection
    meq = eq_num_re.search(txt)
    math_chars = sum(1 for c in txt if c in MATH_CHAR_SET or c in "=+-*/<>^_{}[]()∑∫∂")
    non_space = max(len(re.sub(r"\s+", "", txt)), 1)
    math_density = math_chars / non_space
    if meq and (("=" in txt) or ln["has_scripts"] or ln["has_math_font"] or math_density >= 0.16):
        return "formula", {"eq_number": meq.group(1).strip()}
    first_word = txt.split()[0].lower() if txt.split() else ""
    prose_starters = {"and", "where", "with", "for", "in", "of", "the", "which", "that", "when", "if", "as", "or", "by", "from", "to", "here"}
    if (
        len(txt) <= 130
        and ("=" in txt or "≈" in txt or "≤" in txt or "≥" in txt or "→" in txt)
        and (ln["has_scripts"] or ln["has_math_font"] or math_density >= 0.28)
        and not txt.endswith(".")
        and (first_word not in prose_starters or math_density >= 0.36)
        and (not txt.endswith((",", ";")) or math_density >= 0.36)
        and len(txt.split()) <= 18
    ):
        return "formula", {"eq_number": None}

    return "prose", {}


def group_ordered_stream_into_blocks(
    pages_ordered: List[Tuple[int, str, float, float, List[Dict[str, Any]], List[Dict[str, Any]]]],
    tables_merged: List[Dict[str, Any]],
    pages_raw_by_no: Dict[int, Dict[str, Any]],
    rules: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Build structured blocks, sections, formulas, figures, footnotes, references,
    and cross-page/cross-column continuation links across the entire document.
    """
    th = rules["thresholds"]
    # Estimate global body font size
    all_prose_sizes: List[float] = []
    for _, _, _, _, ordered_items, _ in pages_ordered:
        for it in ordered_items:
            if it["kind"] == "line" and len(it["line"]["text"]) >= 25:
                all_prose_sizes.append(it["line"]["font_size"])
    body_font_size = statistics.median(all_prose_sizes) if all_prose_sizes else 10.0

    # Map (page, bbox_tuple) -> merged table_id
    table_id_lookup: Dict[Tuple[int, Tuple[float, ...]], str] = {}
    for tb in tables_merged:
        for bb_entry in tb["bboxes"]:
            table_id_lookup[(bb_entry["page"], tuple(bb_entry["bbox"]))] = tb["table_id"]

    blocks: List[Dict[str, Any]] = []
    sections: List[Dict[str, Any]] = []
    formulas: List[Dict[str, Any]] = []
    figures: List[Dict[str, Any]] = []
    footnotes_out: List[Dict[str, Any]] = []
    references_out: List[Dict[str, Any]] = []
    garbled_anomalies: List[Dict[str, Any]] = []

    current_section_id: Optional[str] = None
    in_references = False
    sec_counter = 0
    form_counter = 0
    fig_counter = 0
    fn_counter = 0
    ref_counter = 0

    for pno, printed_pn, pw, ph, ordered_items, page_footnotes in pages_ordered:
        blk_idx_on_page = 0

        # Emit separated footnotes for this page
        for fn_item in sorted(page_footnotes, key=lambda x: (x["bbox"][1], x["bbox"][0])):
            fn_counter += 1
            fn_ln = fn_item["line"]
            m_mk = re.match(r"^(\[?\d{1,2}\]?|[\*†‡§¶]|[①-⑩])\s+(.*)$", fn_ln["text"].strip())
            footnotes_out.append(
                {
                    "footnote_id": f"fn_{fn_counter:03d}",
                    "marker": m_mk.group(1) if m_mk else "",
                    "text": fn_ln["text"].strip(),
                    "page": pno,
                    "printed_page": printed_pn,
                    "bbox": fn_ln["bbox"],
                    "column": fn_item["column"],
                }
            )

        # Compute typical line gap on this page for paragraph segmentation
        line_gaps: List[float] = []
        for k in range(1, len(ordered_items)):
            a, b = ordered_items[k - 1], ordered_items[k]
            if a["kind"] == "line" and b["kind"] == "line" and a["col_key"] == b["col_key"] and a["band_index"] == b["band_index"]:
                dy = b["bbox"][1] - a["bbox"][3]
                if 0.0 <= dy <= 18.0:
                    line_gaps.append(dy)
        median_gap = statistics.median(line_gaps) if line_gaps else 3.5

        # Group consecutive lines into semantic blocks
        cur_blk: Optional[Dict[str, Any]] = None

        def flush_block():
            nonlocal cur_blk, blk_idx_on_page, sec_counter, form_counter, fig_counter, ref_counter, current_section_id, in_references
            if cur_blk is None:
                return
            blk_idx_on_page += 1
            bid = f"p{pno}_b{blk_idx_on_page:03d}"
            cur_blk["block_id"] = bid
            cur_blk["text"] = _join_lines_cleanly(cur_blk.pop("_text_lines"))
            cur_blk["raw_text"] = "\n".join(cur_blk.pop("_raw_lines"))
            cur_blk["bbox"] = _bbox_union(cur_blk.pop("_bboxes"))
            btype = cur_blk["type"]
            meta = cur_blk.pop("_meta", {})
            cur_blk.pop("_font_size", None)
            cur_blk.pop("_is_bold", None)

            # Record garbled spans into anomalies (only mark high severity for genuinely severe/formula corruption)
            g_spans = cur_blk.pop("_garbled_spans", [])
            if g_spans:
                total_g = sum(int(gs.get("garbled_count", 1)) for gs in g_spans)
                has_severe_g = any(gs.get("severe") for gs in g_spans) or total_g >= 2
                cur_blk["flags"].append("contains_garbled_glyphs")
                cur_blk["confidence"] = round(min(cur_blk["confidence"], 0.65 if has_severe_g else 0.85), 2)
                garbled_anomalies.append(
                    {
                        "code": "GARBLED_SPAN_DETECTED",
                        "severity": "high" if (btype == "formula" and has_severe_g) or (has_severe_g and total_g >= 3) else "warning",
                        "page": pno,
                        "block_id": bid,
                        "block_type": btype,
                        "bbox": cur_blk["bbox"],
                        "garbled_spans": g_spans,
                        "reason": f"Detected {len(g_spans)} span(s) ({total_g} glyph(s)) with replacement/unmapped-PUA/CID characters in {btype}.",
                        "manual_takeover_hint": "Verify original glyphs visually on the PDF page; do not guess missing symbols.",
                    }
                )

            if btype == "heading":
                sec_counter += 1
                sid = f"sec_{sec_counter:03d}"
                current_section_id = sid
                cur_blk["section_id"] = sid
                title_clean = meta.get("title") or cur_blk["text"]
                if title_clean.strip().lower() in ("references", "bibliography", "参考文献"):
                    in_references = True
                sections.append(
                    {
                        "section_id": sid,
                        "level": meta.get("level", 1),
                        "number": meta.get("number", ""),
                        "title": title_clean,
                        "page_start": pno,
                        "page_end": pno,
                        "bbox": cur_blk["bbox"],
                        "block_ids": [bid],
                    }
                )
            else:
                cur_blk["section_id"] = current_section_id
                if sections and current_section_id == sections[-1]["section_id"]:
                    sections[-1]["page_end"] = pno
                    sections[-1]["block_ids"].append(bid)

            if btype == "formula":
                form_counter += 1
                fid = f"eq_{form_counter:03d}"
                formulas.append(
                    {
                        "formula_id": fid,
                        "block_id": bid,
                        "eq_number": meta.get("eq_number"),
                        "kind": "display",
                        "page": pno,
                        "printed_page": printed_pn,
                        "bbox": cur_blk["bbox"],
                        "raw_text": cur_blk["raw_text"],
                        "reconstructed_text": cur_blk["text"],
                        "has_garbled_glyphs": bool(g_spans),
                        "garbled_details": g_spans,
                        "confidence": cur_blk["confidence"],
                    }
                )
            elif btype == "caption_figure":
                fig_counter += 1
                # Associate nearest image bbox on same page
                p_imgs = pages_raw_by_no.get(pno, {}).get("images", [])
                near_imgs = [
                    im["bbox"]
                    for im in p_imgs
                    if (im["bbox"][2] - im["bbox"][0]) >= 35.0
                    and (im["bbox"][3] - im["bbox"][1]) >= 25.0
                    and (
                        (-15.0 <= cur_blk["bbox"][1] - im["bbox"][3] <= 90.0)
                        or (-15.0 <= im["bbox"][1] - cur_blk["bbox"][3] <= 70.0)
                    )
                ]
                figures.append(
                    {
                        "figure_id": f"fig_{fig_counter:03d}",
                        "block_id": bid,
                        "label": meta.get("label", ""),
                        "caption": cur_blk["text"],
                        "page": pno,
                        "printed_page": printed_pn,
                        "caption_bbox": cur_blk["bbox"],
                        "image_bboxes": near_imgs,
                        "confidence": cur_blk["confidence"],
                    }
                )
            elif btype == "reference":
                ref_counter += 1
                references_out.append(
                    {
                        "ref_id": f"ref_{ref_counter:03d}",
                        "block_id": bid,
                        "marker": meta.get("marker", str(ref_counter)),
                        "text": cur_blk["text"],
                        "page": pno,
                        "printed_page": printed_pn,
                        "bbox": cur_blk["bbox"],
                    }
                )

            blocks.append(cur_blk)
            cur_blk = None

        col_left_margins: Dict[str, float] = {}
        for it in ordered_items:
            if it["kind"] == "line":
                ck = it["col_key"]
                x0 = it["bbox"][0]
                if ck not in col_left_margins or x0 < col_left_margins[ck]:
                    col_left_margins[ck] = x0

        for it in ordered_items:
            if it["kind"] == "table_anchor":
                flush_block()
                tb_ref = it["table_ref"]
                tid = table_id_lookup.get((pno, tuple(tb_ref["bbox"])), "tbl_unknown")
                blk_idx_on_page += 1
                bid = f"p{pno}_b{blk_idx_on_page:03d}"
                blocks.append(
                    {
                        "block_id": bid,
                        "type": "table_anchor",
                        "table_id": tid,
                        "page": pno,
                        "printed_page": printed_pn,
                        "bbox": tb_ref["bbox"],
                        "column": it["column"],
                        "band_index": it["band_index"],
                        "section_id": current_section_id,
                        "text": tb_ref.get("caption") or f"[{tid}]",
                        "raw_text": tb_ref.get("caption") or f"[{tid}]",
                        "continued_from_block_id": None,
                        "continued_to_block_id": None,
                        "extraction_method": tb_ref.get("extraction_method", "table"),
                        "confidence": tb_ref.get("confidence", 0.9),
                        "flags": [],
                    }
                )
                continue

            ln = it["line"]
            pending_in_refs = bool(
                cur_blk
                and cur_blk["type"] == "heading"
                and (cur_blk["_meta"].get("title") or "").strip().lower() in ("references", "bibliography", "参考文献")
            )
            role, meta = _classify_line_role(ln, body_font_size, rules, in_references or pending_in_refs)
            btype = "paragraph" if role == "prose" else role

            # Check if this line continues cur_blk
            can_merge = False
            if cur_blk is not None:
                same_col_band = cur_blk["column"] == it["column"] and cur_blk["band_index"] == it["band_index"]
                prev_box = cur_blk["_bboxes"][-1]
                dy = ln["bbox"][1] - prev_box[3]
                large_gap = dy > max(median_gap * th["paragraph_gap_multiplier"], 0.65 * body_font_size, 7.0)
                col_margin = col_left_margins.get(it["col_key"], ln["bbox"][0])
                indented = (ln["bbox"][0] - col_margin) > max(0.75 * body_font_size, 8.0)
                prev_text = cur_blk["_text_lines"][-1].strip()
                prev_ended = bool(prev_text and prev_text[-1] in ".!?。！？：:")

                if same_col_band and not large_gap:
                    if cur_blk["type"] == "paragraph" and btype == "paragraph":
                        if not (indented and prev_ended) and abs(ln["font_size"] - cur_blk["_font_size"]) <= 1.2:
                            can_merge = True
                    elif cur_blk["type"] == "reference" and btype == "paragraph":
                        # Wrapped continuation line of a reference entry
                        can_merge = True
                    elif cur_blk["type"] in ("caption_figure", "caption_table") and btype == "paragraph":
                        if dy <= max(median_gap * 1.35, 5.5) and abs(ln["font_size"] - cur_blk["_font_size"]) <= 0.8:
                            can_merge = True
                    elif cur_blk["type"] == "heading" and btype == "paragraph":
                        # Wrapped 2-line title/heading of same large font size
                        if abs(ln["font_size"] - cur_blk["_font_size"]) <= 0.5 and ln["is_bold"] == cur_blk["_is_bold"] and len(cur_blk["_text_lines"]) == 1:
                            can_merge = True

            if can_merge and cur_blk is not None:
                cur_blk["_text_lines"].append(ln["text"])
                cur_blk["_raw_lines"].append(ln["raw_text"])
                cur_blk["_bboxes"].append(ln["bbox"])
                cur_blk["_garbled_spans"].extend(ln.get("garbled_spans", []))
            else:
                flush_block()
                ocr_conf = ln.get("ocr_confidence")
                conf = round(ocr_conf / 100.0, 2) if isinstance(ocr_conf, (int, float)) else 0.95
                cur_blk = {
                    "block_id": "",
                    "type": btype,
                    "page": pno,
                    "printed_page": printed_pn,
                    "bbox": ln["bbox"],
                    "column": it["column"],
                    "band_index": it["band_index"],
                    "section_id": current_section_id,
                    "text": "",
                    "raw_text": "",
                    "continued_from_block_id": None,
                    "continued_to_block_id": None,
                    "extraction_method": ln.get("extraction_method", "unknown"),
                    "confidence": conf,
                    "flags": ["ocr_extracted"] if ln.get("extraction_method") == "tesseract_tsv" else [],
                    "_text_lines": [ln["text"]],
                    "_raw_lines": [ln["raw_text"]],
                    "_bboxes": [ln["bbox"]],
                    "_font_size": ln["font_size"],
                    "_is_bold": ln["is_bold"],
                    "_garbled_spans": list(ln.get("garbled_spans", [])),
                    "_meta": meta,
                }
        flush_block()

    # Post-pass 1: Identify Title, Authors/Affiliations, and Abstract on Page 1
    metadata = _identify_front_matter(blocks, pages_raw_by_no, body_font_size)

    # Post-pass 2: Link cross-column and cross-page paragraph continuations
    _link_paragraph_continuations(blocks)

    return {
        "metadata": metadata,
        "sections": sections,
        "blocks": blocks,
        "formulas": formulas,
        "figures": figures,
        "footnotes": footnotes_out,
        "references": references_out,
        "garbled_anomalies": garbled_anomalies,
    }


def _join_lines_cleanly(lines: List[str]) -> str:
    """Join wrapped lines inside a paragraph, cleanly de-hyphenating split English words."""
    if not lines:
        return ""
    out = lines[0].strip()
    for nxt in lines[1:]:
        s = nxt.strip()
        if not s:
            continue
        if out.endswith("-") and len(out) >= 2 and out[-2].isalpha() and s[0].islower():
            out = out[:-1] + s
        elif out and _is_cjk_char(out[-1]) and _is_cjk_char(s[0]):
            out = out + s
        else:
            out = out + " " + s
    return out


def _identify_front_matter(
    blocks: List[Dict[str, Any]], pages_raw_by_no: Dict[int, Dict[str, Any]], body_font_size: float
) -> Dict[str, Any]:
    """Identify Title, Authors & Affiliations, Abstract, and Keywords on Page 1."""
    p1_blocks = [b for b in blocks if b["page"] == 1]
    p1_h = pages_raw_by_no.get(1, {}).get("height", 792.0)

    title_blk: Optional[Dict[str, Any]] = None
    best_score = -1.0
    for b in p1_blocks:
        if b["type"] in ("table_anchor", "caption_figure", "caption_table", "formula"):
            continue
        if b["bbox"][1] > 0.42 * p1_h:
            continue
        # Estimate font size from bbox height per line
        n_lines = max(b["raw_text"].count("\n") + 1, 1)
        est_size = (b["bbox"][3] - b["bbox"][1]) / n_lines
        if est_size >= body_font_size * 1.15 and 8 <= len(b["text"]) <= 260:
            score = est_size * (1.2 if b["column"] == "full" else 1.0)
            if score > best_score:
                best_score = score
                title_blk = b

    if title_blk:
        title_blk["type"] = "title"

    authors: List[Dict[str, Any]] = []
    abstract_parts: List[Dict[str, Any]] = []
    keywords_text = ""

    title_idx = p1_blocks.index(title_blk) if title_blk in p1_blocks else -1
    in_abstract = False
    for idx, b in enumerate(p1_blocks):
        if idx <= title_idx:
            continue
        t = b["text"].strip()
        tl = t.lower()
        if b["type"] == "heading" and tl.rstrip(":：") in ("abstract", "摘要"):
            in_abstract = True
            continue
        if re.match(r"^(?:abstract\s*[:—\-\.]|摘要\s*[:：])", t, re.I):
            b["type"] = "abstract"
            abstract_parts.append({"block_id": b["block_id"], "page": b["page"], "bbox": b["bbox"], "text": t})
            in_abstract = False
            continue
        if re.match(r"^(?:keywords?|index terms|关键词)\s*[:：—\-]", t, re.I):
            keywords_text = t
            in_abstract = False
            continue
        if b["type"] == "heading":
            in_abstract = False
            break
        if in_abstract and b["type"] == "paragraph":
            b["type"] = "abstract"
            abstract_parts.append({"block_id": b["block_id"], "page": b["page"], "bbox": b["bbox"], "text": t})
            continue
        if title_idx >= 0 and not abstract_parts and b["type"] == "paragraph" and b["bbox"][1] <= 0.45 * p1_h and len(t) <= 320:
            b["type"] = "author_affiliation"
            authors.append({"block_id": b["block_id"], "page": b["page"], "bbox": b["bbox"], "text": t})

    return {
        "title": {
            "text": title_blk["text"],
            "block_id": title_blk["block_id"],
            "page": title_blk["page"],
            "bbox": title_blk["bbox"],
        }
        if title_blk
        else None,
        "authors_and_affiliations": authors,
        "abstract": {
            "text": "\n".join(p["text"] for p in abstract_parts),
            "block_ids": [p["block_id"] for p in abstract_parts],
            "pages": sorted({p["page"] for p in abstract_parts}),
        }
        if abstract_parts
        else None,
        "keywords": keywords_text or None,
    }


def _link_paragraph_continuations(blocks: List[Dict[str, Any]]) -> None:
    """Link prose paragraphs broken across column or page boundaries."""
    prose_indices = [i for i, b in enumerate(blocks) if b["type"] == "paragraph"]
    for pos in range(len(prose_indices) - 1):
        i_a = prose_indices[pos]
        i_b = prose_indices[pos + 1]
        a, b = blocks[i_a], blocks[i_b]
        # Must cross a column or page boundary
        if a["page"] == b["page"] and a["column"] == b["column"]:
            continue
        if b["page"] > a["page"] + 1:
            continue
        # Ensure no section heading occurred between them
        if any(blocks[k]["type"] == "heading" for k in range(i_a + 1, i_b)):
            continue
        ta = a["text"].strip()
        tb = b["text"].strip()
        if not ta or not tb:
            continue
        ends_hyphen = ta.endswith("-") and len(ta) >= 2 and ta[-2].isalpha() and tb[0].islower()
        no_terminal_punct = ta[-1] not in ".!?。！？；;:" and (tb[0].islower() or _is_cjk_char(tb[0]))
        if ends_hyphen or no_terminal_punct:
            a["continued_to_block_id"] = b["block_id"]
            b["continued_from_block_id"] = a["block_id"]
            if ends_hyphen:
                a["flags"].append("hyphen_continues_next_block")
                b["flags"].append("hyphen_continued_from_prev_block")


# ---------------------------------------------------------------------------
# Markdown & Provenance Rendering
# ---------------------------------------------------------------------------

def render_document_markdown(doc_obj: Dict[str, Any]) -> str:
    """Render clean, structured Markdown with inline HTML-comment provenance tags."""
    out: List[str] = []
    src = doc_obj["source"]
    out.append(f"<!-- Parsed from: {src['filename']} | pages: {src['page_count']} | backend: {src['backend_used']} | status: {doc_obj['status']} -->")
    out.append("")

    tables_by_id = {t["table_id"]: t for t in doc_obj["tables"]}
    rendered_tables: Set[str] = set()
    blocks_by_id = {b["block_id"]: b for b in doc_obj["blocks"]}
    skip_stitched: Set[str] = set()

    for blk in doc_obj["blocks"]:
        bid = blk["block_id"]
        if bid in skip_stitched:
            continue
        prov = f"<!-- [p.{blk['page']} (printed:{blk['printed_page']}) | col:{blk['column']} | blk:{bid} | bbox:{blk['bbox']}] -->"
        btype = blk["type"]

        if btype == "title":
            out.append(prov)
            out.append(f"# {blk['text']}")
            out.append("")
        elif btype == "author_affiliation":
            out.append(prov)
            out.append(f"*{blk['text']}*")
            out.append("")
        elif btype == "heading":
            # Look up section level
            lvl = 2
            for s in doc_obj["sections"]:
                if s["section_id"] == blk.get("section_id"):
                    lvl = min(4, max(2, int(s.get("level", 1)) + 1))
                    break
            out.append(prov)
            out.append(f"{'#' * lvl} {blk['text']}")
            out.append("")
        elif btype == "abstract":
            out.append(prov)
            out.append(f"> **Abstract**: {blk['text']}")
            out.append("")
        elif btype == "formula":
            out.append(prov)
            out.append(f"$$\n{blk['text']}\n$$")
            out.append("")
        elif btype == "table_anchor":
            tid = blk.get("table_id")
            if tid and tid in tables_by_id and tid not in rendered_tables:
                tb = tables_by_id[tid]
                rendered_tables.add(tid)
                out.append(f"<!-- [table:{tid} | pages:{tb['pages']} | merged:{tb['is_continuation_merged']} | method:{tb['extraction_method']}] -->")
                if tb.get("caption"):
                    out.append(f"**{tb['caption']}**")
                    out.append("")
                out.append(tb["markdown"])
                out.append("")
        elif btype in ("caption_figure", "caption_table"):
            out.append(prov)
            out.append(f"**{blk['text']}**")
            out.append("")
        elif btype == "reference":
            out.append(prov)
            out.append(f"- {blk['text']}")
        else:
            # Stitch cross-column/cross-page continuation cleanly in Markdown while citing all blocks
            chain_ids = [bid]
            stitched_text = blk["text"]
            cur = blk
            while cur.get("continued_to_block_id") and cur["continued_to_block_id"] in blocks_by_id:
                nxt = blocks_by_id[cur["continued_to_block_id"]]
                if nxt["block_id"] in chain_ids:
                    break
                chain_ids.append(nxt["block_id"])
                skip_stitched.add(nxt["block_id"])
                if stitched_text.endswith("-") and len(stitched_text) >= 2 and stitched_text[-2].isalpha() and nxt["text"] and nxt["text"][0].islower():
                    stitched_text = stitched_text[:-1] + nxt["text"]
                elif stitched_text and _is_cjk_char(stitched_text[-1]) and nxt["text"] and _is_cjk_char(nxt["text"][0]):
                    stitched_text = stitched_text + nxt["text"]
                else:
                    stitched_text = stitched_text + " " + nxt["text"]
                cur = nxt
            if len(chain_ids) > 1:
                out.append(f"<!-- [stitched_blocks:{','.join(chain_ids)} | p.{blk['page']}..p.{cur['page']}] -->")
            else:
                out.append(prov)
            out.append(stitched_text)
            out.append("")

    if doc_obj["footnotes"]:
        out.append("---")
        out.append("## Extracted Footnotes")
        for fn in doc_obj["footnotes"]:
            out.append(f"- **[p.{fn['page']} | {fn['footnote_id']}]** {fn['text']}")
        out.append("")

    if doc_obj["anomalies_and_uncertainties"]:
        out.append("---")
        out.append("## Anomalies, Uncertainties & Manual Takeover Points")
        for an in doc_obj["anomalies_and_uncertainties"]:
            out.append(
                f"- **[{an.get('code')}]** (severity: {an.get('severity')}, page: {an.get('page', an.get('pages'))}): "
                f"{an.get('reason', an.get('message', ''))} — *Takeover*: {an.get('manual_takeover_hint', 'Inspect source PDF.')}"
            )
        out.append("")

    return "\n".join(out)


def build_provenance_index(doc_obj: Dict[str, Any]) -> Dict[str, Any]:
    """Compact block/table/formula/figure provenance lookup for fast citation verification."""
    return {
        "schema_version": "1.0.0",
        "source_file": doc_obj["source"]["filename"],
        "source_sha256_short": doc_obj["source"]["sha256_short"],
        "blocks": {
            b["block_id"]: {
                "type": b["type"],
                "page": b["page"],
                "printed_page": b["printed_page"],
                "bbox": b["bbox"],
                "column": b["column"],
                "section_id": b["section_id"],
                "confidence": b["confidence"],
                "snippet": b["text"][:100],
            }
            for b in doc_obj["blocks"]
        },
        "tables": {
            t["table_id"]: {
                "label": t["label"],
                "pages": t["pages"],
                "bboxes": t["bboxes"],
                "is_continuation_merged": t["is_continuation_merged"],
                "row_count": t["row_count"],
                "col_count": t["col_count"],
            }
            for t in doc_obj["tables"]
        },
        "formulas": {
            f["formula_id"]: {
                "eq_number": f["eq_number"],
                "page": f["page"],
                "bbox": f["bbox"],
                "has_garbled_glyphs": f["has_garbled_glyphs"],
            }
            for f in doc_obj["formulas"]
        },
        "figures": {
            fg["figure_id"]: {
                "label": fg["label"],
                "page": fg["page"],
                "caption_bbox": fg["caption_bbox"],
                "image_bboxes": fg["image_bboxes"],
            }
            for fg in doc_obj["figures"]
        },
    }


def parse_pdf(
    pdf_path: str,
    out_dir: str,
    pages_spec: Optional[str] = None,
    ocr_mode: str = "auto",
    ocr_lang: str = "eng+chi_sim",
    render_anomalies: bool = False,
    rules_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Run the full PDF parsing pipeline and write all structured outputs to out_dir."""
    rules = load_rules(rules_path)
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    path = Path(pdf_path)

    triage = triage_pdf(pdf_path, rules=rules)
    (out_path / "triage.json").write_text(json.dumps(triage, ensure_ascii=False, indent=2), encoding="utf-8")

    # Handle immediate fatal blocks (missing file, invalid PDF, password-locked encrypted PDF)
    if not triage["recommended_pipeline_flags"]["can_proceed"]:
        status = "refused" if triage["encryption"]["status"] == "encrypted_locked" else "unverifiable"
        doc_obj = {
            "schema_version": "2.0.0",
            "source": {
                "path": str(path),
                "filename": path.name,
                "sha256_short": triage["file"].get("sha256_short"),
                "page_count": triage["page_count"],
                "pages_parsed": [],
                "backend_used": triage["selected_backend"],
                "ocr_backend_used": None,
            },
            "status": status,
            "status_reason": "; ".join(a.get("message", a.get("code", "")) for a in triage["anomalies"]),
            "metadata": {},
            "headers_footers": [],
            "sections": [],
            "blocks": [],
            "tables": [],
            "formulas": [],
            "figures": [],
            "footnotes": [],
            "references": [],
            "anomalies_and_uncertainties": triage["anomalies"],
            "quality_metrics": {"total_blocks": 0, "provenance_coverage": 0.0, "qa_overall": "pass"},
        }
        qa_rep = audit_parsed_document(doc_obj)
        doc_obj["quality_metrics"]["qa_overall"] = qa_rep["overall"]
        (out_path / "parsed_document.json").write_text(json.dumps(doc_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        (out_path / "document.md").write_text(render_document_markdown(doc_obj), encoding="utf-8")
        (out_path / "provenance_index.json").write_text(json.dumps(build_provenance_index(doc_obj), ensure_ascii=False, indent=2), encoding="utf-8")
        (out_path / "qa_report.json").write_text(json.dumps(qa_rep, ensure_ascii=False, indent=2), encoding="utf-8")
        return doc_obj

    backends = triage["available_backends"]
    backend = triage["selected_backend"]
    page_nums = parse_page_spec(pages_spec, triage["page_count"])

    if backend == "pymupdf":
        pages_raw = _extract_pages_pymupdf(path, page_nums, rules)
    elif backend == "pdfplumber":
        pages_raw = _extract_pages_pdfplumber(path, page_nums, rules)
    elif backend in ("pypdf", "PyPDF2"):
        pages_raw = _extract_pages_pypdf(path, page_nums, rules, mod_name=backend)
    elif backend == "pdftotext":
        pages_raw = _extract_pages_pdftotext(path, page_nums, rules, backends["pdftotext"])
    else:
        pages_raw = _extract_pages_stdlib(path, page_nums, rules)

    # OCR fallback for scanned pages
    th = rules["thresholds"]
    ocr_used = False
    ocr_pages: List[int] = []
    unreadable_scanned_pages: List[int] = []
    anomalies_all: List[Dict[str, Any]] = []

    if triage["page_labels"]["has_mismatch"]:
        anomalies_all.append(
            {
                "code": "PAGE_NUMBER_MISMATCH",
                "severity": "info",
                "pages": [d["physical_page"] for d in triage["page_labels"]["details"]],
                "reason": "Physical PDF page index differs from printed/logical page labels.",
                "manual_takeover_hint": "Always cite both physical page and printed page label.",
            }
        )

    for pd in pages_raw:
        pno = pd["page"]
        if pd.get("corrupt_error"):
            anomalies_all.append(
                {
                    "code": "CORRUPT_PAGE",
                    "severity": "high",
                    "page": pno,
                    "bbox": [0.0, 0.0, pd["width"], pd["height"]],
                    "reason": f"Page {pno} raised an extraction error: {pd['corrupt_error']}",
                    "manual_takeover_hint": "Inspect failed page separately; remaining pages were parsed cleanly.",
                }
            )
            continue
        char_count = sum(len(re.sub(r"\s+", "", ln["text"])) for ln in pd["lines"])
        has_img = len(pd.get("images", [])) > 0
        need_ocr = (ocr_mode == "always") or (
            ocr_mode == "auto" and char_count < th["scanned_min_chars_per_page"] and (has_img or char_count == 0)
        )
        if need_ocr:
            ocr_lines, mean_conf, err = _ocr_page_with_tesseract(
                path, pno, pd["width"], pd["height"], backends, ocr_lang, rules, out_path
            )
            if ocr_lines:
                pd["lines"] = ocr_lines
                ocr_used = True
                ocr_pages.append(pno)
                if mean_conf < th["ocr_low_confidence_threshold"]:
                    anomalies_all.append(
                        {
                            "code": "LOW_OCR_CONFIDENCE",
                            "severity": "warning",
                            "page": pno,
                            "mean_confidence": mean_conf,
                            "reason": f"OCR mean confidence on page {pno} is {mean_conf}% (< {th['ocr_low_confidence_threshold']}%).",
                            "manual_takeover_hint": "Proofread OCR text on this page against the scanned image.",
                        }
                    )
            else:
                if char_count < th["scanned_min_chars_per_page"]:
                    unreadable_scanned_pages.append(pno)
                    anomalies_all.append(
                        {
                            "code": "SCANNED_NO_TEXT_LAYER",
                            "severity": "high",
                            "page": pno,
                            "bbox": [0.0, 0.0, pd["width"], pd["height"]],
                            "reason": f"Page {pno} has only {char_count} extractable chars and OCR fallback failed/unavailable ({err}).",
                            "manual_takeover_hint": "Run OCR with tesseract or inspect rendered page image manually; do not fabricate text.",
                        }
                    )

    # Isolate running headers & footers across pages
    headers_footers, printed_page_map = isolate_headers_footers(pages_raw, rules)

    # Extract tables per page & merge cross-page continuations
    all_page_tables: List[Dict[str, Any]] = []
    tables_by_page: Dict[int, List[Dict[str, Any]]] = {}
    consumed_by_page: Dict[int, Set[int]] = {}
    page_heights = {pd["page"]: pd["height"] for pd in pages_raw}
    pages_raw_by_no = {pd["page"]: pd for pd in pages_raw}

    for pd in pages_raw:
        p_tabs, p_anoms, consumed = extract_page_tables(pd, rules)
        all_page_tables.extend(p_tabs)
        tables_by_page[pd["page"]] = p_tabs
        consumed_by_page[pd["page"]] = consumed
        anomalies_all.extend(p_anoms)

    tables_merged = merge_continuation_tables(all_page_tables, page_heights, rules)

    # Pre-scan pages to determine dominant document-level column gutters (for sparse pages)
    dominant_gutters: Optional[List[Tuple[float, float]]] = None
    gutter_candidates: List[List[Tuple[float, float]]] = []
    for pd in pages_raw:
        consumed = consumed_by_page.get(pd["page"], set())
        prose_lines = [ln for idx, ln in enumerate(pd["lines"]) if idx not in consumed]
        g = detect_column_gutters(prose_lines, pd["width"], rules)
        if g:
            gutter_candidates.append(g)
    if gutter_candidates:
        # Pick the most common gutter count and median coordinates
        target_len = max({len(g) for g in gutter_candidates}, key=lambda k: sum(1 for g in gutter_candidates if len(g) == k))
        matching = [g for g in gutter_candidates if len(g) == target_len]
        dominant_gutters = [
            (
                round(statistics.median(g[i][0] for g in matching), 2),
                round(statistics.median(g[i][1] for g in matching), 2),
            )
            for i in range(target_len)
        ]

    # Band-aware multi-column reading order per page
    pages_ordered = []
    columns_detected: Dict[int, int] = {}
    for pd in pages_raw:
        pno = pd["page"]
        consumed = consumed_by_page.get(pno, set())
        prose_lines = [ln for idx, ln in enumerate(pd["lines"]) if idx not in consumed]
        ordered_items, page_footnotes, gutters = order_page_items_band_aware(
            prose_lines,
            tables_by_page.get(pno, []),
            pd.get("h_rules", []),
            pd["width"],
            pd["height"],
            rules,
            fallback_gutters=dominant_gutters,
        )
        columns_detected[pno] = len(gutters) + 1
        pages_ordered.append((pno, printed_page_map.get(pno, str(pno)), pd["width"], pd["height"], ordered_items, page_footnotes))

    # Build semantic blocks, hierarchy, formulas, figures, references
    structured = group_ordered_stream_into_blocks(pages_ordered, tables_merged, pages_raw_by_no, rules)
    anomalies_all.extend(structured["garbled_anomalies"])

    # Optional visual anomaly rendering (ONLY inside work/out_dir when requested)
    if render_anomalies and backends.get("pymupdf") and anomalies_all:
        pymupdf = import_pymupdf()
        anom_dir = out_path / "anomaly_previews"
        anom_dir.mkdir(parents=True, exist_ok=True)
        doc = pymupdf.open(str(path))
        try:
            if doc.is_encrypted:
                doc.authenticate("")
            rendered_pages: Set[int] = set()
            for an in anomalies_all:
                p = an.get("page")
                if isinstance(p, int) and 1 <= p <= len(doc) and p not in rendered_pages:
                    pix = doc[p - 1].get_pixmap(dpi=150)
                    img_file = anom_dir / f"anomaly_page_{p:04d}.png"
                    pix.save(str(img_file))
                    an["preview_image"] = str(img_file)
                    rendered_pages.add(p)
        finally:
            doc.close()

    # Determine honest overall status
    n_total = max(len(pages_raw), 1)
    high_sev = [a for a in anomalies_all if a.get("severity") in ("high", "critical")]
    if len(unreadable_scanned_pages) == n_total:
        status = "unverifiable"
        status_reason = "All selected pages are scanned/image-only and no OCR backend succeeded."
    elif unreadable_scanned_pages or high_sev:
        status = "partial"
        codes = sorted({a["code"] for a in high_sev})
        status_reason = f"Parsed with unresolved high-severity anomalies: {', '.join(codes)}."
    else:
        status = "completed"
        status_reason = "All selected pages parsed with deterministic provenance."

    # Compute quality metrics
    blks = structured["blocks"]
    prov_ok = sum(1 for b in blks if b.get("page", 0) >= 1 and isinstance(b.get("bbox"), list) and len(b["bbox"]) == 4)
    stitched_links = sum(1 for b in blks if b.get("continued_to_block_id"))
    merged_cont_tables = sum(1 for t in tables_merged if t.get("is_continuation_merged"))

    doc_obj: Dict[str, Any] = {
        "schema_version": "2.0.0",
        "source": {
            "path": str(path),
            "filename": path.name,
            "sha256_short": triage["file"].get("sha256_short"),
            "page_count": triage["page_count"],
            "pages_parsed": page_nums,
            "backend_used": backend,
            "ocr_backend_used": "tesseract_tsv" if ocr_used else None,
            "pdf_metadata": triage.get("pdf_metadata", {}),
        },
        "status": status,
        "status_reason": status_reason,
        "metadata": structured["metadata"],
        "headers_footers": headers_footers,
        "sections": structured["sections"],
        "blocks": blks,
        "tables": tables_merged,
        "formulas": structured["formulas"],
        "figures": structured["figures"],
        "footnotes": structured["footnotes"],
        "references": structured["references"],
        "anomalies_and_uncertainties": anomalies_all,
        "quality_metrics": {
            "pages_parsed_count": len(pages_raw),
            "columns_detected_by_page": columns_detected,
            "total_blocks": len(blks),
            "headers_footers_isolated": len(headers_footers),
            "sections_count": len(structured["sections"]),
            "tables_count": len(tables_merged),
            "cross_page_tables_merged": merged_cont_tables,
            "formulas_count": len(structured["formulas"]),
            "figures_count": len(structured["figures"]),
            "footnotes_count": len(structured["footnotes"]),
            "references_count": len(structured["references"]),
            "continuation_links_count": stitched_links,
            "ocr_pages": ocr_pages,
            "unreadable_scanned_pages": unreadable_scanned_pages,
            "anomalies_count": len(anomalies_all),
            "provenance_coverage": round(prov_ok / max(len(blks), 1), 4),
        },
    }

    qa_report = audit_parsed_document(doc_obj)
    doc_obj["quality_metrics"]["qa_overall"] = qa_report["overall"]

    (out_path / "parsed_document.json").write_text(json.dumps(doc_obj, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_path / "document.md").write_text(render_document_markdown(doc_obj), encoding="utf-8")
    (out_path / "provenance_index.json").write_text(json.dumps(build_provenance_index(doc_obj), ensure_ascii=False, indent=2), encoding="utf-8")
    (out_path / "qa_report.json").write_text(json.dumps(qa_report, ensure_ascii=False, indent=2), encoding="utf-8")
    return doc_obj


def main() -> int:
    parser = argparse.ArgumentParser(description="End-to-end research PDF parsing pipeline.")
    parser.add_argument("pdf_path", help="Path to input PDF")
    parser.add_argument("--out-dir", required=True, help="Output directory for parsed_document.json, document.md, provenance_index.json")
    parser.add_argument("--pages", default=None, help="1-indexed page selection, e.g. '1-5,8'")
    parser.add_argument("--ocr", choices=["auto", "always", "never"], default="auto", help="OCR policy for scanned pages")
    parser.add_argument("--ocr-lang", default="eng+chi_sim", help="Tesseract language specification")
    parser.add_argument("--render-anomalies", action="store_true", help="Render PNG previews of anomalous pages inside out-dir")
    parser.add_argument("--rules", default=None, help="Optional path to symbol_and_layout_rules.json")
    args = parser.parse_args()

    doc_obj = parse_pdf(
        pdf_path=args.pdf_path,
        out_dir=args.out_dir,
        pages_spec=args.pages,
        ocr_mode=args.ocr,
        ocr_lang=args.ocr_lang,
        render_anomalies=args.render_anomalies,
        rules_path=args.rules,
    )
    qm = doc_obj["quality_metrics"]
    print(
        f"[pdf_parse_pipeline] status={doc_obj['status']} | qa={qm.get('qa_overall', 'unknown')} "
        f"| backend={doc_obj['source']['backend_used']} "
        f"| blocks={qm.get('total_blocks', 0)} | tables={qm.get('tables_count', 0)} "
        f"(merged={qm.get('cross_page_tables_merged', 0)}) | formulas={qm.get('formulas_count', 0)} "
        f"| anomalies={qm.get('anomalies_count', 0)} | out={args.out_dir}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
