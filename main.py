"""Drug Navigator - parse drug product monographs into SQLite and answer questions about them.

Usage:
    python main.py parse <path/to/monograph.pdf>   Parse one PDF and store it
    python main.py scan                            Parse all PDFs in this folder not yet stored
    python main.py fetch <drug name or DIN>        Download a monograph from Health Canada, parse, store
    python main.py index                           (Re)build sections, names and duplicate flags
    python main.py build-library                   Import the fixed launch list from Health Canada and check it
    python main.py add-to-site <DIN or name>       Add a product to the website's list
    python main.py list                            Show what is in the database
    python main.py ask "<question>" [--drug NAME]  Answer a question from a monograph, with citations
    python main.py usage                           Show API spending against your budget
"""
import argparse
import json
import sys
from pathlib import Path

import anthropic

import database
import fetcher
import library
import qa

PROJECT_DIR = Path(__file__).parent


def process_pdf(pdf_path: Path, source: str = "local",
                din: str | None = None, brand_name: str | None = None) -> None:
    print(f"Parsing {pdf_path.name} (this can take a minute)...")
    doc_id = library.ingest_pdf(pdf_path, source=source, din=din, brand_name=brand_name)
    doc = database.get_document(doc_id)
    if doc["filename"] != pdf_path.name:
        print(f"Note: {pdf_path.name} has the same content as {doc['filename']}; questions will use that copy.")
    print(f"Stored {pdf_path.name}: {len(doc['json']):,} bytes JSON, {len(doc['markdown']):,} bytes Markdown.")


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


def cmd_build_library(args) -> None:
    """Import every product in launch_library.json by DIN, then run the extraction check on it."""
    import check_extraction

    problems = []
    for entry in library.launch_products():
        din = entry["din"]
        try:
            doc_id, product = library.import_from_health_canada(din, PROJECT_DIR, progress=lambda m: print(f"  {m}"))
        except (LookupError, OSError) as error:
            problems.append(f"DIN {din}: {error}")
            print(f"FAILED DIN {din}: {error}")
            continue
        if entry["expect_brand"].upper() not in " ".join(product["brand_name"].upper().split()):
            problems.append(f"DIN {din} is {product['brand_name']}, but the list expects {entry['expect_brand']}")
        if product["status"] != "Marketed":
            problems.append(f"{product['brand_name']} (DIN {din}) has Health Canada status {product['status']!r}")
        doc = database.get_document(doc_id)
        report = check_extraction.check_document(doc)
        check_extraction.save_report(doc, report)
        print(f"{report['status']:<6} {product['brand_name']:<24} DIN {din}  {doc['filename']}  dated {product['version_date']}  "
              f"numbers {report['number_agreement_pct']}%  marks {report['check_marks']['placed']}/{report['check_marks']['pdf']}  "
              f"to review {len(report['review'])}")
        for reason in report["fail"]:
            print(f"         FAIL: {reason}")
    offered = library.offered()
    print(f"\n{len(offered)} of {len(library.launch_products())} monographs are offered in the app: "
          + ", ".join(row["brand_name"] for row in offered))
    for problem in problems:
        print(f"PROBLEM: {problem}")


def cmd_add_to_site(args) -> None:
    """Add a product to the list the website offers, if its monograph passes the extraction check."""
    if not args.query.isdigit():
        total, products = fetcher.find_products(args.query)
        if not products:
            sys.exit(f"Health Canada has no product called {args.query!r}.")
        print(f"{total} product(s) match. Run this again with the DIN you want (strengths of a brand share one monograph):")
        for p in products:
            print(f"  {p['din']}  {p['brand_name']:<34} {p['company']}{'' if p['marketed'] else '  (no longer sold)'}")
        return
    import check_extraction

    din = args.query.zfill(8)
    if din in library.launch_dins():
        sys.exit("That product is already on the website's list.")
    try:
        doc_id, product = library.import_from_health_canada(din, PROJECT_DIR, progress=print)
    except LookupError as error:
        sys.exit(str(error))
    doc = database.get_document(doc_id)
    if doc["din"] in library.launch_dins() and doc["din"] != din:
        sys.exit(f"That product shares its monograph with {doc['brand_name']}, which is already on the list.")
    report = check_extraction.check_document(doc)
    check_extraction.save_report(doc, report)
    if report["status"] == "FAIL":
        sys.exit(f"{doc['brand_name']} did not pass the extraction check, so it was not added:\n  - " + "\n  - ".join(report["fail"]))
    listing = json.loads(library.LAUNCH_FILE.read_text())
    listing["products"].append({"group": "Added later", "din": din, "expect_brand": " ".join(product["brand_name"].split())})
    library.LAUNCH_FILE.write_text(json.dumps(listing, indent=2, ensure_ascii=False) + "\n")
    print(f"{doc['brand_name']} passed and is on the list, with {len(report['review'])} item(s) for you to check against the PDF:")
    for item in report["review"]:
        print(f"  - {item[:200]}")
    print("To put it online, follow 'Every time' in DEPLOY.md.")


def cmd_index(args) -> None:
    for doc in database.all_documents():
        print(f"Indexing {doc['filename']}...")
        library.index_document(doc["id"], lookup_online=not args.offline)
    for duplicate, original in library.mark_duplicates():
        print(f"Document {duplicate} is a duplicate of document {original}; questions will use {original}.")
    cmd_list(args)


def cmd_list(args) -> None:
    rows = database.list_documents()
    if not rows:
        print("Database is empty.")
        return
    for row in rows:
        duplicate = f"  DUPLICATE of {row['duplicate_of']}" if row["duplicate_of"] else ""
        print(f"[{row['id']}] {row['filename']}  brand={row['brand_name'] or '-'}  din={row['din'] or '-'}  "
              f"ingredients={row['ingredients'] or '-'}  sections={row['section_count']}  "
              f"source={row['source']}{duplicate}")


def cmd_ask(args) -> None:
    docs = library.resolve_drug(args.drug) if args.drug else library.find_documents(args.question)
    if not docs:
        available = "\n".join(f"  - {library.describe(d)}" for d in database.all_documents(include_duplicates=False))
        sys.exit("I couldn't tell which medicine this question is about. Name it in the question, "
                 f"or pass --drug. Monographs available:\n{available}")
    if len(docs) > 1:
        options = "\n".join(f"  - {library.describe(d)}" for d in docs)
        sys.exit("This question matches more than one monograph. Which product do you take? "
                 f"Re-run with --drug <brand or id>:\n{options}")

    try:
        result = qa.ask(docs[0]["id"], args.question, model=args.model, provider=args.provider)
    except (qa.BudgetExceeded, qa.ProviderError) as error:
        sys.exit(str(error))
    except anthropic.BadRequestError as error:
        if "usage limits" in error.message:
            sys.exit("Your Anthropic account's spend limit has been reached (set in the Claude Console "
                     "under Settings > Billing). No more requests will go through until it resets or is raised.")
        sys.exit(f"The Anthropic API rejected the request: {error.message}")
    except anthropic.AuthenticationError:
        sys.exit("The Anthropic API key was rejected. Check ANTHROPIC_API_KEY in your .env file.")
    except anthropic.APIConnectionError:
        sys.exit("Couldn't reach the Anthropic API. Check your internet connection.")
    except anthropic.APIStatusError as error:
        sys.exit(f"The Anthropic API returned an error ({error.status_code}): {error.message}")
    except TypeError as error:
        if "api_key" in str(error) or "auth" in str(error).lower():
            sys.exit("No Anthropic API key found. Add ANTHROPIC_API_KEY=... to a .env file in the Med Help folder.")
        raise

    print(json.dumps(result, indent=2) if args.json else qa.render(result))


def cmd_usage(args) -> None:
    spent = database.total_spent()
    print(f"Spent ${spent:.4f} of your ${qa.BUDGET_USD:.2f} budget (${qa.BUDGET_USD - spent:.4f} left).")
    rows = database.recent_usage()
    if rows:
        print("Most recent calls:")
        for row in rows:
            print(f"  {row['created_at']}  {row['purpose']:5}  {row['model']:16}  "
                  f"in={row['input_tokens'] + row['cache_creation_input_tokens'] + row['cache_read_input_tokens']:,}  "
                  f"out={row['output_tokens']:,}  ${row['cost_usd']:.4f}")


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

    p_build = subparsers.add_parser("build-library", help="import the fixed launch list from Health Canada")
    p_build.set_defaults(func=cmd_build_library)

    p_add = subparsers.add_parser("add-to-site", help="add a product to the website's list, by DIN")
    p_add.add_argument("query", help="the 8-digit DIN, or a name to look the DIN up")
    p_add.set_defaults(func=cmd_add_to_site)

    p_index = subparsers.add_parser("index", help="rebuild sections, names and duplicate flags")
    p_index.add_argument("--offline", action="store_true", help="skip the Health Canada ingredient lookup")
    p_index.set_defaults(func=cmd_index)

    p_list = subparsers.add_parser("list", help="show stored documents")
    p_list.set_defaults(func=cmd_list)

    p_ask = subparsers.add_parser("ask", help="answer a question from a monograph")
    p_ask.add_argument("question", help="the question, in quotes")
    p_ask.add_argument("--drug", help="brand name, ingredient, filename or document id")
    p_ask.add_argument("--provider", choices=["claude", "gemini"], default="claude",
                       help="claude (paid) or gemini (free tier)")
    p_ask.add_argument("--model", help=f"model id (default: {qa.DEFAULT_MODEL} for Claude, GEMINI_MODEL for Gemini)")
    p_ask.add_argument("--json", action="store_true", help="print the full result as JSON")
    p_ask.set_defaults(func=cmd_ask)

    p_usage = subparsers.add_parser("usage", help="show API spending against your budget")
    p_usage.set_defaults(func=cmd_usage)

    if len(sys.argv) == 1:
        parser.print_help()
        return
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
