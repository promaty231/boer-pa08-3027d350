# Output Schema & Harbor Runtime Contract Reference

This document specifies the exact JSON contracts produced by the Research PDF Parsing Skill (`research-pdf-parser`) and the rules for packaging `/app/output/result.json` under the Harbor runtime.

## 1. Pipeline Artifacts (Written to `/app/work/parsed/` or `--out-dir`)

| File | Purpose | Typical Consumer |
|---|---|---|
| `triage.json` | Pre-flight diagnostics: backend detection, encryption status, page count, physical vs printed page labels, per-page text density, scan/garbled flags. | Agent Step 1 (routing & risk gating) |
| `parsed_document.json` | Complete structured representation: `metadata`, `headers_footers`, `sections`, ordered `blocks`, `tables` (cells + Markdown + HTML), `formulas`, `figures`, `footnotes`, `references`, `anomalies_and_uncertainties`, `quality_metrics`. | Agent Step 2–3 & downstream scripts |
| `document.md` | Clean reading-order Markdown with inline HTML-comment provenance tags `<!-- [p.N (printed:M) \| col:left \| blk:pN_b00K \| bbox:[x0,y0,x1,y1]] -->` and cross-column/cross-page stitched paragraphs. | Agent fast reading & QA |
| `provenance_index.json` | Compact ID-to-location lookup (`block_id`, `table_id`, `formula_id`, `figure_id` -> `page`, `printed_page`, `bbox`, `column`, `snippet`). | Token-efficient citation verification |
| `qa_report.json` | 8-gate deterministic quality audit written automatically by `pdf_parse_pipeline.py` (or standalone via `scripts/validate_and_package.py audit`). | Agent Step 1–2 self-check |
| `/app/output/parsed_document.md` | Judge-friendly standalone Markdown report (provenance summary + section tree + tables + display formulas + reading-order full text) generated via `--export-md`. | Final deliverable / human & LLM review |

## 2. Core Element Schemas in `parsed_document.json`

### 2.1 Ordered Reading Block (`blocks[]`)
```json
{
  "block_id": "p1_b008",
  "type": "paragraph | title | author_affiliation | abstract | heading | formula | table_anchor | caption_figure | caption_table | reference",
  "page": 1,
  "printed_page": "142",
  "bbox": [45.0, 323.79, 268.35, 392.84],
  "column": "full | left | right | col_1 | col_2 | col_3",
  "band_index": 4,
  "section_id": "sec_003",
  "text": "Normalized, line-joined, script-reconstructed text.",
  "raw_text": "Verbatim line-broken raw extracted text before normalization.",
  "continued_from_block_id": null,
  "continued_to_block_id": "p1_b010",
  "extraction_method": "pymupdf_spans | pdfplumber_words | pypdf_text | pdftotext_bbox | tesseract_tsv | stdlib_raw",
  "confidence": 0.95,
  "flags": ["hyphen_continues_next_block"]
}
```

### 2.2 Structured Table (`tables[]`)
```json
{
  "table_id": "tbl_001",
  "logical_table_key": "1",
  "label": "Table 1",
  "caption": "Table 1: Benchmark performance across multi-column datasets.",
  "pages": [2],
  "bboxes": [{"page": 2, "bbox": [54.0, 181.0, 541.0, 297.0]}],
  "is_continuation_merged": false,
  "header_rows": 2,
  "row_count": 5,
  "col_count": 5,
  "cells": [
    {"row": 0, "col": 0, "rowspan": 2, "colspan": 1, "text": "Model", "is_header": true, "page": 2},
    {"row": 0, "col": 1, "rowspan": 1, "colspan": 2, "text": "English Benchmark", "is_header": true, "page": 2}
  ],
  "markdown": "| Model | English Benchmark / F1 (%) | ...",
  "html": "<table>\n  <thead>...</thead>\n  <tbody>...</tbody>\n</table>",
  "extraction_method": "geometric_ruled_or_booktabs",
  "confidence": 0.93,
  "anomalies": []
}
```

### 2.3 Display Formula (`formulas[]`)
```json
{
  "formula_id": "eq_001",
  "block_id": "p1_b009",
  "eq_number": "(1)",
  "kind": "display",
  "page": 1,
  "printed_page": "142",
  "bbox": [60.0, 419.75, 266.61, 441.49],
  "raw_text": "Etot = m c 2 + α i x i (1)",
  "reconstructed_text": "E_{tot} = m c^{2} + α_{i} x_{i} (1)",
  "has_garbled_glyphs": false,
  "garbled_details": [],
  "confidence": 0.95
}
```

### 2.4 Anomaly & Uncertainty Entry (`anomalies_and_uncertainties[]`)
```json
{
  "code": "ENCRYPTED_PDF | SCANNED_NO_TEXT_LAYER | IMAGE_TABLE_DETECTED | GARBLED_SPAN_DETECTED | GARBLED_FONT_ENCODING | LOW_OCR_CONFIDENCE | PAGE_NUMBER_MISMATCH | CORRUPT_PAGE",
  "severity": "info | warning | high | critical",
  "page": 4,
  "bbox": [55.0, 145.0, 485.0, 290.0],
  "reason": "Human-readable root cause grounded in observed file evidence.",
  "manual_takeover_hint": "Concrete next step for human reviewer or visual verification."
}
```

## 3. Harbor `/app/output/result.json` Packaging Rules

1. **Always inspect `/input/case.json` and `/input/task.md` first.**
2. **Preserve `case_id`** verbatim from `/input/case.json`.
3. **Include every field required by `output_contract`** in `/input/case.json` (auto-completed and verified by `scripts/validate_and_package.py package`; any key listed in `needs_task_review_fields` should be filled explicitly in `draft_result.json`).
4. **Honest `status` enum** (never falsely downgrade clean PDFs on minor `info`/`warning` notices):
   - `completed`: All requested pages/elements parsed cleanly with zero unresolved `high`/`critical` anomalies (including benign `PAGE_NUMBER_MISMATCH` info notes).
   - `partial`: Core document parsed, but specific pages, tables, or formula spans remain garbled, image-only, or low-confidence OCR; every gap is itemized in `uncertainty`.
   - `unverifiable`: Input PDF lacks readable content (e.g., all pages scanned with no OCR available, or corrupted file).
   - `refused`: Password-protected encrypted PDF (`ENCRYPTED_PDF`) or out-of-scope missing material; zero fabricated data.
5. **Citation Grounding**: Every key finding, extracted table cell, or formula in `result.json` should cite `(page, printed_page, block_id/table_id/formula_id, bbox)`. Never invent values or fill missing cells from domain priors.
