"""SQLite storage for parsed drug product monographs."""
import os
import sqlite3
from datetime import datetime
from pathlib import Path

# Settings in .env must be read before any module looks at them; every module imports this one first.
try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

DB_PATH = Path(__file__).parent / "monographs.db"
if not DB_PATH.exists():
    # A fresh copy of the repository has no working database, only the launch library.
    DB_PATH = Path(__file__).parent / "site_data" / "monographs.db"
# The spending log can live in its own file. A host replaces the app's files at every deploy, so there
# it must sit on a permanent disk, or the budget would start again from zero.
USAGE_DB_PATH = Path(os.environ["MEDHELP_USAGE_DB"]) if os.environ.get("MEDHELP_USAGE_DB") else None

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL DEFAULT 'local',          -- 'local' or 'health_canada'
    din TEXT,                                      -- Drug Identification Number, if known
    brand_name TEXT,                               -- brand name, if known
    pdf_path TEXT NOT NULL,
    json TEXT NOT NULL,                            -- full Docling JSON export
    markdown TEXT NOT NULL,                        -- full Docling Markdown export
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,                     -- order within the monograph
    part TEXT NOT NULL,                            -- 'front', 'professional', 'scientific', 'patient'
    heading TEXT NOT NULL,
    breadcrumb TEXT NOT NULL,                      -- e.g. 'Part 1 > 7. Warnings and Precautions > Renal'
    content TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sections_document ON sections(document_id, position);
"""

USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    purpose TEXT NOT NULL,                         -- 'ask' or 'judge'
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_creation_input_tokens INTEGER NOT NULL,
    cache_read_input_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL
);
"""
SCHEMA += USAGE_SCHEMA

# Columns added after the first version of the table; applied with ALTER TABLE on older databases.
DOCUMENT_COLUMNS = {
    "content_hash": "TEXT",           # sha256 of the Markdown, used to spot duplicate monographs
    "duplicate_of": "INTEGER",        # id of the document this one duplicates, else NULL
    "proper_name": "TEXT",            # e.g. 'Metformin Hydrochloride Tablets'
    "ingredients": "TEXT",            # lower-case, comma-separated active ingredients
    "review_notes": "TEXT",           # JSON list: what a person should check against the PDF
    "gate_status": "TEXT",            # PASS, REVIEW or FAIL from check_extraction.py
    "source_url": "TEXT",             # where the PDF was downloaded from
    "source_sha256": "TEXT",          # hash of the PDF file, to detect a changed monograph
    "version_date": "TEXT",           # monograph date as listed by Health Canada (YYYY-MM-DD)
    "checked_at": "TEXT",             # when the source was last compared with Health Canada
    "company": "TEXT",                # manufacturer as listed by Health Canada
    "hc_status": "TEXT",              # Health Canada product status, e.g. 'Marketed'
}


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(documents)")}
    for column, sql_type in DOCUMENT_COLUMNS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE documents ADD COLUMN {column} {sql_type}")
    return conn


def get_usage_connection() -> sqlite3.Connection:
    if USAGE_DB_PATH is None:
        return get_connection()
    USAGE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(USAGE_DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(USAGE_SCHEMA)
    return conn


def is_stored(filename: str) -> bool:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM documents WHERE filename = ?", (filename,)
        ).fetchone()
    return row is not None


def save_document(
    filename: str,
    pdf_path: str,
    json_text: str,
    markdown: str,
    source: str = "local",
    din: str | None = None,
    brand_name: str | None = None,
) -> int:
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO documents (filename, source, din, brand_name, pdf_path, json, markdown, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(filename) DO UPDATE SET
                source = excluded.source,
                din = COALESCE(excluded.din, documents.din),
                brand_name = COALESCE(excluded.brand_name, documents.brand_name),
                pdf_path = excluded.pdf_path,
                json = excluded.json,
                markdown = excluded.markdown,
                created_at = excluded.created_at
            """,
            (
                filename,
                source,
                din,
                brand_name,
                pdf_path,
                json_text,
                markdown,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        return conn.execute("SELECT id FROM documents WHERE filename = ?", (filename,)).fetchone()["id"]


def update_document_metadata(doc_id: int, **fields) -> None:
    allowed = {"brand_name", "din", "source", "markdown", *DOCUMENT_COLUMNS}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"Unknown document fields: {unknown}")
    if not fields:
        return
    assignments = ", ".join(f"{name} = ?" for name in fields)
    with get_connection() as conn:
        conn.execute(f"UPDATE documents SET {assignments} WHERE id = ?", (*fields.values(), doc_id))


def replace_sections(doc_id: int, sections: list[dict]) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM sections WHERE document_id = ?", (doc_id,))
        conn.executemany(
            """
            INSERT INTO sections (document_id, position, part, heading, breadcrumb, content)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (doc_id, i, s["part"], s["heading"], s["breadcrumb"], s["content"])
                for i, s in enumerate(sections)
            ],
        )


def get_document(doc_id: int) -> sqlite3.Row | None:
    with get_connection() as conn:
        return conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()


def pdf_file(doc) -> Path | None:
    """Where a document's PDF is on this computer. The stored path is from the machine that imported it."""
    for path in (Path(doc["pdf_path"]), DB_PATH.parent / doc["filename"], Path(__file__).parent / doc["filename"]):
        if path.is_file():
            return path
    return None


def get_document_by_filename(filename: str) -> sqlite3.Row | None:
    with get_connection() as conn:
        return conn.execute("SELECT * FROM documents WHERE filename = ?", (filename,)).fetchone()


def library_summary(dins: set[str] | None = None) -> list[sqlite3.Row]:
    """Monographs offered for questions, without the large JSON/Markdown columns. Duplicates are
    hidden. With `dins`, only those products are returned, and only if they did not fail the
    extraction check."""
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, filename, source, din, brand_name, proper_name, ingredients, created_at,
                   company, hc_status, version_date, source_url, checked_at, gate_status
            FROM documents WHERE duplicate_of IS NULL ORDER BY brand_name COLLATE NOCASE
            """
        ).fetchall()
    if dins is None:
        return rows
    return [row for row in rows if row["din"] in dins and row["gate_status"] in ("PASS", "REVIEW")]


def get_sections(doc_id: int) -> list[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM sections WHERE document_id = ? ORDER BY position", (doc_id,)
        ).fetchall()


def all_documents(include_duplicates: bool = True) -> list[sqlite3.Row]:
    query = "SELECT * FROM documents"
    if not include_duplicates:
        query += " WHERE duplicate_of IS NULL"
    with get_connection() as conn:
        return conn.execute(query + " ORDER BY id").fetchall()


def record_usage(purpose: str, model: str, usage: dict, cost_usd: float) -> None:
    with get_usage_connection() as conn:
        conn.execute(
            """
            INSERT INTO api_usage (created_at, purpose, model, input_tokens, output_tokens,
                                   cache_creation_input_tokens, cache_read_input_tokens, cost_usd)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                datetime.now().isoformat(timespec="seconds"),
                purpose,
                model,
                usage["input_tokens"],
                usage["output_tokens"],
                usage["cache_creation_input_tokens"],
                usage["cache_read_input_tokens"],
                cost_usd,
            ),
        )


def total_spent() -> float:
    with get_usage_connection() as conn:
        return conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM api_usage").fetchone()[0]


def spent_today() -> float:
    with get_usage_connection() as conn:
        return conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM api_usage WHERE created_at >= ?",
            (datetime.now().date().isoformat(),),
        ).fetchone()[0]


def recent_usage(limit: int = 10) -> list[sqlite3.Row]:
    with get_usage_connection() as conn:
        return conn.execute("SELECT * FROM api_usage ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def list_documents() -> list[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            """
            SELECT d.id, d.filename, d.source, d.din, d.brand_name, d.ingredients, d.duplicate_of,
                   length(d.json) AS json_bytes, length(d.markdown) AS md_bytes, d.created_at,
                   (SELECT count(*) FROM sections s WHERE s.document_id = d.id) AS section_count
            FROM documents d ORDER BY d.id
            """
        ).fetchall()
