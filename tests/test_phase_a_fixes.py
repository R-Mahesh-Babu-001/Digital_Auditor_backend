"""Phase A Verification Tests: Bug 1 (clicked nav response), Bug 2 (HTTP->HTTPS redirect & 0-page status), Bug 3 (full mainRoot extraction)."""
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient
from app.main import app
from app.modules.crawler.manager import crawl_manager
from app.modules.crawler.url_normalizer import is_https_upgrade, is_same_origin


def wait_for_audit(client: TestClient, audit_id: str, timeout_s: float = 60.0) -> dict:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        res = client.get(f"/api/audit/runs/{audit_id}/status")
        assert res.status_code == 200, res.text
        data = res.json()
        if data["status"] not in ("crawling", "analyzing", "synthesizing"):
            return data
        time.sleep(0.5)
    raise TimeoutError(f"Audit {audit_id} timed out")


def test_origin_and_upgrade_helpers():
    assert is_https_upgrade("https://github.com/", "http://github.com") is True
    assert is_https_upgrade("https://example.com:443/path", "http://example.com") is True
    assert is_https_upgrade("http://example.com/", "https://example.com") is False  # no downgrade
    assert is_https_upgrade("https://docs.github.com/", "http://github.com") is False  # different host
    assert is_https_upgrade("https://evil.com/", "http://github.com") is False  # external host
    assert is_same_origin("https://example.com/a", "https://example.com") is True
    print("[PASS] Origin & HTTP->HTTPS upgrade helper checks")


def test_books_toscrape_bug1_and_bug3(client: TestClient):
    res = client.post("/api/audit/runs/start", json={"url": "https://books.toscrape.com/", "max_pages": 4, "max_depth": 2})
    assert res.status_code == 200, res.text
    data = res.json()
    audit_id = data["audit_id"]
    crawl_id = data["crawl_id"]

    st = wait_for_audit(client, audit_id, timeout_s=150.0)
    assert st["status"] in ("completed", "partially_completed"), st
    assert st["coverage"]["audited_pages"] >= 3, st["coverage"]

    session = crawl_manager.get_session(crawl_id)
    assert session is not None
    records = [session.pages[pid] for pid in session.page_order if session.pages[pid].status == "succeeded"]
    assert len(records) >= 3

    # Bug 1: Every page (both initial goto and clicked internal links) has real http_status and response_headers
    for rec in records:
        assert rec.http_status == 200, f"Missing/bad http_status on {rec.final_url}: {rec.http_status}"
        assert len(rec.audit_signals.response_headers) > 0, f"Empty response_headers on clicked page {rec.final_url}"

    # Bug 3: Multi-card page extracts complete page text, not just first 52-char <article> card
    first_text = records[0].visible_content.main_text
    assert len(first_text) > 1000, f"Expected full page text (>1000 chars), got {len(first_text)}: {first_text[:120]!r}"
    assert "A Light in the" in first_text and "Tipping the Velvet" in first_text and "Soumission" in first_text

    print(
        f"[PASS] books.toscrape.com Bug 1 & Bug 3: audited={len(records)}, "
        f"all have response_headers, main_text_len={len(first_text)}"
    )


def test_http_to_https_redirect_bug2(client: TestClient):
    res = client.post("/api/audit/runs/start", json={"url": "http://github.com", "max_pages": 1, "max_depth": 0})
    assert res.status_code == 200, res.text
    data = res.json()
    st = wait_for_audit(client, data["audit_id"], timeout_s=60.0)

    assert st["coverage"]["audited_pages"] == 1, f"Expected 1 audited page after HTTP->HTTPS upgrade, got {st}"
    assert st["status"] in ("completed", "partially_completed"), st

    session = crawl_manager.get_session(data["crawl_id"])
    assert session is not None
    assert session.origin == "https://github.com", f"Expected upgraded origin, got {session.origin}"
    rec = session.pages[session.page_order[0]]
    assert rec.final_url.startswith("https://github.com"), rec.final_url
    assert len(rec.audit_signals.redirect_chain) >= 2, f"Expected redirect chain, got {rec.audit_signals.redirect_chain}"
    print(f"[PASS] http://github.com HTTP->HTTPS upgrade: origin={session.origin}, chain={rec.audit_signals.redirect_chain}")


def test_inaccessible_zero_page_audit_never_completed(client: TestClient):
    res = client.post(
        "/api/audit/runs/start",
        json={"url": "https://books.toscrape.com/nonexistent-404-phase-a.html", "max_pages": 1, "max_depth": 0},
    )
    assert res.status_code == 200, res.text
    st = wait_for_audit(client, res.json()["audit_id"], timeout_s=45.0)
    assert st["coverage"]["audited_pages"] == 0
    assert st["status"] == "failed", f"0-page audit must never be completed, got {st['status']}"
    assert st["error"] and "0 pages were successfully audited" in st["error"]
    print(f"[PASS] 0-audited-page run status={st['status']} with clear error={st['error']!r}")


def test_example_com_and_ssrf_and_chat(client: TestClient):
    # SSRF check
    ssrf = client.post("/api/audit/runs/start", json={"url": "http://169.254.169.254/latest/meta-data/"})
    assert ssrf.status_code == 400

    # example.com
    ex = client.post("/api/audit/runs/start", json={"url": "https://example.com", "max_pages": 2, "max_depth": 1})
    assert ex.status_code == 200
    st = wait_for_audit(client, ex.json()["audit_id"], timeout_s=45.0)
    assert st["status"] == "completed" and st["coverage"]["audited_pages"] == 1

    # General chat regression
    chat = client.post("/api/audit/chat", json={"question": "What is a technical SEO audit?"})
    assert chat.status_code == 200 and len(chat.json().get("answer", "")) > 20
    print("[PASS] example.com audit, SSRF blocking, and /api/audit/chat regression")


if __name__ == "__main__":
    test_origin_and_upgrade_helpers()
    with TestClient(app) as client:
        test_books_toscrape_bug1_and_bug3(client)
        test_http_to_https_redirect_bug2(client)
        test_inaccessible_zero_page_audit_never_completed(client)
        test_example_com_and_ssrf_and_chat(client)
    print("\nALL PHASE A TESTS PASSED!")
