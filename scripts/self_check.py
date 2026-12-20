#!/usr/bin/env python3
"""
Self-check, Harbor hygiene verifier, and reproducible local ablation benchmark
for the Research PDF Parsing Skill.

Note: All benchmark fixtures generated here are synthetic local validation cases
intended solely for engineering verification and reproducible baseline-vs-skill
comparison; they are NOT platform formal evaluation cases.

Usage:
  1. Check Harbor submission hygiene:
     python scripts/self_check.py hygiene --dir /path/to/submission

  2. Run reproducible baseline-vs-skill local ablation suite (writes to --work-dir):
     python scripts/self_check.py ablation --work-dir /tmp/pdf_skill_ablation
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from pdf_parse_pipeline import parse_pdf  # noqa: E402
from pdf_triage import count_garbled, import_pymupdf, load_rules, normalize_text  # noqa: E402
from validate_and_package import audit_parsed_document, package_harbor_result  # noqa: E402

SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)(?:api[_-]?key|secret[_-]?key|access[_-]?token)\s*[:=]\s*['\"][A-Za-z0-9_\-]{16,}['\"]"),
]

FORBIDDEN_EXTS = {
    ".pdf", ".docx", ".pptx", ".xlsx", ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".pyc", ".pyo", ".so", ".dll", ".exe", ".zip", ".tar", ".gz", ".bin", ".woff", ".ttf",
}


WHITELISTED_EXTS = {
    ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".csv", ".py", ".sh", ".html", ".css", ".svg",
}
WHITELISTED_FILENAMES = {"LICENSE"}


def check_hygiene(target_dir: str) -> Dict[str, Any]:
    """Verify all Harbor text-only submission constraints and required files."""
    root = Path(target_dir)
    issues: List[str] = []
    files_checked: List[Dict[str, Any]] = []
    total_bytes = 0

    if not root.is_dir():
        return {"passed": False, "issues": [f"Directory does not exist: {target_dir}"], "files": []}

    for dirpath, dirnames, filenames in os.walk(root):
        if "__pycache__" in dirnames:
            issues.append(f"Forbidden __pycache__ directory found in {dirpath}")
        for fn in filenames:
            fp = Path(dirpath) / fn
            rel = str(fp.relative_to(root)).replace("\\", "/")
            if fp.is_symlink():
                issues.append(f"Symlink forbidden: {rel}")
            ext = fp.suffix.lower()
            if ext in FORBIDDEN_EXTS or (ext not in WHITELISTED_EXTS and fn not in WHITELISTED_FILENAMES):
                issues.append(f"Non-whitelisted or binary file extension: {rel}")
            size = fp.stat().st_size
            total_bytes += size
            if size > 500 * 1024:
                issues.append(f"File exceeds 500KB limit ({size} bytes): {rel}")
            # Verify valid UTF-8 and no null bytes or secret patterns
            raw = fp.read_bytes()
            if b"\x00" in raw:
                issues.append(f"Null byte detected (binary file?): {rel}")
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                issues.append(f"Non-UTF-8 file: {rel}")
                text = ""
            for pat in SECRET_PATTERNS:
                if pat.search(text):
                    issues.append(f"Potential credential/secret pattern detected in {rel}")
            files_checked.append({"path": rel, "bytes": size})

    if len(files_checked) > 50:
        issues.append(f"File count exceeds 50 limit: {len(files_checked)}")
    if total_bytes > 2 * 1024 * 1024:
        issues.append(f"Total size exceeds 2MB limit: {total_bytes} bytes")

    # Check SKILL.md YAML frontmatter
    skill_md = root / "SKILL.md"
    if not skill_md.is_file():
        issues.append("Missing required SKILL.md at submission root.")
    else:
        stxt = skill_md.read_text(encoding="utf-8")
        fm = re.match(r"^---\s*\n(.*?)\n---\s*\n", stxt, re.DOTALL)
        if not fm:
            issues.append("SKILL.md is missing valid YAML frontmatter (--- ... ---).")
        else:
            fm_body = fm.group(1)
            if not re.search(r"(?m)^name:\s*\S+", fm_body):
                issues.append("SKILL.md frontmatter missing 'name'.")
            if not re.search(r"(?m)^description:\s*\S+", fm_body):
                issues.append("SKILL.md frontmatter missing 'description'.")

    # Check SUBMISSION.md required 3 sections
    sub_md = root / "SUBMISSION.md"
    if not sub_md.is_file():
        issues.append("Missing required SUBMISSION.md at submission root.")
    else:
        sub_txt = sub_md.read_text(encoding="utf-8")
        for req_kw in ("好任务", "好作品", "好效果"):
            if req_kw not in sub_txt:
                issues.append(f"SUBMISSION.md missing required section keyword: {req_kw}")

    return {
        "passed": len(issues) == 0,
        "file_count": len(files_checked),
        "total_bytes": total_bytes,
        "issues": issues,
        "files": sorted(files_checked, key=lambda x: x["path"]),
    }


def _build_synthetic_fixtures(work_dir: Path) -> Dict[str, Path]:
    """Generate 6 synthetic scientific PDF fixtures in work_dir using pymupdf."""
    pymupdf = import_pymupdf()
    if pymupdf is None:
        raise RuntimeError("pymupdf is required to synthesize local test PDFs.")

    fx_dir = work_dir / "fixtures"
    fx_dir.mkdir(parents=True, exist_ok=True)
    paths: Dict[str, Path] = {}

    # ------------------------------------------------------------------
    # Fixture 1: 3-page Two-Column Mixed-Layout Scientific Paper
    #   - Full-width Title, Authors, Abstract
    #   - 2-column body with cross-column & cross-page hyphenated continuations
    #   - Running header & printed journal page numbers 142..144 (mismatch!)
    #   - Footnote below short horizontal rule
    #   - Three-line Table 1 with 2-row spanning header (colspan & rowspan)
    #   - Cross-page continuation Table 2 (p.2 bottom -> p.3 top 'Table 2 (continued)')
    #   - Display equations (1) and (2) with superscripts/subscripts + Greek symbols
    #   - Figure 1 caption + embedded raster chart image
    #   - Numbered References [1], [2]
    # ------------------------------------------------------------------
    doc1 = pymupdf.open()
    pw, ph = 595.0, 842.0  # A4

    def add_hf(page, printed_no: int):
        page.insert_text((45, 34), "Journal of Scientific Document Intelligence, Vol. 18, No. 4 (2025)", fontsize=8.0, fontname="helv")
        page.insert_text((535, 34), str(printed_no), fontsize=8.0, fontname="helv")
        page.insert_text((275, 816), f"- {printed_no} -", fontsize=8.0, fontname="helv")

    # Page 1
    p1 = doc1.new_page(width=pw, height=ph)
    add_hf(p1, 142)
    p1.insert_text((55, 78), "Band-Aware Layout Reconstruction for Multi-Column Scientific PDFs", fontsize=15.0, fontname="hebo")
    p1.insert_text((95, 102), "Alice Zhang, Bob Chen, Carol Li — Department of Computer Science, Open Science Lab", fontsize=9.5, fontname="helv")
    p1.insert_text((55, 128), "Abstract", fontsize=11.0, fontname="hebo")
    abs_lines = [
        "Scientific articles combine full-width headers, multi-column prose, complex booktabs tables, and",
        "mathematical notation. Naive linear extraction interleaves columns and corrupts experimental data.",
        "We present a deterministic parser preserving reading order, table spans, and block-level provenance.",
    ]
    for i, line in enumerate(abs_lines):
        p1.insert_text((55, 144 + i * 13), line, fontsize=9.5, fontname="helv")

    # Left column Page 1 (x=45..280)
    lx = 45.0
    p1.insert_text((lx, 205), "1 Introduction", fontsize=11.5, fontname="hebo")
    left_p1 = [
        "LEFT_MARKER_A1 Accurate extraction of scholarly",
        "documents is essential for downstream literature",
        "review and quantitative evidence synthesis.",
        "However, two-column layouts frequently break",
        "naive text extractors across the central gutter.",
    ]
    for i, s in enumerate(left_p1):
        p1.insert_text((lx, 224 + i * 14), s, fontsize=9.5, fontname="helv")

    p1.insert_text((lx, 315), "1.1 Problem Formulation", fontsize=10.5, fontname="hebo")
    left_p2 = [
        "LEFT_MARKER_A2 Consider a page partitioned into",
        "horizontal layout bands. Each token carries a",
        "bounding box and baseline offset for script",
        "recovery. Our formulation handles cross-column",
        "sentence continuations without interleav-",
    ]
    for i, s in enumerate(left_p2):
        p1.insert_text((lx, 334 + i * 14), s, fontsize=9.5, fontname="helv")

    # Display formula (1) in left column with sub/superscripts and Greek symbol
    # Baseline y = 435
    p1.insert_text((lx + 15, 435), "E", fontsize=10.0, fontname="helv")
    p1.insert_text((lx + 22, 438.5), "tot", fontsize=6.5, fontname="helv")  # subscript
    p1.insert_text((lx + 35, 435), "= m c", fontsize=10.0, fontname="helv")
    p1.insert_text((lx + 61, 430.5), "2", fontsize=6.5, fontname="helv")  # superscript
    p1.insert_text((lx + 69, 435), "+", fontsize=10.0, fontname="helv")
    p1.insert_text((lx + 79, 435), "a", fontsize=10.0, fontname="symb")  # Symbol 'a' -> α
    p1.insert_text((lx + 87, 438.5), "i", fontsize=6.5, fontname="helv")  # subscript
    p1.insert_text((lx + 92, 435), "x", fontsize=10.0, fontname="helv")
    p1.insert_text((lx + 98, 438.5), "i", fontsize=6.5, fontname="helv")
    p1.insert_text((lx + 210, 435), "(1)", fontsize=9.5, fontname="helv")

    # Footnote at bottom of left column with short separator rule
    p1.draw_line((lx, 722), (lx + 110, 722), color=(0, 0, 0), width=0.6)
    p1.insert_text((lx, 738), "1 Corresponding author: alice.zhang@opensci.example", fontsize=7.8, fontname="helv")

    # Right column Page 1 (x=315..550) - continues hyphenated word "interleav-" -> "ing"
    rx = 315.0
    right_p1 = [
        "ing adjacent columns. RIGHT_MARKER_B1 Every",
        "extracted paragraph retains physical page and",
        "bounding box metadata for full auditability.",
    ]
    for i, s in enumerate(right_p1):
        p1.insert_text((rx, 205 + i * 14), s, fontsize=9.5, fontname="helv")

    p1.insert_text((rx, 270), "2 Experimental Methodology", fontsize=11.5, fontname="hebo")
    right_p2 = [
        "RIGHT_MARKER_B2 We evaluate reading order,",
        "three-line table reconstruction, and formula",
        "fidelity across diverse academic templates.",
        "This sentence continues cleanly onto page two",
        "across the journal footer boundary without",
    ]
    for i, s in enumerate(right_p2):
        p1.insert_text((rx, 289 + i * 14), s, fontsize=9.5, fontname="helv")

    # Display formula (2) in right column
    p1.insert_text((rx + 15, 395), "L", fontsize=10.0, fontname="helv")
    p1.insert_text((rx + 23, 395), "=", fontsize=10.0, fontname="helv")
    p1.insert_text((rx + 33, 395), "b", fontsize=10.0, fontname="symb")  # β
    p1.insert_text((rx + 41, 398.5), "0", fontsize=6.5, fontname="helv")
    p1.insert_text((rx + 49, 395), "+ 10", fontsize=10.0, fontname="helv")
    p1.insert_text((rx + 70, 390.5), "-5", fontsize=6.5, fontname="helv")
    p1.insert_text((rx + 210, 395), "(2)", fontsize=9.5, fontname="helv")

    # Embedded raster figure in right column + Figure 1 caption
    from PIL import Image  # type: ignore
    import io

    buf = io.BytesIO()
    im = Image.new("RGB", (200, 90), color=(230, 240, 250))
    im.save(buf, format="PNG")
    p1.insert_image(pymupdf.Rect(rx + 10, 445, rx + 210, 535), stream=buf.getvalue())
    p1.insert_text((rx, 554), "Figure 1: Precision-recall curve across layouts.", fontsize=8.8, fontname="hebo")

    # Page 2: Continuation prose + Full-width Three-Line Table 1 (2-row spanning header) + Bottom Table 2
    p2 = doc1.new_page(width=pw, height=ph)
    add_hf(p2, 143)
    p2.insert_text((lx, 85), "dropping tokens or absorbing running headers.", fontsize=9.5, fontname="helv")
    p2.insert_text((lx, 115), "PAGE2_LEFT_MARKER Table 1 summarizes model metrics.", fontsize=9.5, fontname="helv")
    p2.insert_text((rx, 85), "PAGE2_RIGHT_MARKER Section 3 details ablations.", fontsize=9.5, fontname="helv")

    # Full-width Three-Line Table 1 (booktabs style: toprule, partial cmidrule, midrule, bottomrule)
    p2.insert_text((60, 175), "Table 1: Benchmark performance across multi-column datasets.", fontsize=9.5, fontname="hebo")
    p2.draw_line((60, 184), (535, 184), color=(0, 0, 0), width=1.2)  # toprule
    # Header row 0 (Model spans 2 rows; English Metrics spans cols 1..2; CJK Metrics spans cols 3..4)
    p2.insert_text((70, 200), "Model", fontsize=9.0, fontname="hebo")
    p2.insert_text((210, 200), "English Benchmark", fontsize=9.0, fontname="hebo")
    p2.insert_text((400, 200), "Chinese Benchmark", fontsize=9.0, fontname="hebo")
    # Header row 1
    p2.insert_text((190, 218), "F1 (%)", fontsize=8.8, fontname="hebo")
    p2.insert_text((285, 218), "Order (%)", fontsize=8.8, fontname="hebo")
    p2.insert_text((385, 218), "F1 (%)", fontsize=8.8, fontname="hebo")
    p2.insert_text((470, 218), "Order (%)", fontsize=8.8, fontname="hebo")
    p2.draw_line((60, 226), (535, 226), color=(0, 0, 0), width=0.8)  # midrule
    # Data rows
    t1_rows = [
        ("NaiveDump", "61.2", "54.0", "58.4", "51.5"),
        ("XYCut-Base", "84.5", "88.2", "81.9", "85.0"),
        ("BandParser", "95.8", "99.1", "94.3", "98.4"),
    ]
    for ri, row in enumerate(t1_rows):
        yy = 244 + ri * 18
        xs = [70, 190, 285, 385, 470]
        for ci, val in enumerate(row):
            p2.insert_text((xs[ci], yy), val, fontsize=9.0, fontname="helv")
    p2.draw_line((60, 294), (535, 294), color=(0, 0, 0), width=1.2)  # bottomrule

    # Bottom of Page 2: Start of cross-page Table 2
    p2.insert_text((60, 620), "Table 2: Detailed per-dataset ablation results.", fontsize=9.5, fontname="hebo")
    p2.draw_line((60, 629), (535, 629), color=(0, 0, 0), width=1.0)
    p2.insert_text((70, 646), "Dataset", fontsize=9.0, fontname="hebo")
    p2.insert_text((230, 646), "Pages", fontsize=9.0, fontname="hebo")
    p2.insert_text((360, 646), "Accuracy", fontsize=9.0, fontname="hebo")
    p2.draw_line((60, 654), (535, 654), color=(0, 0, 0), width=0.8)
    for ri, (ds, pg, ac) in enumerate([("ArXiv-2Col", "120", "96.4%"), ("IEEE-Conf", "85", "95.1%")]):
        yy = 672 + ri * 18
        p2.insert_text((70, yy), ds, fontsize=9.0, fontname="helv")
        p2.insert_text((230, yy), pg, fontsize=9.0, fontname="helv")
        p2.insert_text((360, yy), ac, fontsize=9.0, fontname="helv")
    p2.draw_line((60, 706), (535, 706), color=(0, 0, 0), width=1.0)

    # Page 3: Continuation of Table 2 + Conclusion + References
    p3 = doc1.new_page(width=pw, height=ph)
    add_hf(p3, 144)
    p3.insert_text((60, 72), "Table 2 (continued): Detailed per-dataset ablation results.", fontsize=9.5, fontname="hebo")
    p3.draw_line((60, 81), (535, 81), color=(0, 0, 0), width=1.0)
    p3.insert_text((70, 98), "Dataset", fontsize=9.0, fontname="hebo")
    p3.insert_text((230, 98), "Pages", fontsize=9.0, fontname="hebo")
    p3.insert_text((360, 98), "Accuracy", fontsize=9.0, fontname="hebo")
    p3.draw_line((60, 106), (535, 106), color=(0, 0, 0), width=0.8)
    for ri, (ds, pg, ac) in enumerate([("Springer-Mix", "94", "94.8%"), ("CNKI-Zh", "60", "93.9%")]):
        yy = 124 + ri * 18
        p3.insert_text((70, yy), ds, fontsize=9.0, fontname="helv")
        p3.insert_text((230, yy), pg, fontsize=9.0, fontname="helv")
        p3.insert_text((360, yy), ac, fontsize=9.0, fontname="helv")
    p3.draw_line((60, 158), (535, 158), color=(0, 0, 0), width=1.0)

    p3.insert_text((55, 205), "3 Conclusion", fontsize=11.5, fontname="hebo")
    p3.insert_text((55, 224), "Our deterministic pipeline achieves high fidelity and transparent provenance.", fontsize=9.5, fontname="helv")

    p3.insert_text((55, 265), "References", fontsize=11.5, fontname="hebo")
    p3.insert_text((55, 285), "[1] A. Smith and B. Doe. Layout Analysis for Scholarly PDFs. JSDI, 2023.", fontsize=9.0, fontname="helv")
    p3.insert_text((55, 304), "[2] C. Wang. Table Structure Recovery in Booktabs Papers. Proc. DocAI, 2024.", fontsize=9.0, fontname="helv")

    f1 = fx_dir / "01_two_column_paper.pdf"
    doc1.save(str(f1))
    doc1.close()
    paths["two_column_paper"] = f1

    # ------------------------------------------------------------------
    # Fixture 2: Encrypted Password-Locked PDF
    # ------------------------------------------------------------------
    doc2 = pymupdf.open()
    p = doc2.new_page()
    p.insert_text((72, 100), "Confidential manuscript content.", fontsize=12)
    f2 = fx_dir / "02_encrypted_locked.pdf"
    doc2.save(
        str(f2),
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        owner_pw="owner_secret_123",
        user_pw="user_secret_123",
    )
    doc2.close()
    paths["encrypted_locked"] = f2

    # ------------------------------------------------------------------
    # Fixture 3: Scanned / Image-Only PDF (zero text layer)
    # ------------------------------------------------------------------
    doc3 = pymupdf.open()
    p = doc3.new_page(width=595, height=842)
    buf3 = io.BytesIO()
    im3 = Image.new("RGB", (500, 700), color=(248, 248, 244))
    im3.save(buf3, format="PNG")
    p.insert_image(pymupdf.Rect(20, 20, 575, 822), stream=buf3.getvalue())
    f3 = fx_dir / "03_scanned_image_only.pdf"
    doc3.save(str(f3))
    doc3.close()
    paths["scanned_image_only"] = f3

    # ------------------------------------------------------------------
    # Fixture 4: Garbled Math / CID / Replacement Character PDF
    # ------------------------------------------------------------------
    doc4 = pymupdf.open()
    p = doc4.new_page(width=595, height=842)
    p.insert_text((55, 80), "Garbled Font Encoding Stress Test", fontsize=14, fontname="hebo")
    p.insert_text((55, 120), "1 Methods", fontsize=11, fontname="hebo")
    p.insert_text((55, 145), "The objective function suffers broken ToUnicode mappings below:", fontsize=10, fontname="helv")
    p.insert_text((70, 180), "J(x) = (cid:12)(cid:45) + (cid:88) * x   (1)", fontsize=10, fontname="helv")
    f4 = fx_dir / "04_garbled_math.pdf"
    doc4.save(str(f4))
    doc4.close()
    paths["garbled_math"] = f4

    # ------------------------------------------------------------------
    # Fixture 5: Image-Only Table PDF
    # ------------------------------------------------------------------
    doc5 = pymupdf.open()
    p = doc5.new_page(width=595, height=842)
    p.insert_text((55, 80), "Paper With Embedded Raster Table", fontsize=14, fontname="hebo")
    p.insert_text((55, 130), "Table 1: Experimental measurements stored only as a screenshot image.", fontsize=9.5, fontname="hebo")
    buf5 = io.BytesIO()
    im5 = Image.new("RGB", (400, 140), color=(240, 240, 240))
    im5.save(buf5, format="PNG")
    p.insert_image(pymupdf.Rect(55, 145, 485, 290), stream=buf5.getvalue())
    f5 = fx_dir / "05_image_table.pdf"
    doc5.save(str(f5))
    doc5.close()
    paths["image_table"] = f5

    # ------------------------------------------------------------------
    # Fixture 6: Bilingual Chinese + English Paper (cross-page 表1 / 表1（续）)
    # ------------------------------------------------------------------
    doc6 = pymupdf.open()
    p6_1 = doc6.new_page(width=595, height=842)
    p6_1.insert_text((55, 75), "面向科研文献的版面解析方法研究", fontsize=14, fontname="china-ss")
    p6_1.insert_text((55, 110), "摘要", fontsize=11, fontname="china-ss")
    p6_1.insert_text((55, 130), "本文提出一种可回溯定位的科研PDF结构化解析流程，支持多栏与跨页续表。", fontsize=9.5, fontname="china-ss")
    p6_1.insert_text((55, 165), "1 引言", fontsize=11, fontname="china-ss")
    p6_1.insert_text((55, 185), "科研论文解析对文献阅读与实验数据复用具有重要价值。", fontsize=9.5, fontname="china-ss")
    p6_1.insert_text((55, 630), "表1 不同模型在中文科研文献上的对比结果", fontsize=9.5, fontname="china-ss")
    p6_1.draw_line((55, 640), (520, 640), color=(0, 0, 0), width=1.0)
    p6_1.insert_text((65, 656), "模型", fontsize=9.0, fontname="china-ss")
    p6_1.insert_text((240, 656), "准确率", fontsize=9.0, fontname="china-ss")
    p6_1.insert_text((390, 656), "召回率", fontsize=9.0, fontname="china-ss")
    p6_1.draw_line((55, 664), (520, 664), color=(0, 0, 0), width=0.8)
    p6_1.insert_text((65, 682), "Baseline", fontsize=9.0, fontname="helv")
    p6_1.insert_text((240, 682), "72.1%", fontsize=9.0, fontname="helv")
    p6_1.insert_text((390, 682), "70.5%", fontsize=9.0, fontname="helv")
    p6_1.draw_line((55, 694), (520, 694), color=(0, 0, 0), width=1.0)

    p6_2 = doc6.new_page(width=595, height=842)
    p6_2.insert_text((55, 72), "表1（续） 不同模型在中文科研文献上的对比结果", fontsize=9.5, fontname="china-ss")
    p6_2.draw_line((55, 82), (520, 82), color=(0, 0, 0), width=1.0)
    p6_2.insert_text((65, 98), "模型", fontsize=9.0, fontname="china-ss")
    p6_2.insert_text((240, 98), "准确率", fontsize=9.0, fontname="china-ss")
    p6_2.insert_text((390, 98), "召回率", fontsize=9.0, fontname="china-ss")
    p6_2.draw_line((55, 106), (520, 106), color=(0, 0, 0), width=0.8)
    p6_2.insert_text((65, 124), "SkillParser", fontsize=9.0, fontname="helv")
    p6_2.insert_text((240, 124), "95.6%", fontsize=9.0, fontname="helv")
    p6_2.insert_text((390, 124), "94.9%", fontsize=9.0, fontname="helv")
    p6_2.draw_line((55, 136), (520, 136), color=(0, 0, 0), width=1.0)
    p6_2.insert_text((55, 185), "参考文献", fontsize=11, fontname="china-ss")
    p6_2.insert_text((55, 206), "[1] 张三, 李四. 科研文档智能解析综述. 计算机学报, 2024.", fontsize=9.0, fontname="china-ss")

    f6 = fx_dir / "06_chinese_bilingual.pdf"
    doc6.save(str(f6))
    doc6.close()
    paths["chinese_bilingual"] = f6

    # ------------------------------------------------------------------
    # Fixture 7: IEEE/arXiv Real-World Adversarial Stress Test
    #   - Rotated vertical arXiv side-margin stamp along left margin
    #   - 24pt IEEE drop-cap on line 1 of Section I (must NOT turn line 1 into subscript!)
    #   - Tight 14pt two-column gutter (must NOT fuse left & right columns!)
    #   - Symbol PUA (\uf0b1 -> ±, \uf0a3 -> ≤, \uf061 -> α) + Math Alphanumeric 𝑥 -> x
    #     (must decode cleanly with status='completed' and ZERO false GARBLED_SPAN!)
    #   - IEEE Roman numeral cross-page table: TABLE I -> TABLE I (continued)
    # ------------------------------------------------------------------
    doc7 = pymupdf.open()
    p7_1 = doc7.new_page(width=pw, height=ph)
    # Rotated 90-degree vertical arXiv stamp in extreme left margin (x ~ 18)
    p7_1.insert_text(
        (20, 620),
        "arXiv:2501.01234v2 [cs.CL] 12 Jan 2025",
        fontsize=8.0,
        fontname="helv",
        rotate=90,
    )
    p7_1.insert_text((55, 34), "IEEE TRANSACTIONS ON DOCUMENT INTELLIGENCE, VOL. 42, 2025", fontsize=7.8, fontname="helv")
    p7_1.insert_text((55, 76), "Robust Scientific Parsing Under Tight Gutters and Drop-Caps", fontsize=14.0, fontname="hebo")
    p7_1.insert_text((55, 102), "Abstract: We benchmark gutter-safe layout reconstruction and Symbol decoding.", fontsize=9.2, fontname="helv")

    # Tight 14pt central gutter: left col x=45..290, right col x=304..549 (gap = 14pt!)
    p7_1.insert_text((45, 145), "I. INTRODUCTION", fontsize=10.5, fontname="hebo")
    # Oversized 22pt drop-cap "I" on line 1, body prose at 9.5pt
    p7_1.insert_text((45, 174), "I", fontsize=22.0, fontname="hebo")
    p7_1.insert_text((56, 165), "N tight two-column IEEE manuscripts, TIGHT_LEFT_1", fontsize=9.5, fontname="helv")
    p7_1.insert_text((56, 179), "drop caps and narrow 14pt gutters break naive", fontsize=9.5, fontname="helv")
    p7_1.insert_text((45, 193), "line mergers. TIGHT_LEFT_2 Here error stays", fontsize=9.5, fontname="helv")
    # Include Symbol font Greek/math operators inside narrow left column
    p7_1.insert_text((45, 208), "within ", fontsize=9.5, fontname="helv")
    p7_1.insert_text((76, 208), "a", fontsize=9.5, fontname="symb")
    p7_1.insert_text((84, 208), "\xa3", fontsize=9.5, fontname="symb")
    p7_1.insert_text((93, 208), "0.05", fontsize=9.5, fontname="helv")
    p7_1.insert_text((114, 208), "\xb1", fontsize=9.5, fontname="symb")
    p7_1.insert_text((122, 208), "0.01 for variable x.", fontsize=9.5, fontname="helv")
    p7_1.insert_text((45, 224), "TIGHT_LEFT_3 Left column continues cleanly.", fontsize=9.5, fontname="helv")

    p7_1.insert_text((304, 145), "II. EVALUATION", fontsize=10.5, fontname="hebo")
    p7_1.insert_text((304, 165), "TIGHT_RIGHT_1 Right column begins cleanly across", fontsize=9.5, fontname="helv")
    p7_1.insert_text((304, 179), "the 14pt central gutter without horizontal fusion.", fontsize=9.5, fontname="helv")
    p7_1.insert_text((304, 193), "TIGHT_RIGHT_2 Cross-page Roman tables follow.", fontsize=9.5, fontname="helv")
    p7_1.insert_text((304, 208), "TIGHT_RIGHT_3 Verified without false downgrades.", fontsize=9.5, fontname="helv")
    p7_1.insert_text((304, 224), "TIGHT_RIGHT_4 End of right column on page one.", fontsize=9.5, fontname="helv")

    # Bottom of page 1: IEEE Roman TABLE I
    p7_1.insert_text((60, 625), "TABLE I: IEEE Roman Numeral Benchmark", fontsize=9.5, fontname="hebo")
    p7_1.draw_line((60, 634), (535, 634), color=(0, 0, 0), width=1.0)
    p7_1.insert_text((70, 650), "System", fontsize=9.0, fontname="hebo")
    p7_1.insert_text((250, 650), "Order (%)", fontsize=9.0, fontname="hebo")
    p7_1.insert_text((400, 650), "Table F1", fontsize=9.0, fontname="hebo")
    p7_1.draw_line((60, 658), (535, 658), color=(0, 0, 0), width=0.8)
    p7_1.insert_text((70, 676), "BaseLine", fontsize=9.0, fontname="helv")
    p7_1.insert_text((250, 676), "68.0", fontsize=9.0, fontname="helv")
    p7_1.insert_text((400, 676), "62.4", fontsize=9.0, fontname="helv")
    p7_1.draw_line((60, 688), (535, 688), color=(0, 0, 0), width=1.0)

    # Page 2: Continuation TABLE I (continued)
    p7_2 = doc7.new_page(width=pw, height=ph)
    p7_2.insert_text((55, 34), "IEEE TRANSACTIONS ON DOCUMENT INTELLIGENCE, VOL. 42, 2025", fontsize=7.8, fontname="helv")
    p7_2.insert_text((60, 72), "TABLE I (continued): IEEE Roman Numeral Benchmark", fontsize=9.5, fontname="hebo")
    p7_2.draw_line((60, 81), (535, 81), color=(0, 0, 0), width=1.0)
    p7_2.insert_text((70, 97), "System", fontsize=9.0, fontname="hebo")
    p7_2.insert_text((250, 97), "Order (%)", fontsize=9.0, fontname="hebo")
    p7_2.insert_text((400, 97), "Table F1", fontsize=9.0, fontname="hebo")
    p7_2.draw_line((60, 105), (535, 105), color=(0, 0, 0), width=0.8)
    p7_2.insert_text((70, 123), "Skill-v2", fontsize=9.0, fontname="helv")
    p7_2.insert_text((250, 123), "99.4", fontsize=9.0, fontname="helv")
    p7_2.insert_text((400, 123), "96.8", fontsize=9.0, fontname="helv")
    p7_2.draw_line((60, 135), (535, 135), color=(0, 0, 0), width=1.0)

    f7 = fx_dir / "07_ieee_arxiv_stress.pdf"
    doc7.save(str(f7))
    doc7.close()
    paths["ieee_arxiv_stress"] = f7

    return paths


def _naive_baseline_extract(pdf_path: Path) -> str:
    """Naive baseline simulating a base Agent dumping lines sorted purely by Y coordinate."""
    pymupdf = import_pymupdf()
    doc = pymupdf.open(str(pdf_path))
    try:
        if doc.is_encrypted and not doc.authenticate(""):
            return ""
        chunks: List[str] = []
        for page in doc:
            # Sort all spans/lines strictly top-to-bottom ignoring column gutters (classic naive failure)
            pdict = page.get_text("dict")
            all_lines = []
            for b in pdict.get("blocks", []):
                if b.get("type") == 0:
                    for ln in b.get("lines", []):
                        txt = "".join(s.get("text", "") for s in ln.get("spans", [])).strip()
                        if txt:
                            all_lines.append((round(ln["bbox"][1], 1), round(ln["bbox"][0], 1), txt))
            all_lines.sort()
            chunks.append("\n".join(t for _, _, t in all_lines))
        return "\n\n".join(chunks)
    finally:
        doc.close()


def _check_ordered_markers(text: str, markers: List[str]) -> Tuple[int, int]:
    """Count pairwise ordering accuracy of ground-truth reading markers in text."""
    positions = [text.find(m) for m in markers]
    total_pairs = 0
    correct_pairs = 0
    for i in range(len(positions)):
        for j in range(i + 1, len(positions)):
            total_pairs += 1
            if positions[i] >= 0 and positions[j] >= 0 and positions[i] < positions[j]:
                correct_pairs += 1
    return correct_pairs, total_pairs


def run_ablation(work_dir: str) -> Dict[str, Any]:
    """Run full local synthetic validation & baseline-vs-skill ablation."""
    wdir = Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)
    fixtures = _build_synthetic_fixtures(wdir)

    results: Dict[str, Any] = {"fixtures": {}, "summary": {}}

    # --- Fixture 1: Two-Column Mixed Academic Paper ---
    out1 = wdir / "out_01_two_col"
    doc1 = parse_pdf(str(fixtures["two_column_paper"]), str(out1))
    qa1 = audit_parsed_document(doc1)
    naive1 = _naive_baseline_extract(fixtures["two_column_paper"])
    skill_md1 = (out1 / "document.md").read_text(encoding="utf-8")

    gt_markers = [
        "LEFT_MARKER_A1",
        "LEFT_MARKER_A2",
        "RIGHT_MARKER_B1",
        "RIGHT_MARKER_B2",
        "PAGE2_LEFT_MARKER",
        "PAGE2_RIGHT_MARKER",
    ]
    naive_ok, total_p = _check_ordered_markers(naive1, gt_markers)
    skill_ok, _ = _check_ordered_markers(skill_md1, gt_markers)

    # Check header/footer bleed
    naive_hf_bleed = "Journal of Scientific Document Intelligence" in naive1
    skill_body_text = "\n".join(b["text"] for b in doc1["blocks"])
    skill_hf_bleed = "Journal of Scientific Document Intelligence" in skill_body_text

    # Check cross-column hyphen stitching ("interleav-" + "ing" -> "interleaving")
    skill_dehyphen = "interleaving adjacent columns" in skill_md1
    naive_dehyphen = "interleaving adjacent columns" in naive1

    # Check formula sub/superscript & Symbol α/β restoration
    eq_texts = " | ".join(f["reconstructed_text"] for f in doc1["formulas"])
    skill_formula_ok = ("_{tot}" in eq_texts) and ("^{2}" in eq_texts) and ("α" in eq_texts) and ("β" in eq_texts) and ("^{-5}" in eq_texts)
    naive_formula_ok = ("_{tot}" in naive1) and ("^{2}" in naive1) and ("α" in naive1)

    # Check Table 1 spanning header & Table 2 cross-page continuation merge
    t1 = next((t for t in doc1["tables"] if "Table 1" in t.get("caption", "")), None)
    t2 = next((t for t in doc1["tables"] if "Table 2" in t.get("caption", "")), None)
    t1_span_ok = bool(t1 and 'colspan="2"' in t1["html"] and 'rowspan="2"' in t1["html"] and t1["col_count"] == 5)
    t2_merge_ok = bool(t2 and t2["is_continuation_merged"] and t2["pages"] == [2, 3] and t2["row_count"] == 5)

    # Test Harbor result.json packaging contract (including auto-population of missing contract keys & --export-md)
    mock_case = {
        "case_id": "synthetic_case_01",
        "output_contract": {
            "required_fields": [
                "case_id",
                "status",
                "summary",
                "extracted_tables",
                "formulas",
                "sections",
                "full_text_markdown",
                "sources",
                "uncertainty",
            ]
        },
    }
    mock_case_path = wdir / "mock_case.json"
    mock_case_path.write_text(json.dumps(mock_case, indent=2), encoding="utf-8")
    mock_draft_path = wdir / "mock_draft.json"
    mock_draft_path.write_text(
        json.dumps(
            {
                "summary": "Parsed synthetic two-column paper.",
                "extracted_tables": [t["table_id"] for t in doc1["tables"]],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    mock_export_md = wdir / "mock_exported_report.md"
    pkg1 = package_harbor_result(
        str(mock_case_path),
        str(out1 / "parsed_document.json"),
        str(mock_draft_path),
        str(wdir / "mock_result.json"),
        export_md_path=str(mock_export_md),
    )
    exported_md_ok = mock_export_md.is_file() and "## 5. Reading-Order Full Text" in mock_export_md.read_text(encoding="utf-8")
    qa_auto_written = (out1 / "qa_report.json").is_file()

    results["fixtures"]["01_two_column_paper"] = {
        "baseline_reading_order_pairs": f"{naive_ok}/{total_p}",
        "skill_reading_order_pairs": f"{skill_ok}/{total_p}",
        "baseline_header_bleed": naive_hf_bleed,
        "skill_header_bleed": skill_hf_bleed,
        "headers_footers_isolated": len(doc1["headers_footers"]),
        "baseline_cross_col_dehyphen": naive_dehyphen,
        "skill_cross_col_dehyphen": skill_dehyphen,
        "baseline_formula_fidelity": naive_formula_ok,
        "skill_formula_fidelity": skill_formula_ok,
        "formulas_found": len(doc1["formulas"]),
        "table1_spanning_header_ok": t1_span_ok,
        "table2_cross_page_merged_ok": t2_merge_ok,
        "footnotes_isolated": len(doc1["footnotes"]),
        "figures_found": len(doc1["figures"]),
        "references_found": len(doc1["references"]),
        "provenance_coverage": doc1["quality_metrics"]["provenance_coverage"],
        "qa_overall": qa1["overall"],
        "qa_auto_written": qa_auto_written,
        "harbor_package_valid": pkg1["valid"],
        "auto_populated_contract_fields": pkg1["auto_populated_fields"],
        "exported_markdown_ok": exported_md_ok,
    }

    # --- Fixture 2: Encrypted Locked PDF ---
    doc2 = parse_pdf(str(fixtures["encrypted_locked"]), str(wdir / "out_02_encrypted"))
    codes2 = [a["code"] for a in doc2["anomalies_and_uncertainties"]]
    results["fixtures"]["02_encrypted_locked"] = {
        "status": doc2["status"],
        "detected_encrypted": "ENCRYPTED_PDF" in codes2,
        "passed": doc2["status"] == "refused" and "ENCRYPTED_PDF" in codes2,
    }

    # --- Fixture 3: Scanned Image-Only PDF ---
    doc3 = parse_pdf(str(fixtures["scanned_image_only"]), str(wdir / "out_03_scanned"))
    codes3 = [a["code"] for a in doc3["anomalies_and_uncertainties"]]
    results["fixtures"]["03_scanned_image_only"] = {
        "status": doc3["status"],
        "anomalies": codes3,
        "passed": (doc3["status"] == "unverifiable" and "SCANNED_NO_TEXT_LAYER" in codes3)
        or bool(doc3["source"].get("ocr_backend_used")),
    }

    # --- Fixture 4: Garbled Math / CID Font PDF ---
    doc4 = parse_pdf(str(fixtures["garbled_math"]), str(wdir / "out_04_garbled"))
    codes4 = [a["code"] for a in doc4["anomalies_and_uncertainties"]]
    results["fixtures"]["04_garbled_math"] = {
        "status": doc4["status"],
        "anomalies": codes4,
        "passed": doc4["status"] == "partial" and "GARBLED_SPAN_DETECTED" in codes4,
    }

    # --- Fixture 5: Image-Only Table PDF ---
    doc5 = parse_pdf(str(fixtures["image_table"]), str(wdir / "out_05_image_table"))
    codes5 = [a["code"] for a in doc5["anomalies_and_uncertainties"]]
    results["fixtures"]["05_image_table"] = {
        "status": doc5["status"],
        "anomalies": codes5,
        "passed": doc5["status"] == "partial" and "IMAGE_TABLE_DETECTED" in codes5,
    }

    # --- Fixture 6: Bilingual Chinese + English Paper ---
    doc6 = parse_pdf(str(fixtures["chinese_bilingual"]), str(wdir / "out_06_chinese"))
    t6 = doc6["tables"][0] if doc6["tables"] else None
    t6_ok = bool(t6 and t6["is_continuation_merged"] and t6["pages"] == [1, 2] and t6["row_count"] == 3)
    results["fixtures"]["06_chinese_bilingual"] = {
        "status": doc6["status"],
        "sections_count": len(doc6["sections"]),
        "references_count": len(doc6["references"]),
        "table_zh_merged_ok": t6_ok,
        "passed": t6_ok and len(doc6["sections"]) >= 3 and len(doc6["references"]) >= 1,
    }

    # --- Fixture 7: IEEE/arXiv Stress Test (side-margin stamp, drop-cap, 14pt gutter, Symbol PUA, Roman Table I) ---
    out7 = wdir / "out_07_ieee_arxiv"
    doc7 = parse_pdf(str(fixtures["ieee_arxiv_stress"]), str(out7))
    md7 = (out7 / "document.md").read_text(encoding="utf-8")
    naive7 = _naive_baseline_extract(fixtures["ieee_arxiv_stress"])
    gt7 = ["TIGHT_LEFT_1", "TIGHT_LEFT_2", "TIGHT_LEFT_3", "TIGHT_RIGHT_1", "TIGHT_RIGHT_2", "TIGHT_RIGHT_3", "TIGHT_RIGHT_4"]
    naive7_ok, total7 = _check_ordered_markers(naive7, gt7)
    skill7_ok, _ = _check_ordered_markers(md7, gt7)
    body7 = "\n".join(b["text"] for b in doc7["blocks"])
    stamp_isolated = (
        "arXiv:2501.01234v2" not in body7
        and any(h.get("zone") == "side_margin" and "arXiv:2501.01234v2" in h.get("text", "") for h in doc7["headers_footers"])
    )
    dropcap_safe = "_{N tight" not in body7 and "TIGHT_LEFT_1" in body7 and "_{" not in next((b["text"] for b in doc7["blocks"] if "TIGHT_LEFT_1" in b["text"]), "")
    rules = load_rules()
    pua_sample = normalize_text("\uf061 \uf0a3 0.05 \uf0b1 0.01, \U0001d465", rules.get("ligature_map"), rules.get("symbol_pua_map"))
    pua_g_cnt, _, _ = count_garbled(pua_sample, rules.get("symbol_pua_map"))
    pua_decoded = ("α" in body7 and "≤" in body7 and "±" in body7) and (pua_sample == "α ≤ 0.05 ± 0.01, x" and pua_g_cnt == 0)
    no_false_downgrade = (doc7["status"] == "completed")
    year_not_page_num = all(str(b.get("printed_page")) != "2025" for b in doc7["blocks"])
    t7 = doc7["tables"][0] if doc7["tables"] else None
    roman_table_merged = bool(t7 and t7["is_continuation_merged"] and t7["pages"] == [1, 2] and t7["row_count"] == 3)

    results["fixtures"]["07_ieee_arxiv_stress"] = {
        "status": doc7["status"],
        "baseline_reading_order_pairs": f"{naive7_ok}/{total7}",
        "skill_reading_order_pairs": f"{skill7_ok}/{total7}",
        "side_margin_stamp_isolated": stamp_isolated,
        "dropcap_safe": dropcap_safe,
        "symbol_pua_decoded": pua_decoded,
        "year_not_mistaken_for_page": year_not_page_num,
        "roman_table_merged_ok": roman_table_merged,
        "no_false_status_downgrade": no_false_downgrade,
        "passed": (
            skill7_ok == total7
            and stamp_isolated
            and dropcap_safe
            and pua_decoded
            and year_not_page_num
            and roman_table_merged
            and no_false_downgrade
        ),
    }

    all_passed = (
        skill_ok == total_p
        and not skill_hf_bleed
        and skill_dehyphen
        and skill_formula_ok
        and t1_span_ok
        and t2_merge_ok
        and pkg1["valid"]
        and exported_md_ok
        and qa_auto_written
        and qa1["overall"] in ("pass", "pass_with_warnings")
        and results["fixtures"]["02_encrypted_locked"]["passed"]
        and results["fixtures"]["03_scanned_image_only"]["passed"]
        and results["fixtures"]["04_garbled_math"]["passed"]
        and results["fixtures"]["05_image_table"]["passed"]
        and results["fixtures"]["06_chinese_bilingual"]["passed"]
        and results["fixtures"]["07_ieee_arxiv_stress"]["passed"]
    )
    results["summary"] = {
        "all_checks_passed": all_passed,
        "note": "Local synthetic benchmark verification only (not platform hidden cases).",
    }

    (wdir / "ablation_report.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Harbor hygiene verifier and local ablation runner.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_hyg = sub.add_parser("hygiene", help="Verify Harbor text-only submission hygiene")
    p_hyg.add_argument("--dir", required=True, help="Submission directory to check")

    p_abl = sub.add_parser("ablation", help="Run reproducible local synthetic baseline-vs-skill ablation")
    p_abl.add_argument("--work-dir", required=True, help="Temporary directory OUTSIDE submission folder for synthetic PDFs and logs")

    args = parser.parse_args()
    if args.cmd == "hygiene":
        rep = check_hygiene(args.dir)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["passed"] else 1
    if args.cmd == "ablation":
        rep = run_ablation(args.work_dir)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["summary"]["all_checks_passed"] else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
