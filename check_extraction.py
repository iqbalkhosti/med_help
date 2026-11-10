"""Check the text the AI reads against a second, independent reading of the same PDF.

Method A is the stored monograph text (built from Docling). Method B is pdfium's plain text with
running headers and footers removed. The check compares numbers, line-by-line coverage, symbols
and check marks, and looks at structure. It never decides that a difference is harmless: every
disagreement is written to a report for a person to compare with the PDF page.

Usage:
    python check_extraction.py                 # every stored monograph
    python check_extraction.py --drug lipitor  # one monograph
    python check_extraction.py --details       # also print the disagreements

Reports are saved to evals/extraction/. Result is PASS, REVIEW (usable, with items to look at)
or FAIL (do not offer this monograph).
"""
import argparse
import collections
import json
import re
from pathlib import Path

import database
import library
import monograph
import pdftext

REPORT_DIR = Path(__file__).parent / "evals" / "extraction"
NUMBER = re.compile(r"(?<![A-Za-z])\d+(?:[.,]\d+)*")
SYMBOLS = ["≥", "≤", "±", "µ", "μ", "°", "%"]
MARKS = "✓√✔"

# Fail limits. A monograph outside these is not offered at all.
MIN_NUMBER_AGREEMENT = 99.0      # % of numbers in the PDF text also present in the monograph text
MIN_PAGE_COVERAGE = 60.0         # % of a page's text lines found in the monograph text
MIN_CHARS_PER_PAGE = 200         # below this a page is probably a scan with no text layer
MIN_LINES_FOR_PAGE_CHECK = 8


def _numbers(text: str) -> collections.Counter:
    return collections.Counter(
        n.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", n) else n for n in NUMBER.findall(text)
    )


DOT_LEADER = re.compile(r"\.{4,}")  # table-of-contents lines


def check(text: str, pdf_path: str, sections: list | None = None, notes: list[str] | None = None) -> dict:
    """Compare monograph text with the PDF. Returns a report with a status and the items to review."""
    raw_pages = pdftext.page_texts(pdf_path)
    repeated = pdftext.running_lines(raw_pages)
    # Running headers, footers and table-of-contents lines are not monograph content.
    pages = [
        "\n".join(l for l in page.splitlines() if pdftext.mask_digits(l) not in repeated and not DOT_LEADER.search(l))
        for page in raw_pages
    ]
    pdf_text = "\n".join(pages)
    fail: list[str] = []
    review: list[str] = list(notes or [])

    # 1. Is there a text layer at all?
    thin = [i + 1 for i, page in enumerate(raw_pages) if len(page.strip()) < MIN_CHARS_PER_PAGE]
    if len(thin) > 0.2 * len(raw_pages):
        fail.append(f"{len(thin)} of {len(raw_pages)} pages have almost no text layer (scanned PDF?)")

    # 2. Numbers.
    ours, theirs = _numbers(text), _numbers(pdf_text)
    missing, extra = theirs - ours, ours - theirs
    total = sum(theirs.values())
    agreement = 100 * (1 - sum(missing.values()) / max(total, 1))
    if agreement < MIN_NUMBER_AGREEMENT:
        fail.append(f"only {agreement:.2f}% of the PDF's numbers are in the monograph text")
    decimals_missing = {n: c for n, c in missing.items() if "." in n}

    # 3. Coverage, page by page.
    squashed = pdftext.squash(text)
    low_pages, lines_total, lines_found, missing_lines = [], 0, 0, []
    for number, page in enumerate(pages, start=1):
        lines = [l.strip() for l in page.splitlines() if len(pdftext.squash(l)) >= 12]
        if not lines:
            continue
        found = [pdftext.squash(line) in squashed for line in lines]
        lines_total += len(lines)
        lines_found += sum(found)
        coverage = 100 * sum(found) / len(lines)
        absent = [line for line, ok in zip(lines, found) if not ok]
        missing_lines += [{"page": number, "line": line[:160]} for line in absent]
        # Pages with only a few lines left (title page, table of contents) say little either way.
        if coverage < MIN_PAGE_COVERAGE and len(lines) >= MIN_LINES_FOR_PAGE_CHECK:
            low_pages.append({"page": number, "coverage": round(coverage), "example": absent[0][:120]})
    if low_pages:
        fail.append(f"{len(low_pages)} page(s) have under {MIN_PAGE_COVERAGE:.0f}% of their text in the monograph text")

    # 4. Symbols and check marks.
    symbol_differences = {s: [text.count(s), pdf_text.count(s)] for s in SYMBOLS if text.count(s) != pdf_text.count(s)}
    marks_pdf = sum(pdf_text.count(m) for m in MARKS)
    marks_text = sum(text.count(m) for m in MARKS)
    marks_placed = len(re.findall(rf"\|\s*[{MARKS}] \w", text))
    if marks_pdf > marks_placed:
        fail.append(f"{marks_pdf} check marks in the PDF but {marks_placed} placed in rebuilt side-effect tables")
    # A 'what to do' table whose rows carry no marks at all means the marks were not recognised.
    has_action_table = re.search(r"only if severe", pdf_text, re.I) and re.search(r"in all cases", pdf_text, re.I)
    if has_action_table and not marks_placed:
        fail.append("the PDF has a 'what to do' side-effect table but no action marks were placed in it")
    leftover = sum(1 for c in text if 0xE000 <= ord(c) <= 0xF8FF)
    if leftover:
        review.append(f"{leftover} symbol-font characters could not be decoded")

    # 5. Structure.
    parts = collections.Counter(s["part"] for s in sections or [])
    if sections is not None:
        for part, label in (("professional", "health professional"), ("patient", "patient")):
            if not parts.get(part):
                fail.append(f"no {label} part was recognised (non-English or unusual layout?)")
        leaflets = sum(1 for s in sections if s["part"] == "patient" and s["breadcrumb"] == s["heading"])
        if leaflets > 1:
            fail.append(f"{leaflets} separate patient leaflets in one file (several products in one monograph)")

    # Numbers the PDF never contains are the dangerous kind (two numbers fused, a digit misread).
    # Numbers that are only repeated more often usually come from merged table cells.
    unknown = sorted(n for n in extra if n not in theirs)
    if missing:
        review.append(f"numbers in the PDF text but missing from the monograph text: {dict(missing.most_common(25))}")
    if unknown:
        review.append(f"numbers in the monograph text that the PDF text does not contain: {unknown[:25]}")
    if symbol_differences:
        review.append(f"symbol counts differ: {symbol_differences}")

    return {
        "status": "FAIL" if fail else ("REVIEW" if review else "PASS"),
        "fail": fail,
        "review": review,
        "pages": len(raw_pages),
        "numbers_in_pdf": total,
        "number_agreement_pct": round(agreement, 2),
        "numbers_missing": dict(missing.most_common()),
        "numbers_not_in_pdf": unknown,
        "numbers_repeated_more": sum(extra.values()) - sum(extra[n] for n in unknown),
        "decimals_missing": decimals_missing,
        "line_coverage_pct": round(100 * lines_found / max(lines_total, 1), 1),
        "low_pages": low_pages,
        "missing_lines": missing_lines,
        "symbol_differences": symbol_differences,
        "check_marks": {"pdf": marks_pdf, "text": marks_text, "placed": marks_placed},
        "sections_by_part": dict(parts),
    }


def check_document(doc) -> dict:
    sections = database.get_sections(doc["id"])
    # The same sections the AI is given (the table of contents is left out there too), without the
    # breadcrumb line, which repeats section numbers.
    text = "\n\n".join(
        f"## {s['heading']}\n\n{s['content']}" for s in sections if s["heading"].lower() != "table of contents"
    )
    notes = json.loads(doc["review_notes"] or "[]") if "review_notes" in doc.keys() else []
    report = check(text, doc["pdf_path"], sections, notes)
    report.update(document=doc["filename"], brand_name=doc["brand_name"])
    return report


def save_report(doc, report: dict) -> None:
    """Record the result on the document and write the full report to evals/extraction/."""
    database.update_document_metadata(doc["id"], gate_status=report["status"])
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    (REPORT_DIR / f"{Path(doc['filename']).stem}.json").write_text(json.dumps(report, indent=1, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--drug", help="brand, ingredient, filename or id; default is every monograph")
    parser.add_argument("--details", action="store_true", help="print the items to review")
    args = parser.parse_args()

    docs = library.resolve_drug(args.drug) if args.drug else database.all_documents(include_duplicates=False)
    for doc in docs:
        if not Path(doc["pdf_path"]).exists():
            print(f"{doc['brand_name']:<20} PDF missing at {doc['pdf_path']}")
            continue
        report = check_document(doc)
        save_report(doc, report)
        marks = report["check_marks"]
        print(f"{report['status']:<6} {doc['brand_name'][:20]:<20} numbers {report['number_agreement_pct']:>6}%  "
              f"lines {report['line_coverage_pct']:>5}%  low pages {len(report['low_pages']):>2}  "
              f"marks {marks['placed']}/{marks['pdf']}  to review {len(report['review']):>2}")
        for reason in report["fail"]:
            print(f"         FAIL: {reason}")
        if args.details:
            for item in report["review"]:
                print(f"         review: {item}")
            for number, count in list(report["decimals_missing"].items())[:12]:
                print(f"         decimal {number} missing {count}x")
            for page in report["low_pages"]:
                print(f"         page {page['page']}: {page['coverage']}% e.g. {page['example']!r}")


if __name__ == "__main__":
    main()
