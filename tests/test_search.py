"""Finding any product by name or DIN, and what may be done with it. Health Canada is faked here."""
import pytest
import requests

import app as web
import database
import fetcher
import library
import public_mode

NORVASC_PDF = "https://pdf.hres.ca/dpd_pm/00071908.PDF"


def product(code, name, din, company="BGP PHARMA ULC", kind="Human"):
    return {"drug_code": code, "brand_name": name, "drug_identification_number": din, "company_name": company, "class_name": kind}


CATALOGUE = [
    product(1, "NORVASC", "00878901", "UPJOHN CANADA ULC"),
    product(2, "NORVASC", "00878928"),
    product(3, "NORVASC   10MG", "00878936"),
    product(4, "SUPER NORVASC", "11111111", "OTHER INC"),
    product(5, "NORVASC FOR DOGS", "22222222", kind="Veterinary"),
]
MARKETED = {2, 3, 4}


@pytest.fixture(autouse=True)
def health_canada(monkeypatch):
    asked = []

    def search(query, marketed_only=False):
        asked.append(query)
        return [p for p in CATALOGUE if (p["drug_identification_number"] == query.zfill(8) if query.isdigit()
                else query.lower() in p["brand_name"].lower()) and (not marketed_only or p["drug_code"] in MARKETED)]

    monkeypatch.setattr(fetcher, "search_products", search)
    monkeypatch.setattr(fetcher, "_monograph_of", lambda code: (NORVASC_PDF, "2023-08-02") if code in (2, 3) else None)
    return asked


@pytest.fixture
def public(monkeypatch):
    monkeypatch.setattr(public_mode, "ENABLED", True)
    monkeypatch.setattr(public_mode, "search_limit", public_mode.VisitorLimit(5, 9))
    return web.app.test_client()


def test_results_put_marketed_products_first_and_leave_out_animals(public):
    found = public.get("/api/search?q=norvasc").get_json()
    assert found["total"] == 4
    assert [(p["brand_name"], p["marketed"]) for p in found["results"]] == [
        ("NORVASC", True), ("NORVASC 10MG", True), ("SUPER NORVASC", True), ("NORVASC", False)]


def test_other_strengths_lead_to_the_same_checked_monograph(public):
    norvasc = next(r["id"] for r in library.offered() if r["brand_name"] == "NORVASC")
    found = {p["din"]: p["doc_id"] for p in public.get("/api/search?q=norvasc").get_json()["results"]}
    assert found["00878928"] == found["00878936"] == norvasc
    assert found["11111111"] is None and found["00878901"] is None  # another company's product


def test_search_by_din_with_or_without_leading_zeros(public):
    for din in ("00878928", "878928"):
        assert [p["din"] for p in public.get(f"/api/search?q={din}").get_json()["results"]] == ["00878928"]


def test_get_pdf_goes_to_health_canada(public):
    reply = public.get("/monograph/2")
    assert reply.status_code == 302 and reply.headers["Location"] == NORVASC_PDF
    missing = public.get("/monograph/4")
    assert missing.status_code == 404 and b"no product monograph PDF" in missing.data


def test_searches_are_limited_in_public(public, health_canada):
    assert [public.get("/api/search?q=norvasc").status_code for _ in range(6)] == [200] * 5 + [429]
    assert public.get("/monograph/2").status_code == 429


def test_health_canada_being_down_is_explained(public, monkeypatch):
    def down(*_):
        raise requests.ConnectionError

    monkeypatch.setattr(fetcher, "find_products", down)
    reply = public.get("/api/search?q=norvasc")
    assert reply.status_code == 502 and "Health Canada" in reply.get_json()["error"]


def test_a_medicine_added_on_this_computer_shows_up_in_the_list():
    """It used to be stored but never listed."""
    here = {d["brand_name"] for d in web.app.test_client().get("/api/drugs").get_json()}
    offered = {r["brand_name"] for r in library.offered()}
    extra = {r["brand_name"] for r in database.library_summary() if r["gate_status"] in ("PASS", "REVIEW")} - offered
    failed = {r["brand_name"] for r in database.library_summary() if r["gate_status"] == "FAIL"}
    assert offered <= here and extra <= here and not failed & here


def test_adding_takes_only_the_din_from_the_page(monkeypatch):
    seen = {}
    monkeypatch.setattr(library, "import_from_health_canada", lambda din, *_: seen.update(din=din) or (2, {}))
    monkeypatch.setattr(web, "_start_job", lambda label, task: seen.update(result=task(lambda _: None)) or {"id": "x"})
    monkeypatch.setattr(web, "_add_result", lambda doc_id: "ready")
    client = web.app.test_client()
    assert client.post("/api/fetch", json={"din": "00878928", "brand_name": "TYLENOL"}).status_code == 200
    assert seen["din"] == "00878928" and seen["result"] == (2, "ready")
    assert client.post("/api/fetch", json={"din": "../x"}).status_code == 400
