"""SQLite storage for parsed drug product monographs."""
import sqlite3
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).parent / "monographs.db"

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
"""


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(SCHEMA)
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
        cursor = conn.execute(
            """
            INSERT INTO documents (filename, source, din, brand_name, pdf_path, json, markdown, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(filename) DO UPDATE SET
                source = excluded.source,
                din = excluded.din,
                brand_name = excluded.brand_name,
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
        return cursor.lastrowid


def list_documents() -> list[tuple]:
    with get_connection() as conn:
        return conn.execute(
            """
            SELECT id, filename, source, din, brand_name,
                   length(json) AS json_bytes, length(markdown) AS md_bytes, created_at
            FROM documents ORDER BY id
            """
        ).fetchall()
