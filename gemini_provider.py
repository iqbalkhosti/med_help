"""Draft answers with Google's Gemini API (free tier). The draft is checked by grounding.py."""
import json
import os
import re
import time

from google import genai
from google.genai import errors, types
from pydantic import ValidationError

import database
import grounding
import qa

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

EXAMPLE = {
    "status": "answered", "asks_for_personal_advice": False, "possible_emergency": False,
    "statements": [{"text": "...", "quotes": [{"section": 3, "text": "..."}]}], "unanswered_part": "",
}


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


def draft(doc, sections_text: str, question: str, history: list[dict], model: str) -> tuple[grounding.Draft, str, dict]:
    """(draft, model that answered, token usage)."""
    contents = []
    for turn in history:
        contents.append(types.Content(role="user", parts=[types.Part(text=f"Question: {turn['question']}")]))
        contents.append(types.Content(role="model", parts=[types.Part(text=f"(Answer shown to the reader) {turn['answer']}")]))
    contents.append(types.Content(role="user", parts=[types.Part(
        text=f"Sections of the {doc['brand_name']} product monograph:\n\n{sections_text}\n\nQuestion: {question}")]))
    config = types.GenerateContentConfig(
        system_instruction=qa.system_prompt(doc) + "\n\nReply with only the JSON object, shaped like:\n" + json.dumps(EXAMPLE),
        response_mime_type="application/json",
        max_output_tokens=qa.MAX_ANSWER_TOKENS,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )
    response, model = _generate(model, contents, config)
    meta = response.usage_metadata
    usage = {
        "input_tokens": (meta.prompt_token_count or 0) - (meta.cached_content_token_count or 0),
        "output_tokens": (meta.candidates_token_count or 0) + (meta.thoughts_token_count or 0),
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": meta.cached_content_token_count or 0,
    }
    database.record_usage("ask", model, usage, 0.0)  # free tier: nothing is charged
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", (response.text or "").strip())
    try:
        return grounding.Draft.model_validate_json(raw), model, usage
    except ValidationError as error:
        raise GeminiError("Gemini didn't return a usable answer. Try asking again.") from error
