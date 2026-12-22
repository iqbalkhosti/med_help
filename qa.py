"""Answer patient questions from one monograph with Claude, with every claim cited.

Two ways to give Claude the monograph:
- "pdf":  the original PDF. Claude sees the page images too, so symbols that text extraction
          drops (like the check marks in the side-effects table) are kept. Citations are page numbers.
- "text": the parsed sections from SQLite. Cheaper, and citations name the section, but it is only
          as accurate as the Docling parse.
"""
import base64
import contextlib
import os
import re
import threading
from pathlib import Path

import anthropic

import database
import monograph

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

DEFAULT_MODEL = os.environ.get("MEDHELP_MODEL", "claude-sonnet-5")
BUDGET_USD = float(os.environ.get("MEDHELP_BUDGET_USD", "2.00"))
DAILY_BUDGET_USD = float(os.environ.get("MEDHELP_DAILY_BUDGET_USD", "0"))  # 0 means no daily limit
MAX_ANSWER_TOKENS = 8000
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that accept server-side fallbacks (another model answers if this one declines for safety reasons).
FALLBACK_MODELS = {"claude-opus-5", "claude-opus-5-5", "claude-fable-5", "claude-fable-5-1"}
NOT_COVERED = "The monograph does not cover this."

# USD per million tokens (input, output). Cache writes cost 1.25x input, cache reads 0.1x input.
# Models not listed are priced at the highest rate here, so the budget errs on the safe side.
PRICES = {
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-sonnet-5": (2.00, 10.00),
}


class BudgetExceeded(Exception):
    pass


class ProviderError(Exception):
    """A problem with an AI provider, with a message that can be shown to the person asking."""


def _prices(model: str) -> tuple[float, float]:
    return PRICES.get(model, max(PRICES.values()))


def fallback_options(model: str) -> dict:
    if model in FALLBACK_MODELS:
        return {"betas": [FALLBACK_BETA], "fallbacks": "default"}
    return {}


_budget_lock = threading.Lock()
_reserved_usd = 0.0  # worst-case cost of requests that are being answered right now


def _worst_case(model: str, input_tokens: int, max_output_tokens: int) -> float:
    price_in, price_out = _prices(model)
    return (input_tokens * price_in * 1.25 + max_output_tokens * price_out) / 1_000_000


@contextlib.contextmanager
def reserve_budget(model: str, input_tokens: int, max_output_tokens: int):
    """Check the budget and hold this request's worst-case cost until it is finished, so that several
    people asking at the same moment cannot each be told there is money left for one more."""
    global _reserved_usd
    with _budget_lock:
        check_budget(model, input_tokens, max_output_tokens)
        held = _worst_case(model, input_tokens, max_output_tokens)
        _reserved_usd += held
    try:
        yield
    finally:
        with _budget_lock:
            _reserved_usd -= held


def check_budget(model: str, input_tokens: int, max_output_tokens: int) -> None:
    """Refuse a request whose worst-case cost (all input written to cache, full output) would pass the
    total budget or today's limit."""
    worst_case = _worst_case(model, input_tokens, max_output_tokens)
    if DAILY_BUDGET_USD and database.spent_today() + _reserved_usd + worst_case > DAILY_BUDGET_USD:
        raise BudgetExceeded(f"Today's limit of ${DAILY_BUDGET_USD:.2f} has been reached. Try again tomorrow.")
    spent = database.total_spent()
    if spent + _reserved_usd + worst_case > BUDGET_USD:
        raise BudgetExceeded(
            f"Budget reached: ${spent:.2f} of ${BUDGET_USD:.2f} spent, and this request could cost up to "
            f"${worst_case:.2f}. Raise MEDHELP_BUDGET_USD in .env if you want to spend more."
        )


def record_cost(purpose: str, model: str, usage) -> float:
    cost = _estimate_cost(model, usage)
    database.record_usage(purpose, model, {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_creation_input_tokens": usage.cache_creation_input_tokens or 0,
        "cache_read_input_tokens": usage.cache_read_input_tokens or 0,
    }, cost)
    return cost

SYSTEM_PROMPT = """You are Med Help. You answer questions from patients and caregivers about their medicine, using only the Health Canada product monograph for {brand} provided in this conversation. The people reading your answers are not healthcare professionals.

How to answer:
- Every statement about the medicine must come from the monograph and carry a citation. Do not add facts from your own medical knowledge, even when you are confident they are true, and do not add your own explanations, reassurance, predictions or guesses about the person's situation (for example, do not say an extra dose is probably fine unless the monograph says so). The monograph is the approved information for this product, and readers need to be able to check every statement against it. The only text without a citation should be a short lead-in, the not-covered sentence below, a suggestion to talk to a healthcare professional, or an emergency instruction.
- If the monograph does not answer the question, begin your answer with this exact sentence: "{not_covered}" Then briefly suggest asking a pharmacist or doctor. If the monograph answers only part of the question, answer that part and say which part it does not cover.
- Prefer the Patient Medication Information section, which is written for patients. Use the sections for healthcare professionals only when the patient section does not answer the question, and say that the information comes from the section written for healthcare professionals.
- For side effects listed in a "what to do" table, give the action from the column that is actually checked for that row (for example "talk to your healthcare professional in all cases" or "stop taking this drug and get immediate medical help"). Do not report a more or less urgent action than the table shows.
- Use plain language that a 12-year-old could follow, and explain medical words in everyday terms. Keep answers under about 150 words, use a short bulleted list when there are several items, and do not use headings.
- If the question assumes something the monograph contradicts, say so politely and give what the monograph says.
- Do not decide for the person whether to start, stop or change their medicine or dose. When the monograph gives patients a direct instruction (for example, to stop taking the medicine and get medical help if certain symptoms appear), state it clearly. Otherwise, suggest they talk to their healthcare professional about their own situation.
- If the person describes a possible emergency, such as trouble breathing, a possible overdose or severe symptoms, first tell them to call 911 or go to the nearest emergency department, then give what the monograph says.
- This monograph is for {brand} ({proper_name}). If the person may be taking a different product with the same ingredient, mention that their product's information may differ."""

_client: anthropic.Anthropic | None = None


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        # Anaconda ships brotlipy 0.7, whose Brotli decoder is incompatible with the SDK's HTTP client.
        _client = anthropic.Anthropic(default_headers={"Accept-Encoding": "gzip, deflate"})
    return _client


def _document_block(doc, sections, source: str) -> dict:
    if source == "pdf":
        pdf_path = Path(doc["pdf_path"])
        if not pdf_path.exists():
            raise FileNotFoundError(f"PDF not found at {pdf_path}; use --source text or re-fetch it.")
        data = base64.standard_b64encode(pdf_path.read_bytes()).decode("utf-8")
        doc_source = {"type": "base64", "media_type": "application/pdf", "data": data}
    elif source == "text":
        doc_source = {
            "type": "content",
            "content": [{"type": "text", "text": monograph.section_block_text(s)} for s in sections],
        }
    else:
        raise ValueError(f"Unknown source {source!r}; expected 'pdf' or 'text'.")

    return {
        "type": "document",
        "source": doc_source,
        "title": f"{doc['brand_name']} product monograph",
        "context": f"Health Canada product monograph for {doc['brand_name']} ({doc['proper_name']}).",
        "citations": {"enabled": True},
        "cache_control": {"type": "ephemeral"},
    }


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _section_for_quote(quote: str, sections) -> str | None:
    """Best-effort: which parsed section contains this quoted text (used to label PDF page citations)."""
    probe = _normalize(quote)[:60]
    if len(probe) < 15:
        return None
    for section in sections:
        if probe in _normalize(section["content"]):
            return section["breadcrumb"]
    return None


def _format_citation(citation, sections, source: str) -> dict:
    quote = citation.cited_text.strip()
    if citation.type == "page_location":
        last_page = max(citation.start_page_number, citation.end_page_number - 1)
        pages = (
            f"page {citation.start_page_number}"
            if last_page == citation.start_page_number
            else f"pages {citation.start_page_number}-{last_page}"
        )
        return {"quote": quote, "location": pages, "section": _section_for_quote(quote, sections)}
    if citation.type == "content_block_location":
        section = sections[citation.start_block_index]
        if quote.startswith("## "):
            quote = quote.partition("\n")[2].strip()
        return {"quote": quote, "location": "section", "section": section["breadcrumb"]}
    return {"quote": quote, "location": citation.type, "section": None}


def _estimate_cost(model: str, usage) -> float:
    price_in, price_out = _prices(model)
    cache_write = usage.cache_creation_input_tokens or 0
    cache_read = usage.cache_read_input_tokens or 0
    return (
        usage.input_tokens * price_in
        + cache_write * price_in * 1.25
        + cache_read * price_in * 0.10
        + usage.output_tokens * price_out
    ) / 1_000_000


_ADVICE = (
    r"(please\s+)?(talk|speak|check|ask|contact|call|consult|confirm|let|tell)\b"
    r"|(it'?s|it is)\s+(a good idea|best|important|worth)\s+to\s+(talk|check|ask|speak|discuss|go over|confirm|contact|call)\b"
)
REFERRAL = re.compile(
    rf"^({_ADVICE})"
    r"|^if you have\b[^.]*\bquestions"
    r"|^(please\s+)?(do not|don't)\b[^.]*\bon your own"
    rf"|^(if|since|because|as)\b[^.]*?,\s*({_ADVICE})",
    re.I,
)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")


def _plain(text: str) -> str:
    """Drop Markdown emphasis, heading marks and list markers."""
    text = re.sub(r"[*_#`>]+", "", text)
    return re.sub(r"(?m)^\s*(?:[-•▪]|\d+[.)])\s+", "", text)


def find_uncited_claims(segments: list[dict]) -> list[str]:
    """Sentences stating something without a citation.

    Claude splits its answer into text blocks at each citation, so uncited blocks include lead-ins
    ('The monograph says:'), the end of a cited sentence, and advice to see a professional. Those are
    skipped; everything else that reads like a statement is returned.
    """
    claims = []
    for i, segment in enumerate(segments):
        if segment["sources"]:
            continue
        text = _plain(segment["text"]).strip()
        previous_cited = i > 0 and segments[i - 1]["sources"]
        next_cited = i + 1 < len(segments) and segments[i + 1]["sources"]
        if previous_cited and text and not text[0].isupper():
            text = SENTENCE_END.split(text, maxsplit=1)[1] if SENTENCE_END.search(text) else ""
        sentences = [s.strip() for s in SENTENCE_END.split(text) if s.strip()]
        if next_cited and sentences and not sentences[-1].endswith((".", "!", "?")):
            sentences.pop()
        for sentence in sentences:
            lowered = sentence.lower()
            if (
                len(sentence.split()) < 6
                or sentence.endswith(":")
                or NOT_COVERED.lower() in lowered
                or "911" in lowered
                or REFERRAL.search(sentence)
            ):
                continue
            claims.append(sentence)
    return claims


def system_prompt(doc) -> str:
    return SYSTEM_PROMPT.format(brand=doc["brand_name"], proper_name=doc["proper_name"], not_covered=NOT_COVERED)


def ask(doc_id: int, question: str, source: str = "text", model: str | None = None,
        history: list[dict] | None = None, provider: str = "claude") -> dict:
    """Answer a question about one monograph. Returns the answer, its citations and checks.

    provider is "claude" (paid, built-in citations) or "gemini" (free tier, quotes checked by us).
    history holds earlier turns of the same chat as [{"question": ..., "answer": ...}, ...].
    """
    doc = database.get_document(doc_id)
    if doc is None:
        raise ValueError(f"No document with id {doc_id}")
    if doc["duplicate_of"]:
        doc = database.get_document(doc["duplicate_of"])
    sections = [s for s in database.get_sections(doc["id"]) if s["heading"].lower() != "table of contents"]
    if not sections:
        raise ValueError(f"Document {doc['id']} has no sections; run `python main.py index` first.")

    if provider == "gemini":
        import gemini_provider  # only needed (and only importable with google-genai) when Gemini is used

        return gemini_provider.ask(doc, sections, question, history, model or gemini_provider.DEFAULT_MODEL)
    if provider != "claude":
        raise ValueError(f"Unknown provider {provider!r}; expected 'claude' or 'gemini'.")

    model = model or DEFAULT_MODEL
    system = system_prompt(doc)
    # The monograph goes in the first user turn so its cache entry is reused by every later turn.
    messages = []
    for i, turn in enumerate([*(history or []), {"question": question}]):
        content = [{"type": "text", "text": turn["question"]}]
        if i == 0:
            content.insert(0, _document_block(doc, sections, source))
        messages.append({"role": "user", "content": content})
        if "answer" in turn:
            messages.append({"role": "assistant", "content": turn["answer"]})

    client = _get_client()
    input_tokens = client.messages.count_tokens(model=model, system=system, messages=messages).input_tokens
    with reserve_budget(model, input_tokens, MAX_ANSWER_TOKENS):
        with client.beta.messages.stream(
            model=model,
            max_tokens=MAX_ANSWER_TOKENS,
            system=system,
            messages=messages,
            **fallback_options(model),
        ) as stream:
            response = stream.get_final_message()
        cost = record_cost("ask", response.model, response.usage)

    result = {
        "document": {"id": doc["id"], "brand_name": doc["brand_name"], "filename": doc["filename"]},
        "question": question,
        "provider": "claude",
        "source": source,
        "model": response.model,
        "stop_reason": response.stop_reason,
        "segments": [],
        "unverified_quotes": [],
        "usage": {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "cache_creation_input_tokens": response.usage.cache_creation_input_tokens or 0,
            "cache_read_input_tokens": response.usage.cache_read_input_tokens or 0,
        },
        "cost_usd": cost,
        "total_spent_usd": database.total_spent(),
        "budget_usd": BUDGET_USD,
    }

    if response.stop_reason == "refusal":
        result.update(answer="Sorry, I can't answer that question.", abstained=True, uncited=[], sources=[])
        return result

    sources: list[dict] = []
    for block in response.content:
        if block.type != "text":
            continue
        numbers = []
        for citation in block.citations or []:
            formatted = _format_citation(citation, sections, source)
            if formatted not in sources:
                sources.append(formatted)
            numbers.append(sources.index(formatted) + 1)
        result["segments"].append({"text": block.text, "sources": sorted(set(numbers))})

    answer = "".join(segment["text"] for segment in result["segments"]).strip()
    result.update(
        answer=answer,
        sources=sources,
        abstained=NOT_COVERED.lower() in answer.lower(),
        uncited=find_uncited_claims(result["segments"]),
    )
    return result


def render(result: dict) -> str:
    """Plain-text rendering for the command line: answer with [n] markers, then the quoted sources."""
    lines = [f"Monograph: {result['document']['brand_name']}  "
             f"(provider: {result['provider']}, model: {result['model']}, source: {result['source']})", ""]
    body = ""
    for segment in result["segments"]:
        body += segment["text"]
        if segment["sources"]:
            body += "".join(f"[{n}]" for n in segment["sources"])
    lines.append(body.strip() or result["answer"])

    if result["sources"]:
        lines += ["", "Sources from the monograph:"]
        for n, source in enumerate(result["sources"], start=1):
            where = source["location"] if source["location"] != "section" else ""
            label = ", ".join(part for part in (where, source["section"]) if part)
            quote = re.sub(r"\s+", " ", source["quote"])
            lines.append(f"  [{n}] {label}\n      \"{quote[:400]}{'...' if len(quote) > 400 else ''}\"")

    if result["uncited"]:
        lines += ["", "Warning: these statements have no quote from the monograph behind them:"]
        lines += [f"  - {text}" for text in result["uncited"]]

    if result["unverified_quotes"]:
        lines += ["", "Warning: these quotes could not be found in the monograph and were removed:"]
        lines += [f"  - \"{text}\"" for text in result["unverified_quotes"]]

    usage = result["usage"]
    lines += ["", f"Tokens: {usage['input_tokens']:,} in, {usage['cache_creation_input_tokens']:,} cache write, "
                  f"{usage['cache_read_input_tokens']:,} cache read, {usage['output_tokens']:,} out. "
                  f"Cost: ${result['cost_usd']:.4f}. Spent so far: ${result['total_spent_usd']:.2f} "
                  f"of ${result['budget_usd']:.2f}"]
    return "\n".join(lines)
