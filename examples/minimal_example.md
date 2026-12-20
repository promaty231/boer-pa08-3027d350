# Minimal Invocation Example (Illustrative Only)

> **Important**: All inputs, filenames, and outputs below are **illustrative synthetic examples** demonstrating the Skill's CLI interface and output structure. They are NOT formal evaluation cases or pre-fabricated test answers.

## 1. Illustrative Input

Assume an input research PDF at `/input/sample_paper.pdf` (a 3-page two-column paper with a booktabs Table 1, a cross-page continuation Table 2, and display formulas) and `/input/case.json`:

```json
{
  "case_id": "example_pdf_parse_01",
  "input_files": ["/input/sample_paper.pdf"],
  "output_contract": {
    "required_fields": ["case_id", "status", "parsing_result", "sources", "uncertainty"]
  }
}
```

## 2. Streamlined 3-Step Invocation Commands

```bash
# Step 1: One-pass triage + layout-aware parsing + automatic 8-gate QA audit
python3 -B /skills/weekly-skill/scripts/pdf_parse_pipeline.py /input/sample_paper.pdf \
  --out-dir /app/work/parsed \
  --ocr auto \
  --ocr-lang eng+chi_sim

# Step 2: Inspect /app/work/parsed/document.md, provenance_index.json, and qa_report.json,
#         then write task answers to /app/work/draft_result.json.

# Step 3: Auto-complete output_contract, package /app/output/result.json, and export judge-friendly Markdown
python3 -B /skills/weekly-skill/scripts/validate_and_package.py package \
  --case-json /input/case.json \
  --parsed /app/work/parsed/parsed_document.json \
  --draft /app/work/draft_result.json \
  --out /app/output/result.json \
  --export-md /app/output/parsed_document.md
```

## 3. Illustrative Sample Output (`document.md` excerpt — Example Only)

```markdown
<!-- [p.1 (printed:142) | col:full | blk:p1_b001 | bbox:[55.0, 61.95, 547.56, 82.61]] -->
# Band-Aware Layout Reconstruction for Multi-Column Scientific PDFs

<!-- [stitched_blocks:p1_b008,p1_b010 | p.1..p.1] -->
LEFT_MARKER_A2 Consider a page partitioned into horizontal layout bands...
Our formulation handles cross-column sentence continuations without interleaving adjacent columns.

<!-- [p.1 (printed:142) | col:left | blk:p1_b009 | bbox:[60.0, 419.75, 266.61, 441.49]] -->
$$
E_{tot} = m c^{2} + α_{i} x_{i} (1)
$$

<!-- [table:tbl_001 | pages:[2] | merged:False | method:geometric_ruled_or_booktabs] -->
**Table 1: Benchmark performance across multi-column datasets.**

| Model | English Benchmark / F1 (%) | English Benchmark / Order (%) | Chinese Benchmark / F1 (%) | Chinese Benchmark / Order (%) |
| --- | --- | --- | --- | --- |
| NaiveDump | 61.2 | 54.0 | 58.4 | 51.5 |
| BandParser | 95.8 | 99.1 | 94.3 | 98.4 |
```

## 4. Illustrative Sample Output (`result.json` excerpt — Example Only)

```json
{
  "case_id": "example_pdf_parse_01",
  "status": "completed",
  "status_reason": "All selected pages parsed with deterministic provenance.",
  "parsing_result": {
    "document_metadata": {
      "title": "Band-Aware Layout Reconstruction for Multi-Column Scientific PDFs",
      "page_count": 3,
      "printed_page_range": "142-144"
    },
    "tables_count": 2,
    "cross_page_tables_merged": 1,
    "formulas_count": 2
  },
  "sources": [
    {
      "file": "sample_paper.pdf",
      "page": 2,
      "printed_page": "143",
      "table_id": "tbl_001",
      "bbox": [54.0, 181.0, 541.0, 297.0]
    }
  ],
  "uncertainty": {
    "has_unresolved_issues": false,
    "anomalies": [
      {
        "code": "PAGE_NUMBER_MISMATCH",
        "severity": "info",
        "pages": [1, 2, 3],
        "reason": "Physical PDF page index differs from printed/logical page labels."
      }
    ],
    "unreported_or_unverifiable_items": []
  }
}
```

## 5. Self-Check & Reproducible Local Ablation Command

```bash
# Verify Harbor submission hygiene (text-only, <=50 files, valid frontmatter, no secrets)
python3 -B /skills/weekly-skill/scripts/self_check.py hygiene --dir /skills/weekly-skill

# Run reproducible baseline-vs-skill synthetic ablation in a temporary directory
python3 -B /skills/weekly-skill/scripts/self_check.py ablation --work-dir /tmp/pdf_skill_ablation
```
