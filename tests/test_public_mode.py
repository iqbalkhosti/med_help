"""Public mode and spending limits. No test here calls an AI service."""
import threading
from types import SimpleNamespace

import pytest

import app as web
import database
import library
import public_mode
import qa

USAGE = {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


@pytest.fixture
def asked(monkeypatch):
    calls = []

    def fake_ask(doc_id, question, history=None, provider="claude", **_):
        calls.append({"doc_id": doc_id, "question": question, "history": history, "provider": provider})
        return {"answer": "ok", "segments": [], "sources": [], "uncited": [], "provider": provider, "model": "fake",
                "cost_usd": 0.01, "total_spent_usd": 1.0, "budget_usd": 2.0, "usage": {}}

    monkeypatch.setattr(qa, "ask", fake_ask)
    return calls


@pytest.fixture
def public(monkeypatch, asked):
    monkeypatch.setattr(public_mode, "ENABLED", True)
    monkeypatch.setattr(public_mode, "PROVIDERS", ["claude"])
    monkeypatch.setattr(public_mode, "CLIENT_IP_HEADER", "")
    monkeypatch.setattr(public_mode, "visitor_limit", public_mode.VisitorLimit(3, 5))
    return web.app.test_client()


@pytest.fixture
def offered_id():
    return library.offered()[0]["id"]


@pytest.mark.parametrize("method,path", [
    ("get", "/api/search?q=lipitor"), ("post", "/api/fetch"), ("post", "/api/upload"),
    ("get", "/api/jobs/abc"), ("get", "/api/usage"),
])
def test_library_changing_routes_do_not_exist_in_public(public, method, path):
    assert getattr(public, method)(path).status_code == 404


def test_private_mode_keeps_those_routes(asked):
    client = web.app.test_client()
    assert client.get("/api/usage").status_code == 200
    assert client.get("/api/jobs/abc").get_json() == {"error": "Unknown job."}
    assert "Add a monograph" in client.get("/").get_data(as_text=True)


def test_public_page_has_no_import_panel_or_spending(public):
    page = public.get("/").get_data(as_text=True)
    assert "Add a monograph" not in page and 'id="budget"' not in page
    assert 'id="ask-form"' in page


def test_only_the_launch_library_can_be_asked_about_or_downloaded(public, asked, offered_id):
    offered = {row["id"] for row in library.offered()}
    other = next(d["id"] for d in database.all_documents() if d["id"] not in offered)
    assert public.post("/api/ask", json={"doc_id": other, "question": "hi"}).status_code == 404
    assert public.get(f"/download/{other}/pdf").status_code == 404
    assert public.get(f"/download/{offered_id}/md").status_code == 200
    assert asked == []


def test_gemini_is_not_offered_or_accepted_in_public(public, asked, offered_id):
    assert [p["id"] for p in public.get("/api/providers").get_json()] == ["claude"]
    reply = public.post("/api/ask", json={"doc_id": offered_id, "question": "hi", "provider": "gemini"})
    assert reply.status_code == 400 and asked == []


def test_visitor_limit_stops_the_fourth_question(public, asked, offered_id):
    body = {"doc_id": offered_id, "question": "hi"}
    assert [public.post("/api/ask", json=body).status_code for _ in range(4)] == [200, 200, 200, 429]
    assert len(asked) == 3
    blocked = public.post("/api/ask", json=body)
    assert "Try again in about" in blocked.get_json()["error"] and int(blocked.headers["Retry-After"]) > 0


def test_a_made_up_forwarding_header_does_not_dodge_the_limit(public, offered_id):
    body = {"doc_id": offered_id, "question": "hi"}
    codes = [public.post("/api/ask", json=body, headers={"X-Forwarded-For": f"1.2.3.{i}"}).status_code for i in range(4)]
    assert codes[-1] == 429


def test_visitors_are_told_apart_by_the_hosts_header(public, monkeypatch, offered_id):
    monkeypatch.setattr(public_mode, "CLIENT_IP_HEADER", "Fly-Client-IP")
    body = {"doc_id": offered_id, "question": "hi"}
    for _ in range(3):
        public.post("/api/ask", json=body, headers={"Fly-Client-IP": "1.1.1.1"})
    assert public.post("/api/ask", json=body, headers={"Fly-Client-IP": "1.1.1.1"}).status_code == 429
    assert public.post("/api/ask", json=body, headers={"Fly-Client-IP": "2.2.2.2"}).status_code == 200


def test_limit_frees_up_after_an_hour_but_the_daily_limit_still_holds():
    now = [0.0]
    limit = public_mode.VisitorLimit(3, 5, clock=lambda: now[0])
    assert [limit.try_question("a") for _ in range(3)] == [0, 0, 0]
    assert limit.try_question("a") == 3601
    now[0] = 3601
    assert [limit.try_question("a") for _ in range(2)] == [0, 0]
    assert limit.try_question("a") > 3600  # five today
    now[0] = 86400 + 3602
    assert limit.try_question("a") == 0


def test_spending_is_not_sent_to_visitors(public, offered_id):
    reply = public.post("/api/ask", json={"doc_id": offered_id, "question": "hi"}).get_json()
    assert not {"cost_usd", "total_spent_usd", "budget_usd", "usage"} & set(reply)


def test_long_history_is_cut_and_huge_requests_are_refused(public, asked, offered_id):
    history = [{"question": "q" * 9000, "answer": "a" * 9000}] * 9
    assert public.post("/api/ask", json={"doc_id": offered_id, "question": "hi", "history": history}).status_code == 200
    sent = asked[0]["history"]
    assert len(sent) == web.MAX_HISTORY_TURNS
    assert max(len(t["question"]) for t in sent) == 1000 and max(len(t["answer"]) for t in sent) == 4000
    huge = [{"question": "q", "answer": "a" * 300_000}]
    assert public.post("/api/ask", json={"doc_id": offered_id, "question": "hi", "history": huge}).status_code == 413


def test_budget_message_does_not_reveal_settings(public, monkeypatch, offered_id):
    def over(*_, **__):
        raise qa.BudgetExceeded("$9.00 of $9.00 spent; raise MEDHELP_BUDGET_USD in .env")

    monkeypatch.setattr(qa, "ask", over)
    reply = public.post("/api/ask", json={"doc_id": offered_id, "question": "hi"})
    assert reply.status_code == 503 and "$" not in reply.get_json()["error"] and ".env" not in reply.get_json()["error"]


def test_total_and_daily_budgets(monkeypatch):
    monkeypatch.setattr(qa, "BUDGET_USD", 5.0)
    monkeypatch.setattr(qa, "DAILY_BUDGET_USD", 1.0)
    qa.check_budget("claude-sonnet-5", 20_000, 8000)
    database.record_usage("ask", "claude-sonnet-5", USAGE, 0.95)
    with pytest.raises(qa.BudgetExceeded, match="Today"):
        qa.check_budget("claude-sonnet-5", 20_000, 8000)
    with database.get_usage_connection() as conn:
        conn.execute("UPDATE api_usage SET created_at = '2020-01-01T00:00:00'")
    qa.check_budget("claude-sonnet-5", 20_000, 8000)  # yesterday's spending doesn't count towards today
    monkeypatch.setattr(qa, "BUDGET_USD", 1.0)
    with pytest.raises(qa.BudgetExceeded, match="Budget reached"):
        qa.check_budget("claude-sonnet-5", 20_000, 8000)


def test_simultaneous_questions_cannot_overspend(monkeypatch):
    monkeypatch.setattr(qa, "BUDGET_USD", 0.30)  # each request below could cost up to $0.13
    monkeypatch.setattr(qa, "DAILY_BUDGET_USD", 0)
    start, release, outcomes = threading.Barrier(8), threading.Event(), []

    def one():
        start.wait()
        try:
            with qa.reserve_budget("claude-sonnet-5", 20_000, 8000):
                outcomes.append("allowed")
                release.wait(5)
        except qa.BudgetExceeded:
            outcomes.append("refused")
            if outcomes.count("refused") == 6:
                release.set()

    threads = [threading.Thread(target=one) for _ in range(8)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert sorted(outcomes) == ["allowed"] * 2 + ["refused"] * 6
    assert qa._reserved_usd == pytest.approx(0)


def test_real_ask_reserves_and_releases_on_failure(monkeypatch, offered_id):
    def fail(**_):
        assert qa._reserved_usd > 0
        raise RuntimeError("connection lost")

    client = SimpleNamespace(
        messages=SimpleNamespace(count_tokens=lambda **_: SimpleNamespace(input_tokens=1000)),
        beta=SimpleNamespace(messages=SimpleNamespace(create=fail)),
    )
    monkeypatch.setattr(qa, "_get_client", lambda: client)
    with pytest.raises(RuntimeError):
        qa.ask(offered_id, "hi")
    assert qa._reserved_usd == pytest.approx(0)


def test_spending_log_can_live_outside_the_library(tmp_path):
    database.record_usage("ask", "claude-sonnet-5", USAGE, 0.5)
    assert database.total_spent() == 0.5 and database.spent_today() == 0.5
    assert (tmp_path / "usage.db").exists()


def test_a_missing_key_gives_a_message_not_a_crash(monkeypatch, offered_id):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    reply = web.app.test_client().post("/api/ask", json={"doc_id": offered_id, "question": "hi"})
    assert reply.status_code == 502 and "isn't set up yet" in reply.get_json()["error"]
