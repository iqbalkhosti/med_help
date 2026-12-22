"""Fetch drug product monographs from Health Canada's Drug Product Database.

Flow: search the DPD API by brand name or DIN -> get the drug_code ->
scrape the product info page for the monograph PDF link on pdf.hres.ca ->
download the PDF.
"""
import concurrent.futures
import functools
import re
from pathlib import Path

import requests

API_BASE = "https://health-products.canada.ca/api/drug/drugproduct/"
INGREDIENT_API = "https://health-products.canada.ca/api/drug/activeingredient/"
STATUS_API = "https://health-products.canada.ca/api/drug/status/"
INFO_PAGE = "https://health-products.canada.ca/dpd-bdpp/info?lang=eng&code={drug_code}"
PM_LINK_PATTERN = re.compile(r'href="(https://pdf\.hres\.ca/dpd_pm/\d+\.PDF)"', re.IGNORECASE)

HEADERS = {"User-Agent": "DrugNavigator/1.0 (student portfolio project)"}


def search_products(query: str, marketed_only: bool = False) -> list[dict]:
    """Search the DPD API. An all-digit query is treated as a DIN, otherwise a brand name."""
    query = query.strip()
    if query.isdigit():
        params = {"din": query.zfill(8), "type": "json"}
    else:
        params = {"brandname": query, "type": "json"}
    if marketed_only:
        params["status"] = 2
    response = requests.get(API_BASE, params=params, headers=HEADERS, timeout=30)
    response.raise_for_status()
    data = response.json()
    # The API returns a dict (not a list) when there is a single exact match
    if isinstance(data, dict):
        return [data]
    return data


def lookup_ingredients(brand_name: str | None, din: str | None = None) -> list[str]:
    """Active ingredient names (lower case) for a product, looked up by DIN or exact brand name."""
    query = din or brand_name
    if not query:
        return []
    products = search_products(query)
    if not din:
        products = [p for p in products if p["brand_name"].strip().lower() == brand_name.strip().lower()]
    if not products:
        return []
    response = requests.get(
        INGREDIENT_API,
        params={"id": products[0]["drug_code"], "type": "json"},
        headers=HEADERS,
        timeout=30,
    )
    response.raise_for_status()
    data = response.json()
    if isinstance(data, dict):
        data = [data]
    return sorted({item["ingredient_name"].strip().lower() for item in data})


def find_monograph(drug_code: int) -> tuple[str, str | None] | None:
    """(PDF link, monograph date as YYYY-MM-DD) from the DPD product info page, or None."""
    response = requests.get(INFO_PAGE.format(drug_code=drug_code), headers=HEADERS, timeout=30)
    response.raise_for_status()
    match = PM_LINK_PATTERN.search(response.text)
    if not match:
        return None
    # The page prints "Date: 2026-04-07" just before the monograph link.
    before = re.sub(r"<[^>]+>", " ", response.text[max(0, match.start() - 400):match.start()])
    dates = re.findall(r"Date:\s*(\d{4}-\d{2}-\d{2})", before)
    return match.group(1), (dates[-1] if dates else None)


def find_monograph_url(drug_code: int) -> str | None:
    found = find_monograph(drug_code)
    return found[0] if found else None


def product_status(drug_code: int) -> str | None:
    """Health Canada's status for a product, e.g. 'Marketed' or 'Cancelled Post Market'."""
    response = requests.get(STATUS_API, params={"id": drug_code, "type": "json"}, headers=HEADERS, timeout=30)
    response.raise_for_status()
    data = response.json()
    if isinstance(data, list):
        data = data[0] if data else {}
    return data.get("status")


def resolve_din(din: str) -> dict | None:
    """Everything needed to identify one product, looked up from its DIN on Health Canada's side:
    brand, company, status, monograph link and date. Nothing here comes from the browser."""
    products = [p for p in search_products(din) if p.get("class_name") == "Human"]
    if not products:
        return None
    product = products[0]
    monograph_link = find_monograph(product["drug_code"])
    return {
        "din": product["drug_identification_number"],
        "drug_code": product["drug_code"],
        "brand_name": product["brand_name"].strip(),
        "company": product["company_name"].strip(),
        "status": product_status(product["drug_code"]),
        "monograph_url": monograph_link[0] if monograph_link else None,
        "version_date": monograph_link[1] if monograph_link else None,
    }


def download_pdf(url: str, dest_dir: Path) -> Path:
    dest = dest_dir / Path(url).name.lower()
    response = requests.get(url, headers=HEADERS, timeout=60)
    response.raise_for_status()
    dest.write_bytes(response.content)
    return dest


def download_monograph(drug_code: int, dest_dir: Path) -> Path | None:
    """Download the monograph PDF for one DPD product, or None if it has no monograph."""
    url = find_monograph_url(drug_code)
    return download_pdf(url, dest_dir) if url else None


def fetch_monograph(query: str, dest_dir: Path) -> tuple[Path, dict] | None:
    """Find and download the monograph for a drug. Returns (pdf_path, product) or None.

    Products for the same brand (different strengths) share one monograph, so the
    first product with a monograph link wins.
    """
    products = search_products(query)
    if not products:
        print(f"No DPD products found for '{query}'.")
        return None

    print(f"Found {len(products)} product(s) for '{query}':")
    for p in products:
        print(f"  - {p['brand_name']} (DIN {p['drug_identification_number']}, {p['company_name']})")

    for product in products:
        url = find_monograph_url(product["drug_code"])
        if url:
            print(f"Downloading monograph: {url}")
            pdf_path = download_pdf(url, dest_dir)
            return pdf_path, product

    print("None of the matched products have a monograph PDF available.")
    return None


# ---------- looking up any product, for the website ----------

MAX_FOUND = 20
_monograph_of = functools.lru_cache(maxsize=512)(find_monograph)


def monograph_link(drug_code: int) -> str | None:
    """The official PDF for a product. The answer is remembered until the app restarts."""
    found = _monograph_of(drug_code)
    return found[0] if found else None


def find_products(query: str) -> tuple[int, list[dict]]:
    """(how many matched, the first of them) for a name or DIN: human medicines, those still on the
    market first."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        everything = pool.submit(search_products, query)
        marketed = pool.submit(search_products, query, True)
        products = [p for p in everything.result() if p.get("class_name") == "Human"]
        on_market = {p["drug_code"] for p in marketed.result()}
    # Then names that begin with what was typed: 'advil' before 'CHILDREN'S ADVIL'.
    products.sort(key=lambda p: (p["drug_code"] not in on_market,
                                 not p["brand_name"].lower().startswith(query.lower()), p["brand_name"]))
    return len(products), [{
        "drug_code": p["drug_code"],
        "brand_name": " ".join(p["brand_name"].split()),
        "din": p["drug_identification_number"],
        "company": p["company_name"].strip(),
        "marketed": p["drug_code"] in on_market,
    } for p in products[:MAX_FOUND]]
