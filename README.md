# Drug Navigator

Ask a question about a medicine and get an answer taken from its Health Canada product monograph, with the exact passage and page number beside it.

**Live demo: https://med-help.fly.dev** (the first visit may take a few seconds while the server wakes up)

> **AI can make mistakes.** This is a student portfolio project, not a medical service. It has not been clinically validated or reviewed by a pharmacist or doctor. Do not use it to make decisions about your health. It is not affiliated with Health Canada.

## Why

A product monograph is the official document describing a medicine in Canada. Monographs are long, technical PDFs, so a simple question such as "what if I miss a dose?" can be hard to answer from one. A general chatbot answers easily, but you can't tell where the answer came from. Drug Navigator answers only from the monograph and shows you where to check.

## What it does

- Answers questions about ten medicines: Alesse, Cialis, Cipralex, Glucophage, Lipitor, Norvasc, Pantoloc, pms-Nitrofurantoin BID, Propecia and Synthroid.
- Shows the quoted passage for each statement, with a link that opens the PDF at that page.
- Finds other human medicines in Health Canada's Drug Product Database by name or DIN, and opens the official PDF if there is one.
- Says so when the monograph doesn't cover something, and declines to give personal medical advice.

## How it works

1. **Reading the PDF.** [Docling](https://github.com/docling-project/docling) extracts the text and tables. A second, independent extraction with PDFium is compared with it. Monographs that fail the comparison are not offered.
2. **Finding the right sections.** Key safety sections and the patient leaflet are always included. BM25 keyword search adds the other sections that match the question.
3. **Drafting.** Claude returns short statements, each with word-for-word quotes, in a fixed JSON format.
4. **Checking, in ordinary code.** Each quote must really be in the monograph. Numbers, units, negations and urgent instructions must match the quoted text. Statements that fail are removed.
5. **Before saying "not covered"**, the whole monograph is read again.

Emergency and personal-advice wording is fixed text, not written by the AI.

These checks can't catch everything. An answer can still misread a real passage or leave out something important.

## Test results

There are 47 test questions: 26 about Glucophage and 21 across the ten medicines. They include questions with false assumptions, emergencies, and things the monograph doesn't say.

| Run (22 December 2026, Claude Sonnet 5) | Passed |
|---|---|
| Full run | 42 of 47 |
| The 10 questions affected by the fixes that followed | 10 of 10 |

- All 47 questions have not been rerun together since those fixes, and two of the expected results were loosened because they were too strict.
- **The expected answers were written with AI and have not yet been verified by a person.** Treat these numbers as a development check, not a measure of accuracy.

There are also 76 automated tests of the code. They make no paid API calls.

## Cost and abuse limits

- Prompt caching keeps the fixed part of each monograph cheap to reuse. On average a first question cost about 4 cents, and a follow-up within five minutes about 1.4 cents.
- The worst-case cost of each question is reserved before it is sent, so the daily and total budgets hold even when several people ask at once.
- Visitors are limited to 10 questions an hour and 30 a day. Uploading and adding medicines are off on the public site.
- Questions are not saved by the site. They are sent to Anthropic to be answered.

## Run it on your computer

You need Python 3.11 or newer and an [Anthropic API key](https://console.anthropic.com).

```bash
git clone https://github.com/iqbalkhosti/med_help.git
cd med_help
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-server.txt
cp .env.example .env      # then put your key in .env
python app.py             # http://127.0.0.1:5000
```

This includes the ten medicines. To add others from the page or upload PDFs, also run `pip install -r requirements.txt`. Reading a new monograph takes a few minutes.

| Command | What it does |
|---|---|
| `python -m pytest tests -q` | Run the automated tests (`pip install pytest` first) |
| `python run_eval.py evals/launch_library.json` | Run a set of test questions (uses paid API credit) |
| `python main.py add-to-site <DIN or name>` | Add a medicine to the public list, if it passes the extraction check |

[DEPLOY.md](DEPLOY.md) explains how to put it online.

## Main files

| File | Purpose |
|---|---|
| `pdf_parser.py`, `docling_text.py`, `pdftext.py`, `action_tables.py` | Read monographs |
| `check_extraction.py` | Compare the two extractions |
| `retrieval.py` | Choose the sections to send |
| `qa.py`, `grounding.py` | Ask the model, check its answer, keep to the budget |
| `fetcher.py`, `library.py` | Search Health Canada and manage the medicine list |
| `app.py`, `public_mode.py` | Website and public limits |

Built with Python, Flask, SQLite, Docling, the Claude API and plain JavaScript, and hosted on Fly.io.

The monographs belong to the companies that wrote them and are published by Health Canada.
