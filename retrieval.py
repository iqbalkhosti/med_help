"""Pick the monograph sections to give the model: a fixed core, plus the best matches for the
question (BM25 keyword ranking). Sending less costs less and is faster."""
import math
import re

import monograph

STOPWORDS = set("""
a about above after again all also am an and any are as at be because been before being below between both
but by can could did do does doing down during each few for from further had has have having he her here
hers him his how i if in into is it its itself just me more most my no nor not now of off on once only or
other our out over own same she should so some such than that the their them then there these they this
those through to too under until up very was we were what when where which while who whom why will with
would you your yours take taking taken use using used medicine medication drug
""".split())
PATIENT_BOOST = 1.3
K1, B = 1.5, 0.75


def _stem(word: str) -> str:
    for suffix in ("ing", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _terms(text: str) -> list[str]:
    return [_stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOPWORDS and len(w) > 1]


# Always given to the model, whatever the question: who must not take the medicine, boxed warnings,
# how it is dosed, and overdose. Matched on headings of both the current and the older template.
CORE_HEADING = re.compile(
    r"^(\d+\.?\s+)?(indications|contraindications|serious warnings and precautions|dosage and administration"
    r"|overdos(e|age)|warnings$)", re.I)
MAX_CORE_SECTION_CHARS = 6000


def is_contents(section) -> bool:
    return section["heading"].lower() == "table of contents"


def core_sections(sections) -> list[int]:
    """The patient leaflet, plus the key safety and dosing sections of the professional part."""
    chosen = []
    for index, section in enumerate(sections):
        if section["part"] == "patient":
            chosen.append(index)
        elif section["part"] == "professional" and len(section["content"]) <= MAX_CORE_SECTION_CHARS:
            if any(CORE_HEADING.match(crumb) for crumb in section["breadcrumb"].split(" > ")[1:]):
                chosen.append(index)
    return chosen


def split_context(sections, query: str, extra_chars: int) -> tuple[list[int], list[int]]:
    """(core, extra) section indices. Core depends only on the monograph, so it can be cached and
    reused for every question; extra is the best match for this question among the rest."""
    core = core_sections(sections)
    rest = [i for i in range(len(sections)) if i not in set(core)]
    picked = select_sections([sections[i] for i in rest], query, extra_chars, fallback=False)
    return core, [rest[i] for i in picked]


def select_sections(sections, query: str, max_chars: int, fallback: bool = True) -> list[int]:
    """Indices (in monograph order) of the best-matching sections that fit in max_chars.

    The best match is always included even if it is larger than the limit (e.g. a side-effects table).
    If nothing matches, the patient sections are used from the top (unless fallback is off).
    """
    texts = [monograph.section_block_text(s) for s in sections]
    # Headings say what a section is about, so their words count twice.
    docs = [_terms(text) + _terms(s["breadcrumb"]) for s, text in zip(sections, texts)]
    query_terms = set(_terms(query))
    average_length = sum(len(d) for d in docs) / max(len(docs), 1)

    scores = []
    for index, doc_terms in enumerate(docs):
        score = 0.0
        for term in query_terms:
            frequency = doc_terms.count(term)
            if not frequency:
                continue
            containing = sum(1 for d in docs if term in d)
            idf = math.log(1 + (len(docs) - containing + 0.5) / (containing + 0.5))
            score += idf * frequency * (K1 + 1) / (frequency + K1 * (1 - B + B * len(doc_terms) / average_length))
        if sections[index]["part"] == "patient":
            score *= PATIENT_BOOST
        scores.append(score)

    ranked = [i for i in sorted(range(len(sections)), key=lambda i: -scores[i]) if scores[i] > 0]
    if not ranked and fallback:
        ranked = [i for i, s in enumerate(sections) if s["part"] == "patient"] or list(range(len(sections)))

    chosen, used = [], 0
    for index in ranked:
        size = len(texts[index])
        if chosen and used + size > max_chars:
            continue
        chosen.append(index)
        used += size
    return sorted(chosen)
