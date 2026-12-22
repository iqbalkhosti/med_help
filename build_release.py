"""Put together exactly what the live site needs in release/, and nothing else.

The folder gets the code, a copy of the database holding only the launch library, and those
monographs' PDFs. It never contains .env, the spending log, other monographs or your file paths.

Usage:  python build_release.py
"""
import shutil
import sqlite3
import sys
from pathlib import Path

import database
import library

PROJECT = Path(__file__).parent
RELEASE = PROJECT / "release"
CODE = ["app.py", "action_tables.py", "database.py", "docling_text.py", "fetcher.py", "grounding.py", "library.py",
        "monograph.py", "pdftext.py", "public_mode.py", "qa.py", "retrieval.py",
        "launch_library.json", "requirements-server.txt", "Dockerfile", "fly.toml"]


def build(target: Path = RELEASE) -> list[str]:
    """Returns the names of the monographs included. Stops if the library is not complete."""
    offered = library.offered()
    expected = len(library.launch_products())
    if len(offered) != expected:
        sys.exit(f"Only {len(offered)} of {expected} launch monographs pass the extraction check. "
                 "Run `python main.py build-library` and look at evals/extraction/.")
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for name in CODE:
        shutil.copy(PROJECT / name, target / name)
    for folder in ("static", "templates"):
        shutil.copytree(PROJECT / folder, target / folder, ignore=shutil.ignore_patterns(".DS_Store"))

    ids = [row["id"] for row in offered]
    marks = ",".join("?" * len(ids))
    shutil.copy(database.DB_PATH, target / "monographs.db")
    conn = sqlite3.connect(target / "monographs.db")
    with conn:
        conn.execute(f"DELETE FROM sections WHERE document_id NOT IN ({marks})", ids)
        conn.execute(f"DELETE FROM documents WHERE id NOT IN ({marks})", ids)
        conn.execute("DELETE FROM api_usage")
        conn.execute("UPDATE documents SET pdf_path = filename")
    conn.execute("VACUUM")
    conn.close()
    for row in offered:
        source = database.pdf_file(database.get_document(row["id"]))
        if source is None:
            sys.exit(f"The PDF for {row['brand_name']} is missing.")
        shutil.copy(source, target / row["filename"])
    return [row["brand_name"] for row in offered]


if __name__ == "__main__":
    names = build()
    size = sum(f.stat().st_size for f in RELEASE.rglob("*") if f.is_file()) / 1e6
    # The same cleaned database goes in the repository, for deploys that build from GitHub.
    (PROJECT / "site_data").mkdir(exist_ok=True)
    shutil.copy(RELEASE / "monographs.db", PROJECT / "site_data" / "monographs.db")
    print(f"release/ is ready: {len(names)} monographs, {size:.0f} MB.\n  " + ", ".join(names))
