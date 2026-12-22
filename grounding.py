"""Decide in code, not by trusting the model, what an answer may show.

The model returns statements, each with word-for-word quotes from the monograph. A statement is shown
only if at least one of its quotes really is in the monograph, was not cut so that a "not" is lost,
and every number in the statement appears in the quoted passage. Everything else is removed.
Emergency, personal-advice and not-covered wording is fixed text from this file.

What this cannot check is whether a real quote truly supports the statement next to it. That is what
the test questions are for, and why readers are shown the passage itself.
"""
import re
from decimal import Decimal, InvalidOperation
from typing import Literal

from pydantic import BaseModel

NOT_COVERED = "The monograph does not cover this."
NOT_FOUND_IN_PART = "I couldn't find this in the parts of the monograph I checked."
UNVERIFIED = ("I couldn't match an answer to the monograph's own words, so I'm not showing one. "
              "Try asking in a different way, or look in the monograph itself.")
OFF_TOPIC = "I can only answer questions about what this medicine's monograph says."
ASK_SOMEONE = "Your pharmacist or doctor can help with this."
PERSONAL = ("This is what the monograph says in general. I can't tell you what is right for your own "
            "situation; your pharmacist or doctor can.")
LEFT_OUT = ("Careful: an instruction that may be important was left out here, because I couldn't match it to the "
            "monograph's words. Check with a pharmacist or doctor before relying on this answer.")
EMERGENCY = "If this is happening now, call 911 or go to the nearest emergency department."

MIN_QUOTE_CHARS = 12


class Quote(BaseModel):
    section: int
    text: str


class Statement(BaseModel):
    text: str
    quotes: list[Quote] = []


class Draft(BaseModel):
    """What the model returns. Nothing in it is shown before it has been checked."""
    status: Literal["answered", "not_covered", "off_topic"]
    asks_for_personal_advice: bool = False
    possible_emergency: bool = False
    statements: list[Statement] = []
    unanswered_part: str = ""


# ---------- finding quotes ----------

_SAME = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "−": "-", "\u00a0": " ", "µ": "μ", "√": "✓", "✔": "✓"}
_IGNORED = set("|*_#`")
NEGATION = re.compile(
    r"\b(not|never|no|nor|without|cannot|avoid|except|unless|contraindicated|\w+n't)\b", re.I)


def _normalize(text: str) -> tuple[str, list[int]]:
    """Text without case, spacing, quote-style, table and emphasis differences, and for each of its
    characters the position it came from."""
    out, positions = [], []
    for position, char in enumerate(text):
        char = _SAME.get(char, char)
        if char.isspace() or char in _IGNORED:
            if out and out[-1] != " ":
                out.append(" ")
                positions.append(position)
            continue
        for lowered in char.lower():
            out.append(lowered)
            positions.append(position)
    return "".join(out), positions


class Passages:
    """The monograph sections a model was given, ready for looking up quotes."""

    def __init__(self, sections: dict[int, str]):
        self.sections = sections
        self._normalized = {number: _normalize(text) for number, text in sections.items()}

    def find(self, quote: str, section_hint: int) -> list[tuple[int, int, int]]:
        """Every (section, start, end) where the quote stands, in the sections' own text. The named
        section comes first; models sometimes give the number of the neighbouring one."""
        wanted = _normalize(quote)[0].strip()
        if len(wanted) < MIN_QUOTE_CHARS:
            return []
        places = []
        order = sorted(self.sections, key=lambda n: (n != section_hint, abs(n - section_hint)))
        for number in order:
            text, positions = self._normalized[number]
            at = text.find(wanted)
            while at >= 0:
                end = at + len(wanted)
                # Whole words only: '5 mg once daily' must not match inside '2.5 mg once daily'.
                before_ok = at == 0 or not (text[at - 1].isalnum() or (text[at - 1] in ".," and text[at].isdigit()))
                after_ok = end == len(text) or not (text[end].isalnum() and text[end - 1].isalnum())
                if before_ok and after_ok:
                    places.append((number, positions[at], positions[end - 1] + 1))
                at = text.find(wanted, at + 1)
        return places

    def full_passage(self, number: int, start: int, end: int) -> tuple[int, int]:
        """Widen a quote to the whole sentence, bullet or table row it was taken from."""
        text = self.sections[number]
        line_start = text.rfind("\n", 0, start) + 1
        line_end = text.find("\n", end)
        line_end = len(text) if line_end < 0 else line_end
        if text[line_start:line_start + 1] == "|":
            return line_start, line_end
        begin = line_start
        for match in re.finditer(r"[.!?]\s+(?=[A-Z(•])", text[line_start:start + 1]):
            begin = line_start + match.end()
        match = re.compile(r"[.!?](?=\s|$)").search(text, max(end - 1, 0), line_end)
        return begin, (match.end() if match else line_end)


# ---------- numbers ----------

_WORDS = {w: str(n) for n, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split())}
_UNIT_NAMES = {
    "mg": "mg", "milligram": "mg", "mcg": "mcg", "μg": "mcg", "ug": "mcg", "microgram": "mcg", "g": "g", "gram": "g",
    "kg": "kg", "ml": "ml", "millilitre": "ml", "milliliter": "ml", "l": "l", "iu": "iu", "mmol": "mmol",
    "%": "%", "percent": "%", "°c": "°c", "°": "°c", "°f": "°f",
    "minute": "minute", "hour": "hour", "day": "day", "week": "week", "month": "month", "year": "year",
    "tablet": "tablet", "capsule": "capsule", "pill": "tablet", "dose": "dose", "time": "time", "drink": "drink",
}
_NUMBER = re.compile(
    r"(?<![A-Za-z\d.,])(\d+(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|" + "|".join(_WORDS) + r")(?![A-Za-z\d])"
    r"(?:[\s-]*(" + "|".join(sorted(map(re.escape, _UNIT_NAMES), key=len, reverse=True)) + r")s?(?![a-z]))?", re.I)


def _numbers(text: str) -> list[tuple[Decimal, str | None]]:
    text = "".join(_SAME.get(c, c) for c in text).replace("*", "")
    text = re.sub(r"(?<=\d)(mg|mcg|μg|g|kg|ml|mmol)\b", r" \1", text, flags=re.I)
    found = []
    for match in _NUMBER.finditer(text):
        raw, unit = match.group(1).lower(), match.group(2)
        if raw in _WORDS and not unit:
            continue  # counting, not dosing: 'one of the side effects', 'comes in two strengths'
        try:
            value = Decimal(_WORDS.get(raw, raw.replace(",", "")))
        except InvalidOperation:
            continue
        found.append((value.normalize(), _UNIT_NAMES[unit.lower()] if unit else None))
    return found


def unsupported_number(statement: str, evidence: str, question: str, brand: str) -> str | None:
    """The first number in the statement that the evidence does not back up, or None.

    A number the person used themselves may be repeated only if it is not an amount or a duration
    (their age, say): echoing back a dose they suggested would look like agreeing with it."""
    without_brand = re.sub(re.escape(brand), " ", statement, flags=re.I)
    units: dict[Decimal, set] = {}
    for value, unit in _numbers(evidence):
        units.setdefault(value, set()).add(unit)
    asked = {value for value, _ in _numbers(question)}
    for value, unit in _numbers(without_brand):
        shown = f"{value:f}" + (f" {unit}" if unit else "")
        if value not in units:
            if value in asked and unit in (None, "year"):
                continue
            return shown
        if unit and unit not in units[value] and None not in units[value]:
            return shown
    return None


# ---------- instructions ----------

# How urgent the monograph is about something must not change on the way to the reader. If a statement
# uses one of these, the passage it cites must too.
_INSTRUCTIONS = [
    (re.compile(r"\bimmediate", re.I), re.compile(r"\bimmediate|right away|straight away", re.I)),
    (re.compile(r"\bemergency", re.I), re.compile(r"\bemergency|\bimmediate|911", re.I)),
    (re.compile(r"\bif (it is |it's |they are |they're |the \w+ (is|are) )?severe\b", re.I), re.compile(r"\bsevere", re.I)),
    (re.compile(r"\bin all cases\b", re.I), re.compile(r"\bin all cases\b", re.I)),
    (re.compile(r"\bstop (taking|using)\b", re.I), re.compile(r"\bstop|discontinu|do not (take|use)|must not", re.I)),
]


def unsupported_instruction(statement: str, evidence: str) -> str | None:
    for said, backed in _INSTRUCTIONS:
        match = said.search(statement)
        if match and not backed.search(evidence):
            return match.group(0)
    return None


# ---------- building the answer ----------

def _locate(quotes: list[Quote], passages: Passages,
            earlier_rows: set[tuple[int, int, int]]) -> tuple[list[tuple[int, int, int, int, int]], str]:
    """Where each quote stands, as (section, start, end, passage start, passage end), and why any was refused.
    earlier_rows are the table rows that the statements before this one have cited."""
    reason = "no quote from the monograph was given"
    found, unclear = [], []
    for quote in quotes:
        places = [(n, a, b, *passages.full_passage(n, a, b)) for n, a, b in passages.find(quote.text, quote.section)]
        if not places:
            reason = "its quote is not in the monograph"
            continue
        rows = {(n, begin, end) for n, _, _, begin, end in places if passages.sections[n][begin:begin + 1] == "|"}
        (unclear if len(rows) > 1 else found).append(places)
    located = [places[0] for places in found]
    # 'Stop taking drug and get immediate medical help' stands in many table rows. Alone it does not say
    # which one is meant; it only counts for a row that another quote has already pointed to.
    for places in unclear:
        known = {(n, begin, end) for n, _, _, begin, end in located}
        same_row = [place for place in places if (place[0], place[3], place[4]) in known]
        if not same_row and not located:
            # 'It may be pancreatitis.' 'Stop taking it and get help.': the second carries on from the
            # first, as long as the statements so far have been about one matching row only.
            same_row = [place for place in places if (place[0], place[3], place[4]) in earlier_rows]
            same_row = same_row if len(same_row) == 1 else []
        if same_row:
            located.append(same_row[0])
        elif not located:
            reason = "its quote stands in several table rows, so it is unclear which one is meant"
    return located, reason


def assemble(draft: Draft, passages: Passages, crumbs: dict[int, str], question: str, brand: str,
             read_everything: bool) -> dict:
    """Check a draft and turn it into what the reader sees."""
    segments: list[dict] = []
    sources: list[dict] = []
    removed: list[dict] = []

    def add(text: str, numbers=(), separate: bool = True) -> None:
        bullet = text.startswith("- ")
        previous_bullet = bool(segments) and segments[-1]["text"].lstrip().startswith("- ")
        if not segments:
            gap = ""
        elif bullet:
            gap = "\n"
        elif separate or previous_bullet:
            gap = "\n\n"
        else:
            gap = " "
        segments.append({"text": gap + text, "sources": sorted(set(numbers))})

    checked: list[tuple[str, list[int]]] = []
    cited_rows: set[tuple[int, int, int]] = set()
    if draft.status == "answered":
        for statement in draft.statements:
            text = re.sub(r"\s+", " ", statement.text).strip()
            text = re.sub(r"^[*•]\s+", "- ", text)
            if not text:
                continue
            good = []
            located, reason = _locate(statement.quotes, passages, cited_rows)
            for number, start, end, begin, finish in located:
                source_text = passages.sections[number]
                dropped = source_text[begin:start]
                if NEGATION.search(dropped) and not NEGATION.search(source_text[start:end]) and not NEGATION.search(text):
                    reason = "its quote leaves out a 'not' that comes just before it"
                    continue
                good.append({"quote": source_text[begin:finish].strip(), "location": "section",
                             "section": crumbs[number], "number": number})
            if good:
                evidence = " ".join(f"{s['section']} {s['quote']}" for s in good)
                number = unsupported_number(text, evidence, question, brand)
                if number:
                    good, reason = [], f"the number {number} is not in the passage it cites"
                instruction = unsupported_instruction(text, evidence)
                if instruction:
                    good, reason = [], f"the passage it cites does not say {instruction!r}"
            if not good:
                removed.append({"text": text, "reason": reason})
                continue
            numbers = []
            for source in good:
                if source not in sources:
                    sources.append(source)
                numbers.append(sources.index(source) + 1)
            checked.append((text, numbers))
            cited_rows |= {(n, begin, finish) for n, _, _, begin, finish in located
                           if passages.sections[n][begin:begin + 1] == "|"}

    if draft.possible_emergency:
        add(EMERGENCY)
    abstained = False
    # All bullets or none, whatever mixture the model used.
    bullets = len(checked) > 1 and any(text.startswith("- ") for text, _ in checked)
    checked = [(("- " if bullets else "") + text.removeprefix("- "), numbers) for text, numbers in checked]
    if checked:
        for position, (text, numbers) in enumerate(checked):
            add(text, numbers, separate=position == 0)
        part = re.sub(r"\s+", " ", draft.unanswered_part).strip(" .")
        if part and len(part) <= 120 and not _numbers(part):
            where = "in the monograph" if read_everything else "in the parts of the monograph I checked"
            add(f"I couldn't find anything {where} about: {part}. {ASK_SOMEONE}")
        if draft.asks_for_personal_advice:
            add(PERSONAL)
        if any(said.search(item["text"]) for item in removed for said, _ in _INSTRUCTIONS):
            add(LEFT_OUT)
    else:
        abstained = True
        if draft.status == "off_topic":
            add(OFF_TOPIC)
        elif draft.status == "answered":
            add(UNVERIFIED)
            add(ASK_SOMEONE, separate=False)
        else:
            add(NOT_COVERED if read_everything else NOT_FOUND_IN_PART)
            add(ASK_SOMEONE, separate=False)

    return {
        "segments": segments,
        "sources": sources,
        "removed": removed,
        "abstained": abstained,
        "outcome": "answered" if checked else ("unverified" if draft.status == "answered" else draft.status),
        "answer": "".join(segment["text"] for segment in segments).strip(),
    }
