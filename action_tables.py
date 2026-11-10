"""Rebuild 'Serious side effects and what to do about them' tables from the PDF's drawn grid.

Docling's table model merges rows and loses empty columns when these tables run across pages,
which moves a check mark to the wrong condition or the wrong action. The tables have ruled lines,
so rows and columns are read from the lines themselves, and each check mark is placed by where it
sits on the page. Anything that needed a judgement call is recorded in `notes` for a person to check.
"""
import re

import monograph
import pdftext

MARKS = "✓√✔"
# Some monographs mark the action with a letter X instead. An action cell holds nothing but its mark.
MARK_TOKENS = {"✓", "√", "✔", "X", "x"}
SUB_HEADERS = {"severe": re.compile(r"only if severe", re.I), "all": re.compile(r"in all cases", re.I)}
PARENT_HEADER = re.compile(r"^talk (to|with) your", re.I)
STOP_HEADER = re.compile(r"^stop taking|^seek ", re.I)
TITLE = re.compile(r"serious side effects", re.I)
FREQUENCY_LABEL = re.compile(r"^(very\s+)?(common|uncommon|rare|unknown|not known|frequency not known)\b[^.]{0,40}$", re.I)
BULLET = re.compile(r"^(?:[-–•▪◦]|o(?=\s))\s*")
CONTINUES = re.compile(r"^(?:[a-z(,;]|[-–•▪◦]\s|o\s)")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.translate(monograph.SYMBOL_FONT_CHARS)).strip()


def _top_left_box(item: dict, page_height: float) -> tuple[float, float, float, float]:
    """(left, top, right, bottom) with a top-left origin, whatever origin Docling stored."""
    box = item["bbox"]
    if box.get("coord_origin", "TOPLEFT") == "BOTTOMLEFT":
        return box["l"], page_height - box["t"], box["r"], page_height - box["b"]
    return box["l"], box["t"], box["r"], box["b"]


def _cluster(values: list[float], tolerance: float) -> list[float]:
    groups: list[list[float]] = []
    for value in sorted(values):
        if groups and value - groups[-1][-1] <= tolerance:
            groups[-1].append(value)
        else:
            groups.append([value])
    return [sum(group) / len(group) for group in groups]


def _table_facts(doc: dict, index: int) -> dict:
    table = doc["tables"][index]
    page_number = table["prov"][0]["page_no"]
    page_height = doc["pages"][str(page_number)]["size"]["height"]
    cells = table["data"]["table_cells"]
    texts = [_clean(cell["text"]) for cell in cells]
    headers = {}
    for cell, text in zip(cells, texts):
        if len(text) > 90:
            continue
        box = _top_left_box(cell, page_height)
        for name, pattern in SUB_HEADERS.items():
            if pattern.search(text):
                headers[name] = (text, box)
        if PARENT_HEADER.search(text):
            headers["parent"] = (text, box)
        if STOP_HEADER.search(text):
            headers["stop"] = (text, box)
        if TITLE.search(text) and "title" not in headers:
            headers["title"] = (text, box)
    return {
        "index": index,
        "page": page_number,
        "box": _top_left_box(table["prov"][0], page_height),
        "headers": headers,
        "has_header": "severe" in headers and "all" in headers,
        "has_marks": any(text and text in MARKS for text in texts),
    }


def find_runs(doc: dict) -> list[list[dict]]:
    """Groups of Docling tables that are one logical action table continued over pages."""
    order = {child["$ref"]: position for position, child in enumerate(doc["body"]["children"])}

    def only_furniture_between(first: int, second: int) -> bool:
        start, end = order.get(f"#/tables/{first}"), order.get(f"#/tables/{second}")
        if start is None or end is None:
            return False
        for child in doc["body"]["children"][start + 1:end]:
            kind, number = child["$ref"].split("/")[1:3]
            item = doc[kind][int(number)]
            if item.get("content_layer", "body") != "furniture":
                return False
        return True

    runs: list[list[dict]] = []
    for index in range(len(doc["tables"])):
        if not doc["tables"][index].get("prov"):
            continue
        facts = _table_facts(doc, index)
        previous = runs[-1][-1] if runs else None
        adjacent = (
            previous is not None
            and 0 <= facts["page"] - previous["page"] <= 1
            and only_furniture_between(previous["index"], index)
        )
        if adjacent:
            runs[-1].append(facts)
        elif facts["has_header"]:
            runs.append([facts])
    return runs


def _columns(page: pdftext.Page, facts: dict, reference: list[float] | None) -> list[float] | None:
    """The five x positions that bound the four columns, from the vertical rules in the table."""
    left, top, right, bottom = facts["box"]
    xs = [x for x, y0, y1 in page.vertical_rules if left - 10 <= x <= right + 10 and y1 > top - 5 and y0 < bottom + 5]
    edges = _cluster(xs, 3.0)
    if reference:
        # Continuation pages draw the same grid; accept it only if it lines up with the header page.
        if len(edges) >= 2 and all(min(abs(edge - ref) for ref in reference) < 6 for edge in edges):
            return reference
        return reference if not edges else None
    return edges if len(edges) == 5 else None


def _extract_table(page: pdftext.Page, facts: dict, edges: list[float], data_top: float) -> list[dict]:
    left, top, right, bottom = facts["box"]
    symptom_left, symptom_right = edges[0], edges[1]
    width = symptom_right - symptom_left
    ys = [
        y for y, x0, x1 in page.horizontal_rules
        if top - 8 <= y <= bottom + 8 and min(x1, symptom_right) - max(x0, symptom_left) >= 0.5 * width
    ]
    rules = [y for y in _cluster(ys, 1.5) if y >= data_top - 1.5]
    if len(rules) < 2:
        return []
    rows = []
    for band_top, band_bottom in zip(rules, rules[1:]):
        lines = page.lines_in(symptom_left + 1, band_top + 0.5, symptom_right - 1, band_bottom - 0.5)
        marks = []
        for column in (1, 2, 3):
            for y, text in page.lines_in(edges[column] + 1, band_top + 0.5, edges[column + 1] - 1, band_bottom - 0.5):
                if text.strip() in MARK_TOKENS:
                    marks.append({"page": facts["page"], "y": y + 4, "column": column})
        if lines or marks:
            rows.append({
                "lines": [{"page": facts["page"], "y": y, "text": text} for y, text in lines],
                "marks": marks,
                "page": facts["page"],
            })
    return rows


def _join_lines(lines: list[dict]) -> str:
    text = ""
    for line in lines:
        piece = line["text"]
        if text.endswith("-") and not text.endswith(" -") and piece[:1].isalnum():
            text += piece  # a word or number range hyphenated across a line
        else:
            text = f"{text} {piece}".strip()
    # Bold-to-regular font changes leave stray spaces: 'Tendon rupture :', 'Immune -Mediated'.
    text = re.sub(r" ([:;,])", r"\1", text)
    return re.sub(r"(\w) -(\w)", r"\1-\2", text)


def _levels(marks: list[dict]) -> list[list[dict]]:
    """Marks grouped by the line they sit on."""
    groups: list[list[dict]] = []
    for mark in sorted(marks, key=lambda m: (m["page"], m["y"])):
        if groups and groups[-1][0]["page"] == mark["page"] and mark["y"] - groups[-1][-1]["y"] < 4:
            groups[-1].append(mark)
        else:
            groups.append([mark])
    return groups


def _split_by_bullets(row: dict) -> list[dict] | None:
    """A row whose marks sit on different lines holds several items, one per bullet."""
    starts = [0] + [i for i, line in enumerate(row["lines"]) if i and BULLET.match(line["text"])]
    if len(starts) < 2:
        return None
    segments = []
    for start, end in zip(starts, starts[1:] + [len(row["lines"])]):
        segments.append({"lines": row["lines"][start:end], "marks": [], "page": row["lines"][start]["page"]})
    for level in _levels(row["marks"]):
        position = (level[0]["page"], level[0]["y"])
        owner = None
        for segment in segments:
            first = segment["lines"][0]
            if (first["page"], first["y"] - 3) <= position:
                owner = segment
        if owner is None:
            return None
        owner["marks"].extend(level)
    merged: list[dict] = []
    for i, segment in enumerate(segments):
        if segment["marks"] or i == 0 or not merged:
            merged.append(segment)
        else:
            merged[-1]["lines"].extend(segment["lines"])
    return merged


def _split_by_lines(row: dict) -> list[dict] | None:
    """Older monographs rule off one row per frequency group and print one symptom per line in it,
    each with its own mark. Every line becomes an item; a mark belongs to the line beside it."""
    segments = [{"lines": [line], "marks": [], "page": line["page"]} for line in row["lines"]]
    for level in _levels(row["marks"]):
        same_page = [s for s in segments if s["page"] == level[0]["page"]]
        if not same_page:
            return None
        nearest = min(same_page, key=lambda s: abs(s["lines"][0]["y"] + 4 - level[0]["y"]))
        if abs(nearest["lines"][0]["y"] + 4 - level[0]["y"]) > 7:
            return None
        nearest["marks"].extend(level)
    merged: list[dict] = []
    for segment in segments:
        text = segment["lines"][0]["text"]
        if segment["marks"] or not merged or FREQUENCY_LABEL.match(text) or FREQUENCY_LABEL.match(merged[-1]["lines"][0]["text"]):
            merged.append(segment)
        else:
            merged[-1]["lines"].extend(segment["lines"])  # an unmarked line continues the item above
    return merged


def rebuild(doc: dict, pdf_path: str) -> list[dict]:
    """One entry per action table: the Docling tables it replaces, its column labels, rows and notes."""
    results = []
    for run in find_runs(doc):
        notes: list[str] = []
        head = run[0]
        head_page = pdftext.load_page(pdf_path, head["page"])
        edges = _columns(head_page, head, None)
        pages = sorted({facts["page"] for facts in run})
        result = {"tables": [facts["index"] for facts in run], "pages": pages, "notes": notes, "rows": [], "ok": False}
        results.append(result)
        if edges is None:
            notes.append(f"page {head['page']}: could not find the table's four ruled columns; table left as Docling read it")
            continue

        # Which ruled column is which, from where the header words sit.
        def column_of(name: str) -> int | None:
            if name not in head["headers"]:
                return None
            box = head["headers"][name][1]
            x = (box[0] + box[2]) / 2
            return next((i for i in (1, 2, 3) if edges[i] <= x < edges[i + 1]), None)

        severe, all_cases = column_of("severe"), column_of("all")
        if severe is None or all_cases is None or severe == all_cases:
            notes.append(f"page {head['page']}: could not match the column headings to the ruled columns")
            continue
        stop = next(i for i in (1, 2, 3) if i not in (severe, all_cases))

        sub_bottom = max(head["headers"]["severe"][1][3], head["headers"]["all"][1][3])
        header_tops = [head["headers"][name][1][1] for name in ("parent", "stop", "severe") if name in head["headers"]]
        header_top = min(header_tops) - 3
        head_rules = _cluster([
            y for y, x0, x1 in head_page.horizontal_rules
            if min(x1, edges[1]) - max(x0, edges[0]) >= 0.5 * (edges[1] - edges[0])
        ], 1.5)
        head_data_top = next((y for y in head_rules if y >= sub_bottom - 1), sub_bottom + 2)

        parent = head["headers"].get("parent", ("", None))[0]
        prefix = f"{parent}: " if parent else ""
        labels = {
            severe: prefix + head["headers"]["severe"][0],
            all_cases: prefix + head["headers"]["all"][0],
            stop: _clean(head_page.text_in(edges[stop] + 1, header_top, edges[stop + 1] - 1, head_data_top)),
        }
        symptom_label = _clean(head_page.text_in(edges[0] + 1, header_top, edges[1] - 1, head_data_top)) or "Symptom / effect"
        if not STOP_HEADER.search(labels[stop]):
            notes.append(f"page {head['page']}: third action column is headed {labels[stop]!r}; check it")

        rows: list[dict] = []
        failed = False
        for facts in run:
            page = pdftext.load_page(pdf_path, facts["page"])
            table_edges = edges if facts is head else _columns(page, facts, edges)
            if table_edges is None:
                notes.append(f"page {facts['page']}: the grid does not line up with the first page of the table")
                failed = True
                break
            if facts["has_header"]:
                bottom = max(facts["headers"]["severe"][1][3], facts["headers"]["all"][1][3])
                rules = _cluster([
                    y for y, x0, x1 in page.horizontal_rules
                    if min(x1, edges[1]) - max(x0, edges[0]) >= 0.5 * (edges[1] - edges[0])
                ], 1.5)
                data_top = next((y for y in rules if y >= bottom - 1), bottom + 2)
            else:
                data_top = facts["box"][1] - 8
            table_rows = _extract_table(page, facts, table_edges, data_top)
            if not table_rows and facts["has_marks"]:
                notes.append(f"page {facts['page']}: no ruled rows found")
                failed = True
                break
            if rows and table_rows:
                first = table_rows[0]
                first_text = _join_lines(first["lines"])
                # A row broken by the page: its text carries on mid-sentence, or it has no mark of
                # its own because the mark was printed with the first half.
                if not first["lines"] or not first["marks"] or CONTINUES.match(first_text):
                    rows[-1]["lines"].extend(first["lines"])
                    rows[-1]["marks"].extend(first["marks"])
                    notes.append(
                        f"page {facts['page']}: the first row ({first_text[:50]!r}) was joined to the row "
                        f"that starts on page {rows[-1]['page']}"
                    )
                    table_rows = table_rows[1:]
            rows.extend(table_rows)
        if failed:
            continue

        final: list[dict] = []
        carried: list[dict] = []
        for row in rows:
            text = _join_lines(row["lines"])
            if carried:
                row["marks"].extend(carried)
                notes.append(f"page {row['page']}: marks printed on the frequency line above were given to {text[:50]!r}")
                carried = []
            if FREQUENCY_LABEL.match(text):
                if row["marks"]:
                    carried = row["marks"]
                final.append({"kind": "label", "text": text, "actions": [], "page": row["page"]})
                continue
            parts = [row]
            if len(_levels(row["marks"])) > 1:
                split, how = _split_by_bullets(row), "at its bullets"
                if split is None:
                    split, how = _split_by_lines(row), "line by line"
                if split is None:
                    notes.append(f"page {row['page']}: {text[:50]!r} has marks on several lines that could not be told apart")
                else:
                    parts = split
                    notes.append(f"page {row['page']}: {text[:50]!r} was split into {len(split)} items {how}")
            for part in parts:
                part_text = _join_lines(part["lines"])
                if not part["marks"] and FREQUENCY_LABEL.match(part_text):
                    final.append({"kind": "label", "text": part_text, "actions": [], "page": part["page"]})
                    continue
                columns = sorted({mark["column"] for mark in part["marks"]})
                final.append({
                    "kind": "row",
                    "text": _join_lines(part["lines"]),
                    "actions": [labels[column] for column in columns],
                    "columns": columns,
                    "page": part["page"],
                })
        if carried:
            notes.append(f"page {pages[-1]}: marks on the last frequency line have no row to belong to")

        placed = sum(len(row.get("columns", [])) for row in final)
        on_pages = 0
        for facts in run:
            page = pdftext.load_page(pdf_path, facts["page"])
            left, top, right, bottom = facts["box"]
            on_pages += sum(1 for c in page.chars if c.text in MARKS and top - 8 <= c.y <= bottom + 8)
        if on_pages > placed:
            notes.append(f"pages {pages}: {on_pages} check marks on the page but {placed} placed in rows")
        for row in final:
            if row["kind"] == "row" and not row["columns"]:
                notes.append(f"page {row['page']}: {row['text'][:50]!r} has no action mark; check the page")

        result.update(
            ok=placed >= on_pages and placed > 0,
            title=head["headers"].get("title", ("", None))[0],
            symptom_label=symptom_label,
            column_labels=[labels[severe], labels[all_cases], labels[stop]],
            column_order=[severe, all_cases, stop],
            rows=final,
            marks_on_page=on_pages,
            marks_placed=placed,
        )
    return results


def render(result: dict) -> str:
    """Markdown for one rebuilt table. A marked cell repeats its column heading so that a single
    row can be quoted on its own and still say what to do."""
    def cell(text: str) -> str:
        return text.replace("|", "/").strip()

    lines = []
    if result.get("title"):
        lines += [f"**{result['title']}**", ""]
    lines.append("| " + " | ".join(cell(t) for t in [result["symptom_label"], *result["column_labels"]]) + " |")
    lines.append("|---|---|---|---|")
    for row in result["rows"]:
        if row["kind"] == "label":
            lines.append(f"| {cell(row['text'])} | | | |")
            continue
        cells = [
            f"✓ {cell(label)}" if column in row["columns"] else ""
            for column, label in zip(result["column_order"], result["column_labels"])
        ]
        lines.append(f"| {cell(row['text'])} | " + " | ".join(cells) + " |")
    return "\n".join(lines)
