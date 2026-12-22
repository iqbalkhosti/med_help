"""Drug Navigator web app: look up what a medicine's monograph says.

On your computer:  python app.py   then open http://127.0.0.1:5000
On the internet:   see DEPLOY.md. Public mode (public_mode.py) must be on there: without it, anyone
                   could add monographs and spend the API budget.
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
from flask import Flask, Response, abort, jsonify, redirect, render_template, request, send_file
from werkzeug.utils import secure_filename

import database
import fetcher
import library
import monograph
import public_mode
import qa

PROJECT_DIR = Path(__file__).parent
UPLOAD_DIR = PROJECT_DIR / "uploads"
MAX_HISTORY_TURNS = 6
MAX_QUESTION_LENGTH = 1000
MAX_HISTORY_ANSWER_LENGTH = 4000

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


@app.before_request
def public_restrictions():
    if not public_mode.ENABLED:
        return None
    if request.endpoint in public_mode.PRIVATE_ENDPOINTS:
        abort(404)
    if (request.content_length or 0) > 256 * 1024:
        return _error("That request is too large.", 413)
    return None


def _listed() -> list:
    """The medicines to choose from: in public the launch library, on your own computer everything usable."""
    return library.offered() if public_mode.ENABLED else library.usable()


def _available(doc_id: int) -> bool:
    return any(row["id"] == doc_id for row in _listed())


def _wait_message(wait: int, what: str):
    minutes = max(1, round(wait / 60))
    when = f"{minutes} minute{'s' if minutes != 1 else ''}" if minutes < 120 else f"{round(minutes / 60)} hours"
    response, status = _error(f"You've reached the {what} limit for this demo. Try again in about {when}.", 429)
    response.headers["Retry-After"] = str(wait)
    return response, status


def _add_result(doc_id: int) -> str:
    """Run the extraction check on a newly added document and say what came of it."""
    import check_extraction

    doc = database.get_document(doc_id)
    report = check_extraction.check_document(doc)
    check_extraction.save_report(doc, report)
    if report["status"] == "FAIL":
        raise ValueError(f"{doc['brand_name']} was read, but its text did not pass the accuracy check, so you can't "
                         f"ask questions about it: {report['fail'][0]}.")
    return f"{doc['brand_name']} is ready. Choose it from the list."


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "monograph").lower()).strip("-") or "monograph"


# ---------- pages ----------

@app.get("/")
def index():
    return render_template("index.html", public=public_mode.ENABLED)


@app.get("/about")
def about():
    return render_template("about.html", public=public_mode.ENABLED, drugs=library.offered())


@app.get("/healthz")
def healthz():
    return ("ok", 200) if library.offered() else ("no monographs", 503)


@app.after_request
def security_headers(response):
    if response.mimetype != "application/pdf":  # the browser's own PDF viewer needs none of this
        response.headers.setdefault("Content-Security-Policy", (
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"))
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if public_mode.ENABLED:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


# ---------- library ----------

@app.get("/api/drugs")
def list_drugs():
    return jsonify([dict(row) for row in _listed()])


@app.get("/api/providers")
def providers():
    try:
        import gemini_provider

        gemini_ready, gemini_model = gemini_provider.is_configured(), gemini_provider.DEFAULT_MODEL
    except ImportError:
        gemini_ready, gemini_model = False, None
    claude_ready = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    options = [
        {"id": "gemini", "label": "Free · Gemini", "model": gemini_model, "available": gemini_ready,
         "missing": "Add GEMINI_API_KEY to .env to use Gemini."},
        {"id": "claude", "label": "Claude", "model": qa.DEFAULT_MODEL, "available": claude_ready,
         "missing": "Add ANTHROPIC_API_KEY to .env to use Claude."},
    ]
    if public_mode.ENABLED:
        options = [o for o in options if o["id"] in public_mode.PROVIDERS]
    return jsonify(options)


@app.get("/api/usage")
def usage():
    return jsonify({"spent_usd": database.total_spent(), "budget_usd": qa.BUDGET_USD})


@app.get("/download/<int:doc_id>/<kind>")
def download(doc_id: int, kind: str):
    if not _available(doc_id):
        abort(404)
    doc = database.get_document(doc_id)
    name = _slug(doc["brand_name"])
    if kind == "pdf":
        pdf_path = database.pdf_file(doc)
        if pdf_path is None:
            abort(404)
        # ?view shows it in the browser, so that a source can link straight to its page (#page=12).
        return send_file(pdf_path, as_attachment="view" not in request.args, download_name=f"{name}-monograph.pdf")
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
    """Any product in Health Canada's database, by name or DIN."""
    query = " ".join(request.args.get("q", "").split())[:80]
    if len(query) < 2:
        return _error("Type at least 2 characters.")
    if public_mode.ENABLED:
        wait = public_mode.search_limit.try_question(public_mode.client_address(request))
        if wait:
            return _wait_message(wait, "search")
    listed = _listed()
    by_file = {row["filename"].lower(): row["id"] for row in listed}
    try:
        total, products = fetcher.find_products(query)
        for product in products:
            # Every strength has its own DIN but shares one monograph. Only products from the same company
            # with the same first name are worth the extra lookup.
            product["doc_id"] = next((row["id"] for row in listed if row["din"] == product["din"]), None)
            first = product["brand_name"].split()[0].lower()
            if product["doc_id"] is None and any(
                    row["company"] == product["company"] and row["brand_name"].lower().startswith(first) for row in listed):
                link = fetcher.monograph_link(product["drug_code"])
                product["doc_id"] = by_file.get(link.rsplit("/", 1)[1].lower()) if link else None
    except (requests.RequestException, ValueError):
        return _error("Couldn't reach Health Canada's database. Try again in a moment.", 502)
    return jsonify({"total": total, "results": products})


@app.get("/monograph/<int:drug_code>")
def official_monograph(drug_code: int):
    """Send the visitor to a product's official PDF on Health Canada's site."""
    if public_mode.ENABLED:
        wait = public_mode.search_limit.try_question(public_mode.client_address(request))
        if wait:
            return Response("Too many searches. Please try again later.", status=429, mimetype="text/plain")
    try:
        link = fetcher.monograph_link(drug_code)
    except requests.RequestException:
        return Response("Couldn't reach Health Canada's website. Please try again in a moment.", status=502, mimetype="text/plain")
    if link is None:
        return Response("Health Canada has no product monograph PDF for this product. "
                        "Older and some over-the-counter products don't have one.", status=404, mimetype="text/plain")
    return redirect(link)


@app.post("/api/fetch")
def fetch_monograph():
    """Add a product for asking questions. Only its DIN comes from the page; the rest is looked up."""
    din = str((request.get_json(silent=True) or {}).get("din") or "").strip()
    if not (din.isdigit() and len(din) <= 8):
        return _error("That isn't a DIN.")

    def task(progress):
        doc_id, _ = library.import_from_health_canada(din, PROJECT_DIR, progress)
        progress("Checking the text against the PDF...")
        return doc_id, _add_result(doc_id)

    return jsonify(_start_job(f"DIN {din.zfill(8)}", task))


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
        return doc_id, _add_result(doc_id)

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
    if not _available(doc_id):
        return _error("That monograph isn't in the library any more.", 404)

    history = []
    for turn in (data.get("history") or [])[-MAX_HISTORY_TURNS:]:
        if isinstance(turn, dict) and turn.get("question") and turn.get("answer"):
            history.append({
                "question": str(turn["question"])[:MAX_QUESTION_LENGTH],
                "answer": str(turn["answer"])[:MAX_HISTORY_ANSWER_LENGTH],
            })

    provider = data.get("provider", "claude")
    if provider not in ("claude", "gemini"):
        return _error("Unknown AI option.")
    if public_mode.ENABLED:
        if provider not in public_mode.PROVIDERS:
            return _error("That AI option isn't available here.")
        wait = public_mode.visitor_limit.try_question(public_mode.client_address(request))
        if wait:
            return _wait_message(wait, "question")

    try:
        result = qa.ask(doc_id, question, history=history, provider=provider)
    except qa.BudgetExceeded as error:
        if public_mode.ENABLED:
            return _error("This demo has used up its budget for now. Please try again tomorrow.", 503)
        return _error(str(error), 402)
    except qa.ProviderError as error:
        return _error(str(error), 502)
    except anthropic.BadRequestError as error:
        if "usage limits" in error.message:
            if public_mode.ENABLED:
                return _error("This demo has used up its budget for now. Please try again later.", 503)
            return _error("The Anthropic account's spend limit has been reached.", 402)
        if public_mode.ENABLED:
            return _error("The AI service couldn't answer that. Try rephrasing the question.", 502)
        return _error(f"The AI service rejected the request: {error.message}", 502)
    except anthropic.AuthenticationError:
        if public_mode.ENABLED:
            return _error("The AI service isn't available right now. Please try again later.", 503)
        return _error("The Anthropic API key is missing or invalid. Check the .env file.", 500)
    except anthropic.APIConnectionError:
        return _error("Couldn't reach the AI service. Check the internet connection.", 502)
    except anthropic.APIStatusError as error:
        return _error(f"The AI service returned an error ({error.status_code}). Try again.", 502)
    if public_mode.ENABLED:
        for private in ("cost_usd", "total_spent_usd", "budget_usd", "usage"):
            result.pop(private, None)
    return jsonify(result)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
