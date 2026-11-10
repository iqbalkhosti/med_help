"""Answer questions with Google's Gemini API (free tier), checking every quote against the monograph.

Gemini has no built-in citations, so it returns each sentence of its answer with the exact monograph
words that support it. Each quote is then looked up in the monograph: quotes that can't be found are
dropped (and reported), so every source shown to the reader is real monograph text.
"""
import os
import re
import time

from google import genai
from google.genai import errors, types
from pydantic import BaseModel

import database
import monograph
import qa
import retrieval

DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
# Free-tier models are often briefly overloaded (503) or rate limited (429), and limits are per model,
# so a busy model hands the question to the next one. "Lite" models are left out: they are weaker.
FALLBACK_MODELS = [
    name.strip()
    for name in os.environ.get(
        "GEMINI_FALLBACK_MODELS", "gemini-3.7-flash,gemini-3.6-flash,gemini-3.5-flash,gemini-3-flash-preview"
    ).split(",")
    if name.strip()
]
# "High demand" rejections come back within about a second and are hit and miss, so going through
# the model list a few times is cheap and usually gets an answer.
ROUNDS = 3
RATE_LIMIT_WAIT_SECONDS = 20
# About 2,500 tokens. Under load, the free tier rejects large requests first, so only the sections
# that best match the question are sent.
CONTEXT_CHARS = int(os.environ.get("GEMINI_CONTEXT_CHARS", "10000"))

FORMAT_INSTRUCTIONS = """
You are given the sections of the monograph that best match the question, not the whole monograph. If they do not answer the question, treat it as not covered.
The sections are numbered, such as [S12]. Reply in JSON with:
- sentences: your answer in order, one sentence or one bullet point per item. Start an item's text with "- " to make it a bullet point.
- quotes: for every sentence that states something about the medicine, copy the exact words from the monograph that support it, character for character, with the number of the section they come from. Quote only what is needed (usually one sentence or one table row). Never reword anything inside a quote. A lead-in, a suggestion to talk to a healthcare professional, or an emergency instruction has no quotes.
- not_covered: true if the monograph does not answer the question.
Reply with only the JSON object, shaped like:
{"not_covered": false, "sentences": [{"text": "...", "quotes": [{"section": 3, "text": "..."}]}]}"""


class Quote(BaseModel):
    section: int
    text: str


class Sentence(BaseModel):
    text: str
    quotes: list[Quote] = []


class Answer(BaseModel):
    not_covered: bool = False
    sentences: list[Sentence]


class GeminiError(qa.ProviderError):
    pass


_client: genai.Client | None = None


def is_configured() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))


def _get_client() -> genai.Client:
    global _client
    if not is_configured():
        raise GeminiError("No Gemini API key found. Add GEMINI_API_KEY=... to the .env file.")
    if _client is None:
        _client = genai.Client()
    return _client


QUOTE_CHARS = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", " ": " "})


def _normalize(text: str) -> str:
    """Compare text regardless of case, spacing, quote style and Markdown table/emphasis marks."""
    text = text.lower().translate(QUOTE_CHARS)
    text = re.sub(r"[|*_#`]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _find_quote(quote: str, section_hint: int, section_texts: list[str]) -> int | None:
    """Index of the section containing the quote, or None if it isn't in the monograph.

    A quote may skip words with '...'; the pieces must then appear in order. The named section is
    checked first, then the rest, since models sometimes cite the neighbouring section number.
    """
    pieces = [p.strip() for p in re.split(r"\.\.\.|…", _normalize(quote)) if p.strip()]
    if not pieces or sum(len(p) for p in pieces) < 12:
        return None
    order = list(range(len(section_texts)))
    if 0 <= section_hint < len(section_texts):
        order.remove(section_hint)
        order.insert(0, section_hint)
    for index in order:
        position = 0
        for piece in pieces:
            found = section_texts[index].find(piece, position)
            if found < 0:
                break
            position = found + len(piece)
        else:
            return index
    return None


def _generate(model: str, contents: list, config: types.GenerateContentConfig):
    """Returns (response, model that answered). Busy, rate-limited or retired models fall through
    to the next one; if every model was only rate limited, wait once and go through them again."""
    models = [model] + [m for m in FALLBACK_MODELS if m != model]
    for round_number in range(ROUNDS):
        failures = {}
        for name in models:
            try:
                return _get_client().models.generate_content(model=name, contents=contents, config=config), name
            except errors.APIError as error:
                if error.code in (429, 404) or error.code >= 500:
                    failures[name] = error.code
                    continue
                if error.code in (400, 401, 403) and "key" in str(error.message).lower():
                    raise GeminiError("The Gemini API key was rejected. Check GEMINI_API_KEY in .env.") from error
                raise GeminiError(f"Gemini rejected the request ({error.code}): {error.message}") from error
        rate_limited_only = all(code == 429 for code in failures.values())
        if all(code == 404 for code in failures.values()) or round_number == ROUNDS - 1:
            break
        time.sleep(RATE_LIMIT_WAIT_SECONDS if rate_limited_only else 2 * (round_number + 1))
    if rate_limited_only:
        raise GeminiError("The free Gemini limit has been reached for now. "
                          "Wait a minute and try again, or switch to Claude.")
    if all(code == 404 for code in failures.values()):
        raise GeminiError("None of the Gemini models are available to this key. Check GEMINI_MODEL in .env.")
    raise GeminiError("Google's free Gemini models are busy right now (high demand). "
                      "Try again in a few minutes, or switch to Claude.")


def ask(doc, sections, question: str, history: list[dict] | None, model: str) -> dict:
    # Follow-ups like "what about with alcohol?" need the earlier question's topic to find sections.
    query = " ".join([*(turn["question"] for turn in (history or [])[-1:]), question])
    sections = [sections[i] for i in retrieval.select_sections(sections, query, CONTEXT_CHARS)]
    blocks = [monograph.section_block_text(s) for s in sections]
    monograph_text = "\n\n".join(f"[S{i}]\n{block}" for i, block in enumerate(blocks))
    system = qa.system_prompt(doc) + "\n" + FORMAT_INSTRUCTIONS

    contents = []
    for i, turn in enumerate([*(history or []), {"question": question}]):
        text = turn["question"] if i else (
            f"Sections from the product monograph for {doc['brand_name']}:\n\n{monograph_text}\n\n"
            f"Question: {turn['question']}"
        )
        contents.append(types.Content(role="user", parts=[types.Part(text=text)]))
        if "answer" in turn:
            contents.append(types.Content(role="model", parts=[types.Part(text=turn["answer"])]))

    config = types.GenerateContentConfig(
        system_instruction=system,
        response_mime_type="application/json",
        max_output_tokens=qa.MAX_ANSWER_TOKENS,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )
    response, model = _generate(model, contents, config)

    raw = (response.text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    try:
        answer = Answer.model_validate_json(raw)
    except ValueError as error:
        reason = response.candidates[0].finish_reason if response.candidates else "no answer"
        raise GeminiError(f"Gemini didn't return a usable answer ({reason}). Try asking again.") from error

    section_texts = [_normalize(block) for block in blocks]
    sources: list[dict] = []
    segments: list[dict] = []
    unverified: list[str] = []
    previous_was_bullet = False
    for sentence in answer.sentences:
        text = sentence.text.strip()
        if not text:
            continue
        is_bullet = text.startswith(("- ", "* ", "• "))
        if not segments:
            separator = ""
        elif is_bullet:
            separator = "\n"
        elif previous_was_bullet:
            separator = "\n\n"
        else:
            separator = " "
        previous_was_bullet = is_bullet

        numbers = []
        for quote in sentence.quotes:
            index = _find_quote(quote.text, quote.section, section_texts)
            if index is None:
                unverified.append(quote.text.strip())
                continue
            source = {"quote": quote.text.strip(), "location": "section", "section": sections[index]["breadcrumb"]}
            if source not in sources:
                sources.append(source)
            numbers.append(sources.index(source) + 1)
        segments.append({"text": separator + text, "sources": sorted(set(numbers))})

    usage_meta = response.usage_metadata
    usage = {
        "input_tokens": (usage_meta.prompt_token_count or 0) - (usage_meta.cached_content_token_count or 0),
        "output_tokens": (usage_meta.candidates_token_count or 0) + (usage_meta.thoughts_token_count or 0),
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": usage_meta.cached_content_token_count or 0,
    }
    # Free tier: nothing is charged, but tokens are logged so usage stays visible.
    database.record_usage("ask", model, usage, 0.0)

    answer_text = "".join(segment["text"] for segment in segments).strip()
    return {
        "document": {"id": doc["id"], "brand_name": doc["brand_name"], "filename": doc["filename"]},
        "question": question,
        "provider": "gemini",
        "source": "text",
        "model": model,
        "stop_reason": str(response.candidates[0].finish_reason) if response.candidates else None,
        "segments": segments,
        "sources": sources,
        "answer": answer_text,
        "abstained": answer.not_covered or qa.NOT_COVERED.lower() in answer_text.lower(),
        "uncited": qa.find_uncited_claims(segments),
        "unverified_quotes": unverified,
        "usage": usage,
        "cost_usd": 0.0,
        "total_spent_usd": database.total_spent(),
        "budget_usd": qa.BUDGET_USD,
    }
