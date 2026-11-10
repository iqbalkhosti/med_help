"""Fetch drug product monographs from Health Canada's Drug Product Database.

Flow: search the DPD API by brand name or DIN -> get the drug_code ->
scrape the product info page for the monograph PDF link on pdf.hres.ca ->
download the PDF.
"""
import re
from pathlib import Path

import requests

API_BASE = "https://health-products.canada.ca/api/drug/drugproduct/"
INGREDIENT_API = "https://health-products.canada.ca/api/drug/activeingredient/"
INFO_PAGE = "https://health-products.canada.ca/dpd-bdpp/info?lang=eng&code={drug_code}"
PM_LINK_PATTERN = re.compile(r'href="(https://pdf\.hres\.ca/dpd_pm/\d+\.PDF)"', re.IGNORECASE)

HEADERS = {"User-Agent": "MedHelp/0.1 (personal research tool)"}


def search_products(query: str) -> list[dict]:
    """Search the DPD API. An all-digit query is treated as a DIN, otherwise a brand name."""
    query = query.strip()
    if query.isdigit():
        params = {"din": query.zfill(8), "type": "json"}
    else:
        params = {"brandname": query, "type": "json"}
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


def find_monograph_url(drug_code: int) -> str | None:
    """Scrape the DPD product info page for the product monograph PDF link."""
    response = requests.get(INFO_PAGE.format(drug_code=drug_code), headers=HEADERS, timeout=30)
    response.raise_for_status()
    match = PM_LINK_PATTERN.search(response.text)
    return match.group(1) if match else None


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
