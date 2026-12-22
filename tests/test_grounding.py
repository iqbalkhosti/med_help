"""The rules that decide what an answer may show. No test here calls an AI service."""
import json
from types import SimpleNamespace

import pytest

import database
import grounding
import library
import qa
import retrieval
from grounding import Draft, Passages, Quote, Statement

LEAFLET = """## Patient Medication Information > Serious side effects

| Symptom / effect | Only if severe | In all cases | Stop |
|---|---|---|---|
| Pancreatitis (inflammation of the pancreas): upper abdominal pain, fever | | | ✓ Stop taking drug and get immediate medical help |
| Liver problems: yellow skin | | ✓ Talk to your healthcare professional: In all cases | |

Do not take DRUGEX with grapefruit juice. Store at 15 to 30°C. Take 2.5 mg once daily. The maximum is 2,550 mg a day.
- Take DRUGEX with food.
"""
PASSAGES = Passages({7: LEAFLET, 8: "## Overdose\n\nIf you take too much, call 1-844-764-7669."})
CRUMBS = {7: "Patient Medication Information > Serious side effects", 8: "Overdose"}


def build(*statements, question="q", everything=True, **fields):
    draft = Draft(status=fields.pop("status", "answered"), statements=[
        Statement(text=text, quotes=[Quote(section=7, text=q) for q in quotes]) for text, *quotes in statements], **fields)
    return grounding.assemble(draft, PASSAGES, CRUMBS, question, "DRUGEX", everything)


def test_the_lipitor_answer_that_softened_the_instruction():
    result = build(
        ("If you have symptoms of pancreatitis, stop taking the drug and get immediate medical help.",
         "Pancreatitis (inflammation of the pancreas): upper abdominal pain, fever | | | ✓ Stop taking drug and get immediate medical help"),
        ("If your symptoms are mild, it's still a good idea to talk to your doctor promptly.",))
    assert "stop taking the drug and get immediate medical help" in result["answer"]
    assert "mild" not in result["answer"]
    assert len(result["removed"]) == 1 and result["outcome"] == "answered"


def test_source_shown_is_the_whole_row_or_sentence():
    row = build(("Pancreatitis needs immediate help.", "upper abdominal pain, fever"))["sources"][0]["quote"]
    assert row.startswith("| Pancreatitis") and "Stop taking drug" in row
    assert build(("Keep it at 15 to 30°C.", "at 15 to 30°C"))["sources"][0]["quote"] == "Store at 15 to 30°C."


@pytest.mark.parametrize("text,quote", [
    ("Grapefruit is fine.", "DRUGEX is safe with grapefruit juice."),   # invented
    ("Take with grapefruit.", "take DRUGEX with grapefruit juice"),     # the 'not' was cut off
    ("Do things.", "Do not ... with grapefruit juice"),                 # stitched together
    ("Take it.", "with food"),                                          # too short to prove anything
    ("Take 5 mg once daily.", "5 mg once daily"),                       # really '2.5 mg once daily'
    ("Take 25 mg once daily.", "Take 2.5 mg once daily."),              # decimal slip
    ("Take 2.5 mcg once daily.", "Take 2.5 mg once daily."),            # unit slip
    ("The most is 2.55 g a day.", "The maximum is 2,550 mg a day."),    # converted
    ("Take it three times a day.", "Take 2.5 mg once daily."),          # number written as a word
])
def test_bad_statements_are_never_shown(text, quote):
    result = build((text, quote))
    assert text not in result["answer"] and result["outcome"] == "unverified"
    assert result["answer"].startswith("I couldn't match") and result["abstained"]


@pytest.mark.parametrize("text,quote", [
    ("Do not take it with grapefruit juice.", "Do not take DRUGEX with  grapefruit juice"),
    ("It must not be taken with grapefruit juice.", "take DRUGEX with grapefruit juice"),  # keeps the 'not' itself
    ("The most you can take is 2550 mg a day.", "The maximum is 2,550 mg a day."),
    ("Store between 15 and 30 °C.", "Store at 15 to 30°C."),
    ("Take DRUGEX 2.50 mg once a day.", "Take 2.5 mg once daily."),
    ("- Take it with food.", "Take DRUGEX with food."),
    ("There are two ways: with food or with milk.", "Take DRUGEX with food."),
])
def test_good_statements_are_kept(text, quote):
    result = build((text, quote))
    assert result["outcome"] == "answered" and result["removed"] == []
    assert result["segments"][0]["sources"] == [1]


ACTION = "Stop taking drug and get immediate medical help"
TWO_ROWS = f"""| Rash | | | ✓ {ACTION} |
| Pancreatitis: abdominal pain | | | ✓ {ACTION} |
| Liver problems | | ✓ Talk to your healthcare professional: In all cases | |"""


def rows(text, *quotes):
    draft = Draft(status="answered", statements=[Statement(text=text, quotes=[Quote(section=1, text=q) for q in quotes])])
    return grounding.assemble(draft, Passages({1: TWO_ROWS}), {1: "Side effects"}, "q", "DRUGEX", True)


def test_an_action_repeated_in_many_rows_is_tied_to_the_right_one():
    result = rows("For pancreatitis, stop taking it and get immediate help.", ACTION, "Pancreatitis: abdominal pain")
    assert [s["quote"][:14] for s in result["sources"]] == ["| Pancreatitis"]
    assert rows("Stop taking it and get immediate help.", ACTION)["outcome"] == "unverified"


@pytest.mark.parametrize("text,quote", [
    ("For pancreatitis, talk to your healthcare professional in all cases.", "Pancreatitis: abdominal pain"),  # less urgent
    ("For pancreatitis, get help only if it is severe.", "Pancreatitis: abdominal pain"),
    ("For liver problems, stop taking it and get immediate help.", "Liver problems | | ✓ Talk to your"),       # more urgent
])
def test_the_urgency_of_another_row_is_refused(text, quote):
    assert rows(text, quote)["outcome"] == "unverified"


def several_rows(*statements):
    draft = Draft(status="answered", statements=[Statement(text=t, quotes=[Quote(section=1, text=q)]) for t, q in statements])
    return grounding.assemble(draft, Passages({1: TWO_ROWS}), {1: "Side effects"}, "q", "DRUGEX", True)


def test_an_action_can_carry_on_from_the_statement_before():
    result = several_rows(("This matches pancreatitis.", "Pancreatitis: abdominal pain"), ("Stop taking it and get immediate help.", ACTION))
    assert result["removed"] == [] and len(result["sources"]) == 1
    unclear = several_rows(("This matches pancreatitis.", "Pancreatitis: abdominal pain"), ("Or a rash.", f"Rash | | | ✓ {ACTION}"), ("Stop taking it and get immediate help.", ACTION))
    assert len(unclear["removed"]) == 1


def test_the_reader_is_told_when_an_instruction_was_removed():
    result = several_rows(("This matches pancreatitis.", "Pancreatitis: abdominal pain"), ("Stop taking it at once.", "Stop it at once and call"))
    assert grounding.LEFT_OUT in result["answer"]
    assert grounding.LEFT_OUT not in build(("Take it with food.", "Take DRUGEX with food."), ("It is nice.",))["answer"]


def test_numbers_from_the_question():
    food = "Take DRUGEX with food."
    assert build(("Your 14-year-old should take it with food.", food), question="Can my 14 year old take it?")["outcome"] == "answered"
    # Repeating a dose the person suggested would read as agreeing with it.
    assert build(("Yes, take 500 mg with food.", food), question="Can I take 500 mg?")["outcome"] == "unverified"


def test_fixed_wording_is_ours_not_the_models():
    good = ("Take it with food.", "Take DRUGEX with food.")
    result = build(good, asks_for_personal_advice=True, possible_emergency=True)
    assert result["answer"].index("call 911") < result["answer"].index("with food") < result["answer"].index("can't tell you what is right")
    assert "couldn't find anything in the monograph about: price" in build(good, unanswered_part="price")["answer"]
    assert "500" not in build(good, unanswered_part="whether 500 mg is safe")["answer"]


def test_not_covered_is_only_claimed_after_reading_everything():
    assert build(status="not_covered")["answer"].startswith(grounding.NOT_COVERED)
    partial = build(status="not_covered", everything=False)
    assert grounding.NOT_COVERED not in partial["answer"] and partial["abstained"]
    assert build(status="off_topic")["answer"] == grounding.OFF_TOPIC


def test_wrong_section_number_is_corrected():
    result = grounding.assemble(
        Draft(status="answered", statements=[Statement(text="Call if you take too much.", quotes=[Quote(section=7, text="If you take too much, call")])]),
        PASSAGES, CRUMBS, "q", "DRUGEX", True)
    assert result["sources"][0]["section"] == "Overdose"


# ---------- on the real library ----------

@pytest.fixture(params=[r["brand_name"] for r in library.offered()])
def sections(request):
    row = next(r for r in library.offered() if r["brand_name"] == request.param)
    return [s for s in database.get_sections(row["id"]) if not retrieval.is_contents(s)]


def test_leaflet_contraindications_and_dosing_are_always_sent(sections):
    core, extra = retrieval.split_context(sections, "does it interact with alcohol", qa.EXTRA_CHARS)
    assert not set(core) & set(extra)
    assert {i for i, s in enumerate(sections) if s["part"] == "patient"} <= set(core)
    sent = " ".join(sections[i]["breadcrumb"].lower() for i in core if sections[i]["part"] == "professional")
    for needed in ("contraindications", "indications", "dosage and administration", "overdos"):
        assert needed in sent


class FakeClaude:
    """Replies with the given drafts, one per call, and records what it was sent."""

    def __init__(self, *drafts):
        self.drafts, self.sent = list(drafts), []
        self.messages = SimpleNamespace(count_tokens=lambda **_: SimpleNamespace(input_tokens=1000))
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **request):
        self.sent.append(json.dumps(request["messages"]))
        usage = SimpleNamespace(input_tokens=10, output_tokens=10, cache_creation_input_tokens=0, cache_read_input_tokens=0)
        text = self.drafts.pop(0)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], usage=usage, model="fake", stop_reason="end_turn")


@pytest.fixture
def lipitor():
    return next(r["id"] for r in library.offered() if r["brand_name"] == "LIPITOR")


def test_whole_monograph_is_read_before_saying_not_covered(monkeypatch, lipitor):
    client = FakeClaude('{"status": "not_covered"}', '{"status": "not_covered"}')
    monkeypatch.setattr(qa, "_get_client", lambda: client)
    result = qa.ask(lipitor, "Is it gluten free?")
    assert len(client.sent) == 2 and len(client.sent[1]) > 2 * len(client.sent[0])
    assert result["answer"].startswith(grounding.NOT_COVERED)


def test_off_topic_questions_do_not_cost_a_second_read(monkeypatch, lipitor):
    client = FakeClaude('{"status": "off_topic"}')
    monkeypatch.setattr(qa, "_get_client", lambda: client)
    assert qa.ask(lipitor, "Write me a poem")["answer"] == grounding.OFF_TOPIC


def test_answer_carries_page_date_and_link(monkeypatch, lipitor):
    client = FakeClaude(json.dumps({"status": "answered", "statements": [{
        "text": "For pancreatitis, stop taking the drug and get immediate medical help.",
        "quotes": [{"section": 0, "text": "Pancreatitis (inflammation of the pancreas): upper abdominal pain"}]}]}))
    monkeypatch.setattr(qa, "_get_client", lambda: client)
    result = qa.ask(lipitor, "pancreatitis?")
    assert result["sources"][0]["page"] == 59  # checked by eye against the PDF
    assert result["document"]["version_date"] == "2025-07-22" and result["document"]["source_url"].startswith("https://pdf.hres.ca/")


def test_unreadable_reply_is_an_error_not_an_answer(monkeypatch, lipitor):
    monkeypatch.setattr(qa, "_get_client", lambda: FakeClaude('{"status": "answ'))
    with pytest.raises(qa.ProviderError):
        qa.ask(lipitor, "x")
