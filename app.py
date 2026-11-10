"""Med Help web app: chat about one drug's monograph, add monographs, download them.

Run:  python app.py   then open http://127.0.0.1:5000

There are no accounts, so anyone who can reach the app can spend the API budget.
It only listens on this computer (127.0.0.1); don't expose it to the internet as-is.
"""
import json
import os
import queue
import re
import threading
import uuid
from pathlib import Path

import anthropic
import requests
from flask import Flask, Response, abort, jsonify, render_template, request, send_file
from werkzeug.utils import secure_filename

import database
import fetcher
import library
import monograph
import qa

PROJECT_DIR = Path(__file__).parent
UPLOAD_DIR = PROJECT_DIR / "uploads"
MAX_HISTORY_TURNS = 6
MAX_QUESTION_LENGTH = 1000

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024


# ---------- background jobs: parsing a PDF takes 10-60 seconds ----------

jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()
job_queue: queue.Queue = queue.Queue()


def _update_job(job_id: str, **fields) -> None:
    with jobs_lock:
        jobs[job_id].update(fields)


def _job_worker() -> None:
    # One worker, so only one PDF is parsed at a time (Docling uses a lot of memory).
    while True:
        job_id, task = job_queue.get()
        _update_job(job_id, status="running")
        try:
            doc_id, message = task(lambda text: _update_job(job_id, message=text))
            _update_job(job_id, status="done", doc_id=doc_id, message=message)
        except Exception as error:
            _update_job(job_id, status="error", message=str(error) or error.__class__.__name__)
        finally:
            job_queue.task_done()


threading.Thread(target=_job_worker, daemon=True).start()


def _start_job(label: str, task) -> dict:
    job_id = uuid.uuid4().hex[:12]
    with jobs_lock:
        jobs[job_id] = {"id": job_id, "label": label, "status": "queued",
                        "message": "Waiting to start...", "doc_id": None}
        snapshot = dict(jobs[job_id])
    job_queue.put((job_id, task))
    return snapshot


def _error(message: str, status: int = 400):
    return jsonify({"error": message}), status


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "monograph").lower()).strip("-") or "monograph"


# ---------- pages ----------

@app.get("/")
def index():
    return render_template("index.html")


# ---------- library ----------

@app.get("/api/drugs")
def list_drugs():
    return jsonify([dict(row) for row in database.library_summary()])


@app.get("/api/providers")
def providers():
    try:
        import gemini_provider

        gemini_ready, gemini_model = gemini_provider.is_configured(), gemini_provider.DEFAULT_MODEL
    except ImportError:
        gemini_ready, gemini_model = False, None
    claude_ready = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    return jsonify([
        {"id": "gemini", "label": "Free · Gemini", "model": gemini_model, "available": gemini_ready,
         "missing": "Add GEMINI_API_KEY to .env to use Gemini."},
        {"id": "claude", "label": "Claude", "model": qa.DEFAULT_MODEL, "available": claude_ready,
         "missing": "Add ANTHROPIC_API_KEY to .env to use Claude."},
    ])


@app.get("/api/usage")
def usage():
    return jsonify({"spent_usd": database.total_spent(), "budget_usd": qa.BUDGET_USD})


@app.get("/download/<int:doc_id>/<kind>")
def download(doc_id: int, kind: str):
    doc = database.get_document(doc_id)
    if doc is None:
        abort(404)
    name = _slug(doc["brand_name"])
    if kind == "pdf":
        pdf_path = Path(doc["pdf_path"])
        if not pdf_path.exists():
            abort(404)
        return send_file(pdf_path, as_attachment=True, download_name=f"{name}-monograph.pdf")
    if kind == "json":
        body = json.dumps(monograph.readable_json(json.loads(doc["json"])), indent=2, ensure_ascii=False)
        mimetype, extension = "application/json", "json"
    elif kind == "md":
        body = monograph.readable_markdown(doc["markdown"])
        mimetype, extension = "text/markdown", "md"
    else:
        abort(404)
    return Response(body, mimetype=f"{mimetype}; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="{name}-monograph.{extension}"'
    })


# ---------- adding monographs ----------

@app.get("/api/search")
def search():
    query = request.args.get("q", "").strip()
    if len(query) < 2:
        return _error("Type at least 2 characters.")
    try:
        products = fetcher.search_products(query)
    except requests.RequestException:
        return _error("Couldn't reach Health Canada's Drug Product Database. Try again in a moment.", 502)
    known_dins = {row["din"] for row in database.library_summary() if row["din"]}
    results = [{
        "drug_code": p["drug_code"],
        "brand_name": p["brand_name"],
        "din": p["drug_identification_number"],
        "company": p["company_name"],
        "in_library": p["drug_identification_number"] in known_dins,
    } for p in products[:30]]
    return jsonify({"total": len(products), "results": results})


@app.post("/api/fetch")
def fetch_monograph():
    data = request.get_json(silent=True) or {}
    try:
        drug_code = int(data["drug_code"])
    except (KeyError, TypeError, ValueError):
        return _error("Missing product to fetch.")
    brand_name = str(data.get("brand_name") or "").strip() or None
    din = str(data.get("din") or "").strip() or None

    def task(progress):
        progress("Finding the monograph on Health Canada...")
        pdf_path = fetcher.download_monograph(drug_code, PROJECT_DIR)
        if pdf_path is None:
            raise ValueError("Health Canada doesn't have a product monograph PDF for this product.")
        existing = database.get_document_by_filename(pdf_path.name)
        if existing:
            doc_id = existing["duplicate_of"] or existing["id"]
            return doc_id, f"{database.get_document(doc_id)['brand_name']} is already in your library."
        progress("Reading the monograph (this can take a minute)...")
        doc_id = library.ingest_pdf(pdf_path, source="health_canada", din=din, brand_name=brand_name)
        return doc_id, f"Added {database.get_document(doc_id)['brand_name']}."

    return jsonify(_start_job(f"Health Canada: {brand_name or drug_code}", task))


@app.post("/api/upload")
def upload_pdf():
    file = request.files.get("pdf")
    if file is None or not file.filename:
        return _error("Choose a PDF file first.")
    if file.stream.read(5) != b"%PDF-":
        return _error("That file isn't a PDF.")
    file.stream.seek(0)

    UPLOAD_DIR.mkdir(exist_ok=True)
    stem = Path(secure_filename(file.filename)).stem or "upload"
    pdf_path, counter = UPLOAD_DIR / f"{stem}.pdf", 1
    while pdf_path.exists() or database.get_document_by_filename(pdf_path.name):
        counter += 1
        pdf_path = UPLOAD_DIR / f"{stem}-{counter}.pdf"
    file.save(pdf_path)

    def task(progress):
        progress("Reading the PDF (this can take a minute)...")
        doc_id = library.ingest_pdf(pdf_path, source="upload")
        doc = database.get_document(doc_id)
        if doc["filename"] != pdf_path.name:
            return doc_id, f"This PDF is the same as {doc['brand_name']}, which is already in your library."
        return doc_id, f"Added {doc['brand_name']}."

    return jsonify(_start_job(f"Upload: {file.filename}", task))


@app.get("/api/jobs/<job_id>")
def job_status(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)
        return jsonify(dict(job)) if job else _error("Unknown job.", 404)


# ---------- chat ----------

@app.post("/api/ask")
def ask():
    data = request.get_json(silent=True) or {}
    question = str(data.get("question") or "").strip()
    if not question:
        return _error("Type a question first.")
    if len(question) > MAX_QUESTION_LENGTH:
        return _error(f"Please keep questions under {MAX_QUESTION_LENGTH} characters.")
    try:
        doc_id = int(data["doc_id"])
    except (KeyError, TypeError, ValueError):
        return _error("Choose a medicine first.")
    if database.get_document(doc_id) is None:
        return _error("That monograph isn't in the library any more.", 404)

    history = []
    for turn in (data.get("history") or [])[-MAX_HISTORY_TURNS:]:
        if isinstance(turn, dict) and turn.get("question") and turn.get("answer"):
            history.append({"question": str(turn["question"]), "answer": str(turn["answer"])})

    provider = data.get("provider", "claude")
    if provider not in ("claude", "gemini"):
        return _error("Unknown AI option.")

    try:
        result = qa.ask(doc_id, question, history=history, provider=provider)
    except qa.BudgetExceeded as error:
        return _error(str(error), 402)
    except qa.ProviderError as error:
        return _error(str(error), 502)
    except anthropic.BadRequestError as error:
        if "usage limits" in error.message:
            return _error("The Anthropic account's spend limit has been reached.", 402)
        return _error(f"The AI service rejected the request: {error.message}", 502)
    except anthropic.AuthenticationError:
        return _error("The Anthropic API key is missing or invalid. Check the .env file.", 500)
    except anthropic.APIConnectionError:
        return _error("Couldn't reach the AI service. Check the internet connection.", 502)
    except anthropic.APIStatusError as error:
        return _error(f"The AI service returned an error ({error.status_code}). Try again.", 502)
    return jsonify(result)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
