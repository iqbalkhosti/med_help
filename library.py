"""Index stored monographs (sections, names, duplicates) and match questions to them."""
import json
import re
from pathlib import Path

import requests

import database
import docling_text
import fetcher
import monograph


def ingest_pdf(pdf_path: Path, source: str = "local",
               din: str | None = None, brand_name: str | None = None) -> int:
    """Parse a PDF with Docling, store JSON + Markdown, index it. Returns the id to use for questions,
    which is the original document's id when this PDF duplicates one already stored."""
    import pdf_parser  # Docling is slow to import, so only load it when a PDF is actually parsed

    json_text, markdown = pdf_parser.parse_pdf(pdf_path)
    doc_id = database.save_document(
        filename=pdf_path.name,
        pdf_path=str(pdf_path),
        json_text=json_text,
        markdown=markdown,
        source=source,
        din=din,
        brand_name=brand_name,
    )
    index_document(doc_id)
    mark_duplicates()
    return database.get_document(doc_id)["duplicate_of"] or doc_id


def index_document(doc_id: int, lookup_online: bool = True) -> None:
    """Build the monograph text from Docling's JSON, split it into sections, and fill in brand,
    proper name and ingredients."""
    doc = database.get_document(doc_id)
    pdf_path = doc["pdf_path"] if Path(doc["pdf_path"]).exists() else None
    markdown, notes = docling_text.build(json.loads(doc["json"]), pdf_path)
    if pdf_path is None:
        notes.append("PDF file not found, so side-effect tables and number ranges were not checked against it")
    database.update_document_metadata(doc_id, markdown=markdown, review_notes=json.dumps(notes, ensure_ascii=False))
    doc = database.get_document(doc_id)
    title = monograph.extract_title(doc["markdown"])
    brand_name = doc["brand_name"] or title["brand_name"] or Path(doc["filename"]).stem

    ingredients: list[str] = []
    if lookup_online:
        try:
            ingredients = fetcher.lookup_ingredients(brand_name, din=doc["din"])
        except requests.RequestException as error:
            print(f"  Ingredient lookup failed for {brand_name} ({error}); using the title page instead.")
    if not ingredients:
        ingredients = monograph.ingredients_from_proper_name(title["proper_name"])

    database.update_document_metadata(
        doc_id,
        brand_name=brand_name,
        proper_name=title["proper_name"],
        ingredients=", ".join(ingredients),
        content_hash=monograph.content_hash(doc["markdown"]),
    )
    database.replace_sections(doc_id, monograph.split_sections(doc["markdown"]))


def mark_duplicates() -> list[tuple[int, int]]:
    """Flag documents with identical content. The copy with a DIN (else the oldest) is kept as the original."""
    groups: dict[str, list] = {}
    for doc in database.all_documents():
        if doc["content_hash"]:
            groups.setdefault(doc["content_hash"], []).append(doc)

    marked = []
    for docs in groups.values():
        original = sorted(docs, key=lambda d: (d["din"] is None, d["id"]))[0]
        for doc in docs:
            duplicate_of = None if doc["id"] == original["id"] else original["id"]
            database.update_document_metadata(doc["id"], duplicate_of=duplicate_of)
            if duplicate_of:
                marked.append((doc["id"], duplicate_of))
    return marked


def _aliases(doc) -> tuple[str | None, set[str]]:
    """(brand alias, ingredient aliases). 'metformin hydrochloride' also yields 'metformin'."""
    brand = doc["brand_name"].lower() if doc["brand_name"] else None
    ingredient_aliases = set()
    for ingredient in (doc["ingredients"] or "").split(","):
        ingredient = ingredient.strip()
        if ingredient:
            ingredient_aliases.add(ingredient)
            first_word = ingredient.split()[0]
            if len(first_word) >= 5:
                ingredient_aliases.add(first_word)
    return brand, ingredient_aliases


def _mentions(text: str, alias: str) -> bool:
    return re.search(rf"\b{re.escape(alias)}\b", text) is not None


def find_documents(text: str) -> list:
    """Monographs a question (or a drug name) refers to.

    A distinctive brand name wins (e.g. 'GLUCOPHAGE'). An ingredient ('metformin') can match
    several products, and the caller should ask which one the person takes.
    """
    text = text.lower()
    docs = database.all_documents(include_duplicates=False)
    brand_hits, all_hits = [], []
    for doc in docs:
        brand, ingredient_aliases = _aliases(doc)
        brand_hit = brand is not None and _mentions(text, brand)
        if brand_hit and brand not in ingredient_aliases:
            brand_hits.append(doc)
        if brand_hit or any(_mentions(text, alias) for alias in ingredient_aliases):
            all_hits.append(doc)
    return brand_hits if brand_hits else all_hits


def resolve_drug(name: str) -> list:
    """Documents matching a --drug value: a document id, a filename, a brand or an ingredient."""
    if name.isdigit():
        doc = database.get_document(int(name))
        return [doc] if doc else []
    for doc in database.all_documents():
        if doc["filename"].lower() == name.lower():
            return [doc]
    return find_documents(name)


def describe(doc) -> str:
    return f"{doc['brand_name'] or doc['filename']} ({doc['ingredients'] or 'unknown ingredient'}) [id {doc['id']}]"
