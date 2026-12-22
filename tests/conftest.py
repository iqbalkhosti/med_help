import shutil
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT))

import database  # noqa: E402


@pytest.fixture(scope="session")
def library_copy(tmp_path_factory):
    """A copy of the real library, so tests can never change it."""
    copy = tmp_path_factory.mktemp("db") / "monographs.db"
    shutil.copy(PROJECT / "monographs.db", copy)
    return copy


@pytest.fixture(autouse=True)
def isolated_database(library_copy, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", library_copy)
    monkeypatch.setattr(database, "USAGE_DB_PATH", tmp_path / "usage.db")


@pytest.fixture(autouse=True)
def no_internet(monkeypatch):
    """Tests must not depend on, or bother, anyone else's website."""
    import requests

    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to reach the internet: {args[:2]}")

    monkeypatch.setattr(requests.sessions.Session, "request", refuse)
