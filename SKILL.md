---
name: research-pdf-parser
description: >
  Deterministic, provenance-backed parsing and evidence-grounded reading of scientific
  PDF papers (English, Chinese, and bilingual). Use whenever a task requires parsing
  research PDFs, fixing multi-column reading order (2-column, 3-column, tight 12–18pt
  IEEE/arXiv/CNKI gutters, drop-caps), isolating running headers/footers/side-margin
  watermarks/footnotes, reconstructing ruled, three-line (booktabs), borderless, and
  cross-page continuation tables (Arabic, Roman TABLE I, Supplementary Table S1,
  Chinese 表1（续）) into Markdown/HTML/JSON, recovering section hierarchy, restoring
  display formulas with subscripts/superscripts/Symbol/PUA Greek characters, handling
  scanned PDFs via OCR fallback, or honestly disclosing encrypted, garbled-font, and
  image-only table defects with exact page and bounding-box provenance.
---

# Research PDF Parser Skill (`research-pdf-parser` v2)

A lean, deterministic, zero-mandatory-dependency Python 3 toolkit and **3-step workflow** for turning real scientific PDFs into **complete, correctly ordered, structurally decomposed, and fully verifiable** deliverables (**提得全、排得对、拆得清、核得回**).

## 1. Non-Negotiable Grounding & Runtime Rules

1. **Read actual inputs first**: Always inspect `/input/case.json` and `/input/task.md` (or user-provided paths) before running any command. Record exact `case_id`, input PDF path(s), every key in `output_contract`, and all task-specific questions or file deliverables. Never infer scientific content from filenames or domain labels.
2. **Exact paths & zero bytecode pollution**:
   - Resolve scripts relative to this Skill directory (`SKILL_DIR`, e.g., `/skills/weekly-skill` in Harbor).
   - Always pass `-B` to `python3` (`python3 -B ...`) so no `__pycache__` files are created inside `SKILL_DIR`.
   - Store intermediate parses, triage reports, QA logs, and optional anomaly PNG renders under `/app/work/`.
   - Write final deliverables under `/app/output/`, including `/app/output/result.json` (with exact `case_id` and 100% of `output_contract` fields) and `/app/output/parsed_document.md`.
3. **Honest status — NEVER fabricate, NEVER falsely downgrade**:
   - Cleanly parsed native PDFs (even with `info` notes like `PAGE_NUMBER_MISMATCH` or minor warnings) keep `status: "completed"`.
   - Downgrade `status` ONLY on genuine unresolved defects:
     - `refused`: password-locked PDF (`ENCRYPTED_PDF`) that fails empty-password authentication. Never guess content.
     - `unverifiable`: all pages are image-only scans (`SCANNED_NO_TEXT_LAYER`) and OCR is unavailable/failed, or invalid/corrupt file.
     - `partial`: core text parsed, but specific pages/tables/formulas remain unreadable (`SCANNED_NO_TEXT_LAYER` on subset of pages, `IMAGE_TABLE_DETECTED`, severe `GARBLED_SPAN_DETECTED` with `(cid:N)`/`\ufffd`, or `CORRUPT_PAGE`). Itemize exact `page`, `bbox`, `reason`, and `manual_takeover_hint` in `uncertainty`.
4. **Budget discipline & early checkpointing**:
   - Respect Harbor budgets (64 model requests, 900s, 16384 tokens/response).
   - Run the single-pass pipeline ONCE per PDF (triage + layout parse + 8-gate QA audit all execute in Step 1).
   - Read compact `document.md` and `provenance_index.json` instead of raw full-document JSON dumps.
   - Checkpoint `/app/output/result.json` early with `validate_and_package.py package`, then refine task-specific answers if needed.

## 2. Streamlined 3-Step Execution Workflow

Set `SKILL_DIR` to the folder containing this `SKILL.md` (in Harbor: `/skills/weekly-skill`).

### Step 1 — One-Pass Triage, Layout-Aware Parse & Auto-QA
Inspect `/input/case.json` and `/input/task.md`, locate the PDF(s), and run the end-to-end pipeline once:
```bash
python3 -B "${SKILL_DIR}/scripts/pdf_parse_pipeline.py" "<PDF_PATH>" \
  --out-dir /app/work/parsed \
  --ocr auto \
  --ocr-lang eng+chi_sim
```
Optional flags when needed:
- `--pages 1-20` for very long PDFs (> 40 pages) when focusing on target pages first.
- `--render-anomalies` if you want PNG previews of scanned/image-table/garbled pages saved in `/app/work/parsed/anomaly_previews/` for visual verification.
- For multi-PDF cases, use separate output directories (`/app/work/parsed_doc1`, `/app/work/parsed_doc2`, ...).

In **one single call**, Step 1 writes five deterministic files to `/app/work/parsed/`:
1. `triage.json` — backend selected (`pymupdf` > `pdfplumber` > `pypdf` > `PyPDF2` > `pdftotext` > `stdlib_raw`), encryption status, per-page text density, scan/garbled/page-label diagnostics.
2. `parsed_document.json` — full structured JSON (`source`, `status`, `metadata`, `headers_footers`, `sections`, ordered `blocks`, `tables` with Markdown + HTML + cells, `formulas`, `figures`, `footnotes`, `references`, `anomalies_and_uncertainties`, `quality_metrics`).
3. `document.md` — clean reading-order Markdown with inline provenance comments `<!-- [p.N (printed:M) | col:left | blk:pN_b00K | bbox:[x0,y0,x1,y1]] -->` and cross-column/cross-page stitched paragraphs.
4. `provenance_index.json` — compact ID → `{page, printed_page, bbox, column, snippet}` map for token-efficient citation verification.
5. `qa_report.json` — automatic 8-gate deterministic quality audit (`provenance_completeness`, `reading_order_integrity`, `header_footer_bleed`, `table_structural_integrity`, `formula_and_garbled_audit`, `section_hierarchy`, `status_honesty`, `source_identity`).

*(Note: `scripts/pdf_triage.py` and `scripts/validate_and_package.py audit` also remain available standalone if you want fast pre-flight triage or a re-audit.)*

### Step 2 — Review Structured Evidence & Draft Task Answers
Check stdout from Step 1 (`status=... | qa=... | tables=... | formulas=... | anomalies=...`), then read `/app/work/parsed/document.md` (and targeted items from `parsed_document.json` or `qa_report.json` as needed):
- **If `status == "refused"` (`ENCRYPTED_PDF`)**: Stop extraction, do NOT infer or invent content, and proceed directly to Step 3 with an honest refusal explanation.
- **Fulfill every requirement** in `/input/task.md` and `/input/case.json` faithfully from the extracted evidence:
  - **Text & reading order**: Verify multi-column flow and cross-page stitched prose in `document.md`; note isolated running headers/footers/side-margin stamps (`headers_footers`) and column footnotes (`footnotes`).
  - **Tables**: For complex multi-row spanning headers (`rowspan`/`colspan`) or cross-page merged tables (`is_continuation_merged: true`), consult `tables[].markdown`, `tables[].html`, and `tables[].cells` so numeric values and column ownership remain exact.
  - **Formulas**: Compare `formulas[].reconstructed_text` (sub/superscript & Greek restored) with `formulas[].raw_text` (verbatim). If `has_garbled_glyphs` is `true`, disclose the exact `page` + `bbox` without guessing corrupted symbols.
  - **Citations**: Cite physical page, printed page (when `PAGE_NUMBER_MISMATCH` is present), element ID, and bounding box — e.g., `p. 2 (printed p. 143), tbl_001, bbox [54.0, 181.0, 541.0, 297.0]`.
  - **Boundaries**: Record any unreported fields, unreadable scans, image-only tables, or conflicting values under `uncertainty.unreported_or_unverifiable_items` and `uncertainty.anomalies`.
- Write your task-complete draft JSON to `/app/work/draft_result.json` (using `templates/result_template.json` as a clean baseline and adding every task-specific key requested by `/input/case.json`).

### Step 3 — Auto-Complete Contract, Package & Export Judge-Friendly Report
Run the forgiving Harbor packager once (it guarantees exact `case_id`, auto-populates any missing `output_contract` fields from `parsed_document.json`, preserves honest status without false downgrades, and exports a clean standalone Markdown report):
```bash
python3 -B "${SKILL_DIR}/scripts/validate_and_package.py" package \
  --case-json /input/case.json \
  --parsed /app/work/parsed/parsed_document.json \
  --draft /app/work/draft_result.json \
  --out /app/output/result.json \
  --export-md /app/output/parsed_document.md
```
Inspect the printed JSON summary:
- Confirm `"valid": true` and `"missing_contract_fields": []`.
- Check `"needs_task_review_fields"`: if any custom task-specific key received a generic fallback, populate it explicitly in `draft_result.json` and re-run Step 3.
- Check `"invalid_provenance_citations"`: if any cited block/table/formula ID does not exist in `provenance_index.json`, correct it and re-run Step 3.
- If `/input/task.md` requests additional editable exports (e.g., standalone CSV/HTML tables or cleaned `.md`/`.json`), write them cleanly under `/app/output/` as well.

> **Early Checkpoint Tip**: On very large or time-constrained PDFs, you can run Step 3 *without* `--draft` immediately after Step 1 to write a valid, contract-complete baseline `/app/output/result.json` + `/app/output/parsed_document.md`, then refine with `--draft /app/work/draft_result.json`.

## 3. Built-In Technical Capabilities (v2)

- **Gutter-Safe Band-Aware Multi-Column Ordering**: Uses non-quantized visual row grouping with strict center-gutter guards (never fuses tight 12–18pt IEEE/Nature/CNKI columns), 1D X-occupancy gutter histograms (2-column and 3-column) with **document-level dominant gutter inheritance** on sparse table/figure-heavy pages, horizontal band slicing around full-width elements (title, authors, abstract, wide tables), and cross-column/cross-page hyphenation stitching.
- **Header, Footer, Side-Margin & Footnote Isolation**: Isolates recurring headers/footers, plausible printed page numbers (filtering out years 1900–2099), rotated vertical side-margin stamps (`arXiv:...`, `bioRxiv`, IEEE license stamps), and bottom-of-column footnotes below separator rules — keeping every isolated item auditable in `headers_footers` and `footnotes`.
- **Complex Academic Table Reconstruction**: Handles fully ruled grids, academic three-line (booktabs) tables without vertical lines, prose-filtered native tables, and borderless whitespace-aligned tables; recovers multi-row spanning headers (`colspan`/`rowspan`) via data-column midpoint zones; merges cross-page continuation tables across Arabic (`Table 2`), IEEE Roman (`TABLE I`), Supplementary (`Table S1`/`Table A.1`), and Chinese (`表1（续）`/`续表`) labels with repeated-header deduplication; exports **Markdown + HTML + cell-level JSON**; detects screenshot-only tables (`IMAGE_TABLE_DETECTED`).
- **Formula & Symbol Fidelity**: Drop-cap-safe baseline & body-size estimation (prevents 22pt IEEE/Nature drop-caps from turning line 1 into a subscript); PyMuPDF leading-space midpoint fallback for exact `^{sup}` / `_{sub}` recovery; deterministic translation of Adobe `Symbol` fonts, Symbol PUA (`U+F020..U+F0FF`), ligatures (`fi`/`fl`/`ffi`), and Mathematical Alphanumeric Symbols (`U+1D400..U+1D7FF`); equation number alignment `(1)`/`(2.1)`; severity-aware garbled-glyph guarding (`(cid:N)`, `\ufffd`, unmapped PUA).
- **Scanned PDF OCR & Per-Page Resilience**: Auto-detects image-only pages and runs PIL-enhanced `tesseract` TSV OCR (when available) feeding word boxes into the same layout engine; catches per-page extraction failures (`CORRUPT_PAGE`) so healthy pages still finish cleanly.

## 4. Quick Anomaly & Backend Reference

| Anomaly Code | Trigger | Pipeline Action & Honest Status |
|---|---|---|
| `ENCRYPTED_PDF` | `/Encrypt` rejects empty password | Stop cleanly; `status: "refused"`, zero fabricated content |
| `SCANNED_NO_TEXT_LAYER` | `< 40` chars & image page | Run `tesseract` TSV OCR if available; else `unverifiable` (all pages) or `partial` (subset) with page bbox |
| `LOW_OCR_CONFIDENCE` | OCR mean word conf `< 70%` | Keep text with `"ocr_extracted"` flag + lower confidence; disclose in `uncertainty` |
| `IMAGE_TABLE_DETECTED` | `Table N`/`表N` caption + raster image (`< 15` chars inside) | Report caption + image bbox; `status: "partial"`; never invent numbers |
| `GARBLED_SPAN_DETECTED` | `(cid:N)`, `\ufffd`, control chars, or unmapped PUA | Preserve verbatim + exact span `bbox` & font; `partial` when severe/formula-corrupting |
| `PAGE_NUMBER_MISMATCH` | Physical PDF page ≠ printed/logical page | Record both `page` & `printed_page` everywhere; `info` only (keeps `completed`) |
| `CORRUPT_PAGE` | Single page raises parser error | Catch per-page, parse remaining pages, emit `CORRUPT_PAGE`; `status: "partial"` |

**Backend ladder (automatic, zero mandatory installs)**: `pymupdf` → `pdfplumber` → `pypdf` / `PyPDF2` → `pdftotext -bbox-layout` → pure Python 3 `stdlib_raw`.

## 5. Additional Bundled Resources

- `references/schema_and_contract.md` — Detailed JSON schemas & Harbor contract rules
- `references/exception_playbook.md` — Extended anomaly decision matrix & CJK/math notes
- `references/symbol_and_layout_rules.json` — Editable regex, threshold, Symbol & PUA mapping config
- `templates/result_template.json` — Starter result structure
- `examples/minimal_example.md` — Illustrative 3-step invocation & sample outputs
- `scripts/self_check.py` — Harbor hygiene checker (`hygiene`) & reproducible local synthetic ablation (`ablation`)
