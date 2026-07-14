"""Med Help - parse drug product monographs into SQLite (JSON + Markdown).

Usage:
    python main.py parse <path/to/monograph.pdf>   Parse one PDF and store it
    python main.py scan                            Parse all PDFs in this folder not yet stored
    python main.py fetch <drug name or DIN>        Download a monograph from Health Canada, parse, store
    python main.py list                            Show what is in the database
"""
import argparse
import sys
from pathlib import Path

import database
import fetcher
import pdf_parser

PROJECT_DIR = Path(__file__).parent


def process_pdf(pdf_path: Path, source: str = "local",
                din: str | None = None, brand_name: str | None = None) -> None:
    print(f"Parsing {pdf_path.name} (this can take a minute)...")
    json_text, markdown = pdf_parser.parse_pdf(pdf_path)
    database.save_document(
        filename=pdf_path.name,
        pdf_path=str(pdf_path),
        json_text=json_text,
        markdown=markdown,
        source=source,
        din=din,
        brand_name=brand_name,
    )
    print(f"Stored {pdf_path.name}: {len(json_text):,} bytes JSON, {len(markdown):,} bytes Markdown.")


def cmd_parse(args) -> None:
    pdf_path = Path(args.pdf).expanduser().resolve()
    if not pdf_path.exists():
        sys.exit(f"File not found: {pdf_path}")
    process_pdf(pdf_path)


def cmd_scan(args) -> None:
    pdfs = sorted(PROJECT_DIR.glob("*.pdf"))
    if not pdfs:
        print("No PDFs found in the project folder.")
        return
    for pdf_path in pdfs:
        if database.is_stored(pdf_path.name) and not args.force:
            print(f"Skipping {pdf_path.name} (already stored, use --force to re-parse).")
            continue
        process_pdf(pdf_path)


def cmd_fetch(args) -> None:
    result = fetcher.fetch_monograph(args.query, PROJECT_DIR)
    if result is None:
        sys.exit(1)
    pdf_path, product = result
    process_pdf(
        pdf_path,
        source="health_canada",
        din=product["drug_identification_number"],
        brand_name=product["brand_name"],
    )


def cmd_list(args) -> None:
    rows = database.list_documents()
    if not rows:
        print("Database is empty.")
        return
    for row in rows:
        doc_id, filename, source, din, brand_name, json_bytes, md_bytes, created_at = row
        label = brand_name or "-"
        print(f"[{doc_id}] {filename}  brand={label}  din={din or '-'}  source={source}  "
              f"json={json_bytes:,}B  md={md_bytes:,}B  stored={created_at}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_parse = subparsers.add_parser("parse", help="parse one PDF and store it")
    p_parse.add_argument("pdf", help="path to the monograph PDF")
    p_parse.set_defaults(func=cmd_parse)

    p_scan = subparsers.add_parser("scan", help="parse all PDFs in the project folder")
    p_scan.add_argument("--force", action="store_true", help="re-parse PDFs already stored")
    p_scan.set_defaults(func=cmd_scan)

    p_fetch = subparsers.add_parser("fetch", help="download a monograph from Health Canada")
    p_fetch.add_argument("query", help="drug brand name or DIN")
    p_fetch.set_defaults(func=cmd_fetch)

    p_list = subparsers.add_parser("list", help="show stored documents")
    p_list.set_defaults(func=cmd_list)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
