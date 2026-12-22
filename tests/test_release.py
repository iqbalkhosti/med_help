"""What goes on the internet: the notice, headers, and the contents of the release folder."""
import sqlite3

import pytest

import app as web
import build_release
import library
import public_mode


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(public_mode, "ENABLED", True)
    return web.app.test_client()


@pytest.fixture(scope="module")
def release(tmp_path_factory):
    folder = tmp_path_factory.mktemp("r") / "release"
    build_release.build(folder)
    return folder


def test_the_notice_is_on_the_page(client):
    page = client.get("/").get_data(as_text=True)
    assert "AI can make mistakes. Do not use this site to make decisions about your health or medicine." in page
    assert page.index("ai-notice") < page.index('id="ask-form"')


def test_about_page_lists_every_monograph_with_its_date(client):
    page = client.get("/about").get_data(as_text=True)
    for row in library.offered():
        assert row["version_date"] in page and row["source_url"] in page
    assert "not affiliated" in page and "does not save your questions" in page


def test_security_headers(client):
    headers = client.get("/").headers
    assert "script-src 'self'" in headers["Content-Security-Policy"] and headers["X-Content-Type-Options"] == "nosniff"
    assert client.get("/healthz").data == b"ok"


def test_pdf_opens_in_the_browser_for_page_links(client):
    first = library.offered()[0]["id"]
    assert client.get(f"/download/{first}/pdf?view").headers["Content-Disposition"].startswith("inline")
    assert client.get(f"/download/{first}/pdf").headers["Content-Disposition"].startswith("attachment")


def test_release_holds_only_the_launch_library(release):
    conn = sqlite3.connect(release / "monographs.db")
    dins = {row[0] for row in conn.execute("SELECT din FROM documents")}
    assert dins == library.launch_dins()
    assert conn.execute("SELECT count(*) FROM api_usage").fetchone()[0] == 0
    assert len(list(release.glob("*.pdf"))) == len(dins)


def test_release_has_no_secrets_or_personal_paths(release):
    names = [f.name for f in release.rglob("*") if f.is_file()]
    assert not [n for n in names if n.startswith(".env") or n.endswith((".pyc", ".log"))]
    for file in release.rglob("*"):
        if file.is_file() and file.suffix != ".pdf":
            data = file.read_bytes()
            assert b"sk-ant-" not in data and b"/Users/" not in data, file.name
