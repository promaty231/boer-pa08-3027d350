# Exception & Edge-Case Playbook

Scientific PDFs frequently exhibit structural defects that cause naive text extractors or LLM agents to silently drop or hallucinate content. Follow this deterministic decision matrix whenever `pdf_triage.py` or `pdf_parse_pipeline.py` flags an anomaly.

| Anomaly Code | Trigger Condition | Automated Action | Required `status` | Honest Disclosure & Manual Takeover |
|---|---|---|---|---|
| `ENCRYPTED_PDF` | PDF contains `/Encrypt` and `authenticate("")` fails | Abort extraction cleanly; exit code 2 in triage; write refusal payload | `refused` | State clearly that PDF is password-locked; request decrypted PDF or user password; NEVER infer content from filename or metadata alone. |
| `SCANNED_NO_TEXT_LAYER` | Page has `< 40` non-space chars and image coverage `>= 30%` (or embedded raster page) | If `tesseract` + (`pymupdf` or `pdftoppm`) exist, render at 250 DPI, apply PIL grayscale + autocontrast, run `tesseract ... tsv` with bbox scaling; else flag page | `completed` (if high-conf OCR) / `partial` (some pages unread or low-conf) / `unverifiable` (all pages unread) | List exact physical page numbers lacking text layer; attach rendered preview PNG path in `/app/work/` if `--render-anomalies` was used. |
| `LOW_OCR_CONFIDENCE` | Tesseract TSV mean word confidence `< 70%` on an OCR'd page | Keep extracted text with `"ocr_extracted"` block flag and lowered `confidence` | `partial` (if critical data on that page) | Flag affected page/blocks for human proofreading; never claim verbatim certainty on noisy scans. |
| `IMAGE_TABLE_DETECTED` | `Table N` / `表N` caption paired with raster image (`w>=70, h>=30`) containing `< 15` text chars | Emit anomaly with exact `page`, `bbox`, and `caption`; optionally run `--render-anomalies` | `partial` | Report caption and image bbox faithfully; explicitly mark cell values as image-only / requires visual or table-OCR verification; NEVER fabricate numbers. |
| `GARBLED_FONT_ENCODING` / `GARBLED_SPAN_DETECTED` | Span/page contains `\ufffd`, `(cid:N)`, unmapped Private Use Area (`U+E000..U+F8FF` outside deterministic `symbol_pua_map`), or stray C0 control chars | Decode deterministic Symbol PUA (`U+F020..U+F0FF`) first; preserve remaining garbled text verbatim, set `has_garbled_glyphs: true`, record exact span `bbox` & `font` | `partial` (when severe/formula-corrupting) / `completed` (isolated benign PUA warning) | Quote exact garbled location (`page`, `block_id`, `bbox`, `font`) and advise visual verification against rendered PDF; NEVER guess corrupted Greek/math operators. |
| `PAGE_NUMBER_MISMATCH` | Physical PDF page index (`1..N`) differs from PDF logical page label or printed header/footer page number (e.g., Roman `i..iv` or journal pages `142..158`) | Record both `page` (physical 1-indexed) and `printed_page` on every block and citation | Does not downgrade `status` (`info`) | Always cite both: e.g., `p. 2 (printed p. 143)` so reviewers can locate evidence unambiguously in either PDF viewers or printed journals. |
| `CORRUPT_PAGE` | Parser throws an exception on an individual page | Catch per-page exception so remaining pages still parse; emit `CORRUPT_PAGE` | `partial` | State which exact page(s) failed and preserve verified outputs from healthy pages. |

## Backend Degradation Ladder

The scripts automatically select the highest-fidelity backend installed in the runtime image without crashing on missing packages:

1. **`pymupdf` (`import pymupdf` / legacy `fitz`)** — Highest fidelity: exact span `origin_y`, font flags, vector drawing rules for three-line booktabs tables, embedded image bboxes, logical page labels, and PNG rendering.
2. **`pdfplumber`** — Word-level bboxes, vector lines/rects, native table extraction, embedded image bboxes.
3. **`pypdf` / `PyPDF2`** — Reliable pure-Python page text & mediabox extraction with encryption detection.
4. **`pdftotext -bbox-layout`** (Poppler CLI) — XML word-level coordinates for column gutter reconstruction.
5. **`stdlib_raw`** (Pure Python 3 stdlib `zlib` + PDF stream parser) — Zero-dependency emergency fallback for uncompressed/FlateDecode PDFs when no third-party library or CLI tool is present (lower layout fidelity; always disclosed via `backend_used: "stdlib_raw"`).

## Mixed CJK + English & Formula Notes

- Ligatures (`ﬁ`, `ﬂ`, `ﬀ`, `ﬃ`, `ﬄ`) and soft hyphens (`\u00ad`) are normalized in `text` while verbatim extracted strings remain preserved in `raw_text`.
- Legacy Adobe `Symbol` / `StandardSymL` font spans, Adobe/MS Symbol PUA codepoints (`U+F020..U+F0FF`), and Unicode Mathematical Alphanumeric Symbols (`U+1D400..U+1D7FF`) are deterministically normalized via `references/symbol_and_layout_rules.json` while retaining `raw_text`.
- IEEE/Nature oversized drop-caps are excluded from line body-size/baseline estimation and never wrapped as subscripts; tight 12–18pt two-column gutters are strictly protected against horizontal fusion; rotated vertical side-margin stamps (`arXiv:...`, `bioRxiv`, IEEE license stamps) are isolated into `headers_footers` (`zone: "side_margin"`).
- Chinese headings (`摘要`, `1 引言`, `第一章`, `参考文献`), captions (`表1`, `附表1`, `图1`, `附图1`), IEEE Roman tables (`TABLE I`, `TABLE II`), Supplementary tables (`Table S1`, `Table A.1`), and continuation tables (`表1（续）`, `续表`, `TABLE I (continued)`) are supported natively.
