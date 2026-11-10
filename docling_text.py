"""Build the text the AI reads from Docling's JSON instead of its Markdown export.

The Markdown export leaves out text that Docling nests under tables and pictures: table footnotes
and captions, and everything inside figures (for example the step-by-step injection instructions
of pen injectors). Walking the JSON keeps all of it, in reading order. 'What to do' side-effect
tables are rebuilt from the PDF's ruled lines (see action_tables.py).
"""
import re

import action_tables
import monograph
import pdftext

HEADING_LABELS = {"section_header", "title"}


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.translate(monograph.SYMBOL_FONT_CHARS)).strip()


def _grid_table(table: dict) -> str:
    rows = [[_clean(cell["text"]).replace("|", "/") for cell in row] for row in table["data"]["grid"]]
    rows = [row for row in rows if any(row)]
    if not rows:
        return ""
    lines = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * len(rows[0])]
    lines += ["| " + " | ".join(row) + " |" for row in rows[1:]]
    return "\n".join(lines)


def build(doc: dict, pdf_path: str | None = None) -> tuple[str, list[str]]:
    """Returns (markdown, notes). Notes list everything a person should check against the PDF."""
    notes: list[str] = []
    rebuilt: dict[int, dict | None] = {}
    if pdf_path:
        for result in action_tables.rebuild(doc, pdf_path):
            notes.extend(result["notes"])
            if result["ok"]:
                rebuilt[result["tables"][0]] = result
                for index in result["tables"][1:]:
                    rebuilt[index] = None
            else:
                notes.append(f"pages {result['pages']}: side-effect table could not be rebuilt and needs checking by hand")

    # Docling runs OCR on images, so text nested in a figure may come from a chart's pixels rather
    # than the PDF's text (axis ticks read as '0.811.21.62'). Figure text is kept only when the
    # PDF's own text layer on that page contains it.
    page_squashed: dict[int, str] = {}
    page_tokens: dict[int, set[str]] = {}
    if pdf_path:
        for number, page_text in enumerate(pdftext.page_texts(pdf_path), start=1):
            page_squashed[number] = pdftext.squash(page_text)
            page_tokens[number] = set(page_text.split())
    unconfirmed: dict[int, int] = {}

    def confirmed_by_pdf(item: dict, text: str) -> bool:
        if not pdf_path or not item.get("prov"):
            return True
        page = item["prov"][0]["page_no"]
        squashed = pdftext.squash(text)
        # Short strings must match whole words: '0.00' would otherwise be "found" inside 'p<0.001'.
        found = all(token in page_tokens.get(page, set()) for token in text.split()) or (
            len(squashed) >= 6 and squashed in page_squashed.get(page, "")
        )
        if not found:
            unconfirmed[page] = unconfirmed.get(page, 0) + 1
        return found

    blocks: list[tuple[str, str]] = []  # (kind, text); kind is 'item' for list items, else 'block'

    def resolve(ref: str) -> tuple[str, int, dict]:
        kind, number = ref.split("/")[1:3]
        return kind, int(number), doc[kind][int(number)]

    def emit_text(item: dict, in_picture: bool) -> None:
        text = _clean(item.get("text", ""))
        if not text:
            return
        # Outside figures only bare numbers are filtered: chart axis labels that OCR put in the text flow.
        wordless = not re.search(r"[A-Za-z]{3}", text)
        if (in_picture or wordless) and not confirmed_by_pdf(item, text):
            return
        if item["label"] in HEADING_LABELS:
            blocks.append(("block", f"## {text}"))
        elif item["label"] == "list_item":
            marker = item.get("marker") if item.get("enumerated") else "-"
            blocks.append(("item", f"{marker or '-'} {text}"))
        else:
            blocks.append(("block", text))

    def walk(ref: str, in_picture: bool = False) -> None:
        kind, number, item = resolve(ref)
        if item.get("content_layer", "body") == "furniture":
            return
        if kind == "texts":
            emit_text(item, in_picture)
            for child in item.get("children", []):
                walk(child["$ref"], in_picture)
        elif kind == "tables":
            listed = {r["$ref"] for r in item.get("captions", []) + item.get("footnotes", [])}
            for caption in item.get("captions", []):
                walk(caption["$ref"])
            if number in rebuilt:
                if rebuilt[number] is not None:
                    blocks.append(("block", action_tables.render(rebuilt[number])))
            else:
                table_text = _grid_table(item)
                if table_text:
                    blocks.append(("block", table_text))
            for footnote in item.get("footnotes", []):
                walk(footnote["$ref"])
            for child in item.get("children", []):
                if child["$ref"] not in listed:
                    walk(child["$ref"])
        elif kind == "pictures":
            listed = {r["$ref"] for r in item.get("captions", []) + item.get("footnotes", [])}
            for caption in item.get("captions", []):
                walk(caption["$ref"])
            for child in item.get("children", []):
                if child["$ref"] not in listed:
                    walk(child["$ref"], in_picture=True)
            for footnote in item.get("footnotes", []):
                walk(footnote["$ref"])
        else:  # groups (lists, form areas) and anything Docling adds later
            for child in item.get("children", []):
                walk(child["$ref"], in_picture)

    for child in doc["body"]["children"]:
        walk(child["$ref"])

    parts: list[str] = []
    for i, (kind, text) in enumerate(blocks):
        if i:
            parts.append("\n" if kind == "item" and blocks[i - 1][0] == "item" else "\n\n")
        parts.append(text)
    markdown = "".join(parts)

    if unconfirmed:
        pages = ", ".join(str(page) for page in sorted(unconfirmed))
        notes.append(
            f"{sum(unconfirmed.values())} piece(s) of text that only OCR saw inside images were left out "
            f"(pages {pages}); check those figures for information that exists only as a picture"
        )
    if pdf_path:
        markdown, repairs = _repair_number_ranges(markdown, pdf_path)
        notes.extend(repairs)
    return markdown, notes


def _flexible(text: str) -> str:
    """Regex for text where any run of whitespace may differ."""
    return r"\s*".join(re.escape(token) for token in text.split())


def _repair_number_ranges(markdown: str, pdf_path: str) -> tuple[str, list[str]]:
    """Docling joins a line-end hyphen as if it were a soft break, so '138.5-' + '385.0' becomes
    '138.5385.0' (and '1-' + '2 tablets' would become '12 tablets'). Put the hyphen back wherever
    the words around the number identify the place."""
    notes = []
    for page_number, text in enumerate(pdftext.page_texts(pdf_path), start=1):
        for match in pdftext.NUMBER_LINE_BREAK.finditer(text):
            first, second = match.group(1), match.group(2)
            fused = re.escape(first + second)
            before = " ".join(text[max(0, match.start() - 40):match.start()].split()[-2:])
            after = " ".join(text[match.end():match.end() + 40].split()[:2])
            lead = _flexible(before) + r"\s*" if before else ""
            tail = r"\s*" + _flexible(after) if after else ""
            # Most specific context first; a place is only changed when exactly one spot matches.
            for pattern in (f"{lead}({fused}){tail}", f"{lead}({fused})", f"({fused}){tail}"):
                found = list(re.finditer(pattern, markdown))
                if len(found) == 1:
                    start, end = found[0].span(1)
                    markdown = markdown[:start] + f"{first}-{second}" + markdown[end:]
                    notes.append(f"page {page_number}: restored the hyphen in {first}-{second}")
                    break
            else:
                if re.search(rf"(?<![\d.]){fused}(?![\d])", markdown):
                    notes.append(f"page {page_number}: {first}-{second} is split over two lines in the PDF and may read as {first}{second}")
    return markdown, notes
