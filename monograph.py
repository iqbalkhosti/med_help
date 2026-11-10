"""Turn a parsed monograph's Markdown into structured pieces: title info and sections.

Docling marks every heading as '##', so the hierarchy is rebuilt from the monograph's own
conventions: 'Part 1/PART I' headings, numbered headings like '4.2', and ALL-CAPS headings
in older-format monographs.
"""
import hashlib
import html
import re

PART_PATTERNS = [
    ("patient", re.compile(r"^(part\s+(iii|3)\b|patient medication information$|consumer information$)", re.I)),
    ("scientific", re.compile(r"^part\s+(ii|2)\b", re.I)),
    ("professional", re.compile(r"^part\s+(i|1)\b", re.I)),
]
LEGACY_FIRST_SECTION = re.compile(
    r"^(therapeutic classification|pharmacologic(al)? classification|actions?\b|action and clinical pharmacology"
    r"|clinical pharmacology|indications)", re.I)
LEGACY_PART_LABEL = "Prescribing information"
NUMBERED_HEADING = re.compile(r"^(\d+(?:\.\d+)*)\.?\s+\S")
BRAND_HEADING = re.compile(r"^Pr\s+(.+)$", re.I)
TRADEMARKS = re.compile(r"[®™©]")
DOSAGE_FORM_WORDS = re.compile(
    r"\s(tablets?|capsules?|injection|oral|suspension|solution|cream|for\b)|,|\d", re.I
)


# Monographs typed in Word use Symbol/Wingdings fonts for these characters. PDF text extraction returns
# them as invisible private-use code points, which hides check marks in side-effect tables and turns
# 'incidence ≥ 1%' into 'incidence  1%'. Each mapping was confirmed against the text around it.
SYMBOL_FONT_CHARS = str.maketrans({
    "": "✓",  # Symbol radical, used as a check mark in 'what to do' tables
    "": "✓",  # Wingdings check mark
    "": "✓",  # Wingdings 2 check mark
    "": "•",  # Symbol bullet
    "": "▪",  # Wingdings square bullet
    "": "≥",
    "": "≤",
    "": "↑",
    "": "↓",
    "": "μ",
    "": "δ",
    "": "°",
    "": " ",
    "\uf02d": "-",   # Symbol hyphen used as a list dash
    "\uf061": "α",
    "\uf062": "β",
    "\uf0a5": "∞",
    "\uf0d2": "®",
    "\uf0e4": "™",
})


def clean(text: str) -> str:
    """Decode HTML entities and symbol-font characters, and collapse whitespace."""
    text = html.unescape(text).translate(SYMBOL_FONT_CHARS)
    return re.sub(r"[ \t]+", " ", text).strip()


def readable_markdown(markdown: str) -> str:
    """Docling's Markdown with HTML entities and symbol-font characters decoded, layout untouched."""
    return html.unescape(markdown).translate(SYMBOL_FONT_CHARS)


def readable_json(value):
    """Docling's JSON with symbol-font characters decoded in every string."""
    if isinstance(value, str):
        return value.translate(SYMBOL_FONT_CHARS)
    if isinstance(value, list):
        return [readable_json(item) for item in value]
    if isinstance(value, dict):
        return {key: readable_json(item) for key, item in value.items()}
    return value


def content_hash(markdown: str) -> str:
    normalized = re.sub(r"\s+", " ", markdown).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def extract_title(markdown: str) -> dict:
    """Return brand name and proper (common) name from the monograph's title page.

    Title pages look like '## Pr GLUCOPHAGE ®' followed by 'Metformin Hydrochloride Tablets'.
    """
    lines = [clean(line) for line in markdown.splitlines() if line.strip()]
    for i, line in enumerate(lines[:40]):
        if not line.startswith("#"):
            continue
        match = BRAND_HEADING.match(line.lstrip("# "))
        if not match:
            continue
        # 'ALESSE® 21 and Pr ALESSE® 28' -> 'ALESSE 21 and ALESSE 28'
        brand = re.sub(r"\bPr\s+", "", TRADEMARKS.sub("", match.group(1)))
        brand = re.sub(r"\s+", " ", brand).strip()
        proper_name = None
        if i + 1 < len(lines):
            proper_name = lines[i + 1].lstrip("# ")[:120]
        return {"brand_name": brand, "proper_name": proper_name}
    return {"brand_name": None, "proper_name": None}


def ingredients_from_proper_name(proper_name: str | None) -> list[str]:
    """Fallback when the DPD API is unavailable: 'Metformin Hydrochloride Tablets, USP' -> 'metformin hydrochloride'."""
    if not proper_name:
        return []
    name = DOSAGE_FORM_WORDS.split(proper_name, maxsplit=1)[0]
    name = re.sub(r"\s+", " ", name).strip().lower()
    return [name] if name else []


def _part_of(heading: str) -> str | None:
    for part, pattern in PART_PATTERNS:
        if pattern.match(heading):
            return part
    return None


def _is_all_caps(heading: str) -> bool:
    letters = [c for c in heading if c.isalpha()]
    return len(letters) >= 4 and all(c.isupper() for c in letters)


def split_sections(markdown: str) -> list[dict]:
    """Split Markdown at headings. Each section keeps its body text and a breadcrumb path."""
    sections: list[dict] = []
    part, part_label = "front", "Front matter"
    top = sub = None
    heading, body = None, []

    def flush():
        if heading is None and not "".join(body).strip():
            return
        title = heading or "(untitled)"
        if heading is not None and _part_of(heading) is not None:
            crumbs = [title]
        elif part == "patient":
            crumbs = [part_label, title]
        else:
            crumbs = [c for c in (part_label, top, sub) if c and c != title] + [title]
        sections.append({
            "part": part,
            "heading": title,
            "breadcrumb": " > ".join(crumbs),
            "content": clean("\n".join(body)).replace(" \n", "\n"),
        })

    for raw_line in markdown.splitlines():
        if raw_line.startswith("#"):
            flush()
            heading, body = clean(raw_line.lstrip("#")), []
            new_part = _part_of(heading)
            if new_part:
                part, part_label, top, sub = new_part, heading, None, None
                continue
            numbered = NUMBERED_HEADING.match(heading)
            if numbered:
                if "." in numbered.group(1).rstrip("."):
                    sub = heading
                else:
                    top, sub = heading, None
            elif _is_all_caps(heading) and part != "patient":
                top, sub = heading, None
        else:
            body.append(raw_line)
    flush()

    # Older monographs have no 'Part I' heading: prescribing information runs from the first
    # standard section straight to the patient leaflet. Label that stretch as the professional part.
    parts = {section["part"] for section in sections}
    if "patient" in parts and "professional" not in parts:
        start = next((i for i, section in enumerate(sections) if LEGACY_FIRST_SECTION.match(section["heading"])), None)
        if start is not None:
            for section in sections[start:]:
                if section["part"] == "front":
                    section["part"] = "professional"
                    section["breadcrumb"] = section["breadcrumb"].replace("Front matter", LEGACY_PART_LABEL, 1)
    return sections


def section_block_text(section) -> str:
    """Text for one citable block: the breadcrumb as a heading, then the section body."""
    return f"## {section['breadcrumb']}\n\n{section['content']}".strip()
