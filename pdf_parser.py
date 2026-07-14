"""Parse a drug product monograph PDF into JSON and Markdown using Docling."""
import json
from pathlib import Path

from docling.document_converter import DocumentConverter

_converter: DocumentConverter | None = None


def parse_pdf(pdf_path: Path) -> tuple[str, str]:
    """Return (json_text, markdown) exports of the parsed document."""
    global _converter
    if _converter is None:
        _converter = DocumentConverter()
    document = _converter.convert(str(pdf_path)).document
    return json.dumps(document.export_to_dict()), document.export_to_markdown()
