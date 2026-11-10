"""Read text, character positions and drawn lines straight from a PDF with pdfium.

This is the second extraction method, independent of Docling. It is used to check Docling's
output (numbers, coverage) and to rebuild tables whose rows and columns Docling gets wrong.
All coordinates here have their origin at the top-left of the page, in PDF points.
"""
import collections
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_raw

import monograph

LINE_END_HYPHEN = "￾"  # pdfium's marker for a hyphen at the end of a line


@dataclass
class Char:
    index: int
    text: str
    left: float
    top: float
    right: float
    bottom: float

    @property
    def x(self) -> float:
        return (self.left + self.right) / 2

    @property
    def y(self) -> float:
        return (self.top + self.bottom) / 2


class Page:
    def __init__(self, page):
        self.width, self.height = page.get_size()
        self.rotation = page.get_rotation()
        textpage = page.get_textpage()
        self.text = textpage.get_text_range()
        self.chars: list[Char] = []
        self.gaps: set[int] = set()  # character indexes that are whitespace
        self.line_end_hyphens: set[int] = set()
        for index in range(textpage.count_chars()):
            text = textpage.get_text_range(index, 1).translate(monograph.SYMBOL_FONT_CHARS)
            if text == LINE_END_HYPHEN:
                # Keep it as a real hyphen, placed where the previous character is.
                if self.chars:
                    last = self.chars[-1]
                    self.chars.append(Char(index, "-", last.left, last.top, last.right, last.bottom))
                    self.line_end_hyphens.add(index)
                continue
            if not text.strip():
                self.gaps.add(index)
                continue
            left, bottom, right, top = textpage.get_charbox(index)
            if right - left <= 0 and top - bottom <= 0:
                continue
            self.chars.append(Char(index, text, left, self.height - top, right, self.height - bottom))

        # Thin drawn rectangles and strokes are table rules.
        self.horizontal_rules: list[tuple[float, float, float]] = []  # (y, x_left, x_right)
        self.vertical_rules: list[tuple[float, float, float]] = []    # (x, y_top, y_bottom)
        for obj in page.get_objects(max_depth=6):
            if obj.type != pdfium_raw.FPDF_PAGEOBJ_PATH:
                continue
            left, bottom, right, top = obj.get_bounds()
            width, height = right - left, top - bottom
            if width > 20 and height < 2.5:
                self.horizontal_rules.append((self.height - (top + bottom) / 2, left, right))
            elif height > 6 and width < 2.5:
                self.vertical_rules.append(((left + right) / 2, self.height - top, self.height - bottom))

    def lines_in(self, left: float, top: float, right: float, bottom: float) -> list[tuple[float, str]]:
        """Text lines inside a rectangle as (y of the line, text), top to bottom."""
        inside = [c for c in self.chars if left <= c.x <= right and top <= c.y <= bottom]
        lines: list[tuple[float, str]] = []
        current: list[Char] = []

        def flush():
            if current:
                lines.append((min(c.top for c in current), _join(current, self.line_end_hyphens)))

        for char in inside:
            if current:
                previous = current[-1]
                height = max(previous.bottom - previous.top, 1.0)
                drop = char.y - previous.y
                # A new line starts lower down and back to the left (superscripts stay on their line).
                if drop > 0.6 * height and (char.left < previous.right or drop > 1.2 * height):
                    flush()
                    current = []
            current.append(char)
        flush()
        return lines

    def text_in(self, left: float, top: float, right: float, bottom: float) -> str:
        return " ".join(text for _, text in self.lines_in(left, top, right, bottom))

    def visual_rows(self, left: float, top: float, right: float, bottom: float,
                    edges: list[float] | None = None) -> list[list[str]]:
        """A table read purely by position: characters at the same height form a row, and the
        column edges (or, without them, wide horizontal gaps) split the row into cells."""
        # Group by baseline, not by centre: a full stop or comma sits low and would otherwise be
        # split from the digits around it ('6.39' read as '6 39').
        inside = sorted((c for c in self.chars if left <= c.x <= right and top <= c.y <= bottom), key=lambda c: c.bottom)
        if not inside:
            return []
        heights = sorted(c.bottom - c.top for c in inside)
        tolerance = max(2.5, 0.4 * heights[len(heights) // 2])
        groups: list[list[Char]] = [[inside[0]]]
        for char in inside[1:]:
            group = groups[-1]
            if char.bottom - sum(c.bottom for c in group) / len(group) > tolerance:
                groups.append([char])
            else:
                group.append(char)

        rows = []
        for group in groups:
            group.sort(key=lambda c: c.left)
            if edges:
                cells: list[list[Char]] = [[] for _ in range(len(edges) - 1)]
                for char in group:
                    column = next((i for i in range(len(edges) - 1) if char.x < edges[i + 1]), len(edges) - 2)
                    cells[column].append(char)
            else:
                cells = [[group[0]]]
                for previous, char in zip(group, group[1:]):
                    if char.left - previous.right > 14:
                        cells.append([])
                    cells[-1].append(char)
            rows.append([
                _join(sorted(cell, key=lambda c: c.index), self.line_end_hyphens) if cell else "" for cell in cells
            ])
        return rows


def _join(chars: list[Char], line_end_hyphens: set[int]) -> str:
    """Characters of one line as text. pdfium puts whitespace between words as separate characters,
    so a jump in the character index means a space."""
    parts = [chars[0].text]
    for previous, char in zip(chars, chars[1:]):
        if char.index - previous.index > 1:
            parts.append(" ")
        parts.append(char.text)
    return re.sub(r"\s+", " ", "".join(parts)).strip()


@lru_cache(maxsize=4)
def _open(path: str) -> pdfium.PdfDocument:
    return pdfium.PdfDocument(path)


@lru_cache(maxsize=64)
def load_page(path: str, page_number: int) -> Page:
    """page_number starts at 1."""
    return Page(_open(path)[page_number - 1])


def page_count(path: str | Path) -> int:
    return len(_open(str(path)))


def page_texts(path: str | Path) -> list[str]:
    """Plain text of every page, with symbol-font characters decoded."""
    pdf = _open(str(path))
    return [pdf[i].get_textpage().get_text_range().translate(monograph.SYMBOL_FONT_CHARS) for i in range(len(pdf))]


def running_lines(pages: list[str]) -> set[str]:
    """Lines repeated on many pages once digits are masked: running headers and footers."""
    counts: collections.Counter = collections.Counter()
    for text in pages:
        for line in {mask_digits(line) for line in text.splitlines() if line.strip()}:
            counts[line] += 1
    return {line for line, n in counts.items() if n >= max(3, 0.4 * len(pages))}


def mask_digits(line: str) -> str:
    return re.sub(r"\d+", "#", line.strip())


PUNCTUATION_VARIANTS = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "−": "-", "\u00a0": " "})


def squash(text: str) -> str:
    """Reduce text to what matters for comparing two extractions: no spacing, case, hyphenation,
    quote style, or table and list marks."""
    text = text.translate(monograph.SYMBOL_FONT_CHARS).translate(PUNCTUATION_VARIANTS).lower()
    return re.sub(r"[\s|*_#`\-–—•▪·'\"" + LINE_END_HYPHEN + "]", "", text)


def body_text(path: str | Path) -> tuple[list[str], str]:
    """(per-page text, whole text) with running headers and footers removed."""
    pages = page_texts(path)
    repeated = running_lines(pages)
    kept = ["\n".join(line for line in text.splitlines() if mask_digits(line) not in repeated) for text in pages]
    return kept, "\n".join(kept)


# A number, a hyphen at the very end of a line, then a number: '138.5-' / '385.0', '1-844-' / '596-9526'.
NUMBER_LINE_BREAK = re.compile(rf"([0-9][0-9.,]*)(?:{LINE_END_HYPHEN}|-)[ \t]*\r?\n[ \t]*([0-9][0-9,]*(?:\.[0-9]+)?)")
