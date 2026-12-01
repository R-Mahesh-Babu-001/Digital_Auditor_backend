"""Real-website integration tests for Stage 1 Playwright Crawler."""
import asyncio
import sys
import time
from pathlib import Path

# Add backend root to sys.path
BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient
from app.main import app


def wait_for_crawl(client: TestClient, crawl_id: str, timeout_s: float = 45.0) -> dict:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        res = client.get(f"/api/crawler/{crawl_id}/status")
        assert res.status_code == 200, res.text
        data = res.json()
        if data["status"] != "running":
            return data
        time.sleep(0.5)
    raise TimeoutError(f"Crawl {crawl_id} did not finish within {timeout_s}s")


def test_ssrf_blocking(client: TestClient):
    for bad_url in [
        "http://127.0.0.1:8000",
        "http://localhost:8000",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
    ]:
        res = client.post("/api/crawler/start", json={"url": bad_url})
        assert res.status_code == 400, f"Expected 400 for {bad_url}, got {res.status_code}: {res.text}"
    print("[PASS] SSRF & invalid scheme blocking")


def test_example_com_basic(client: TestClient):
    res = client.post(
        "/api/crawler/start",
        json={"url": "https://example.com", "max_pages": 5, "max_depth": 2},
    )
    assert res.status_code == 200, res.text
    crawl_id = res.json()["crawl_id"]

    status = wait_for_crawl(client, crawl_id, timeout_s=30.0)
    assert status["status"] == "completed", status
    assert status["pages_visited"] >= 1
    assert status["pages_succeeded"] >= 1

    results = client.get(f"/api/crawler/{crawl_id}/results").json()
    assert results["total_pages"] >= 1
    page_id = results["pages"][0]["page_id"]

    detail = client.get(f"/api/crawler/{crawl_id}/pages/{page_id}").json()
    assert "Example Domain" in detail["page_title"]
    assert "<html" in detail["rendered_html"].lower()
    assert isinstance(detail["headings"], list)
    assert len(detail["visible_content"]["main_text"]) > 20
    assert detail["screenshot"] and detail["screenshot"].startswith("data:image/jpeg;base64,")
    print(f"[PASS] example.com basic crawl (title={detail['page_title']!r}, text_len={len(detail['visible_content']['main_text'])})")


def test_js_rendered_content(client: TestClient):
    # quotes.toscrape.com/js/ renders quotes dynamically via JavaScript!
    res = client.post(
        "/api/crawler/start",
        json={"url": "https://quotes.toscrape.com/js/", "max_pages": 3, "max_depth": 1},
    )
    assert res.status_code == 200, res.text
    crawl_id = res.json()["crawl_id"]

    status = wait_for_crawl(client, crawl_id, timeout_s=35.0)
    assert status["status"] == "completed", status
    assert status["pages_succeeded"] >= 1

    results = client.get(f"/api/crawler/{crawl_id}/results").json()
    page_id = results["pages"][0]["page_id"]
    detail = client.get(f"/api/crawler/{crawl_id}/pages/{page_id}").json()

    # In /js/, quotes only appear after JS executes!
    main_text = detail["visible_content"]["main_text"]
    assert "Einstein" in main_text or "world as we have created it" in main_text, (
        f"Expected JS-rendered quote text, got: {main_text[:300]!r}"
    )
    assert "Albert Einstein" in detail["rendered_html"] or "quote" in detail["rendered_html"]
    print(f"[PASS] JS-rendered content extracted on quotes.toscrape.com/js/ (text_len={len(main_text)})")


def test_multipage_bfs_limits_and_dedup(client: TestClient):
    res = client.post(
        "/api/crawler/start",
        json={"url": "https://books.toscrape.com/", "max_pages": 5, "max_depth": 2},
    )
    assert res.status_code == 200, res.text
    crawl_id = res.json()["crawl_id"]

    status = wait_for_crawl(client, crawl_id, timeout_s=90.0)
    assert status["status"] == "completed", status
    assert status["pages_visited"] == 5, f"Expected max_pages=5 respected, got {status['pages_visited']}"
    assert status["pages_discovered"] > 5

    results = client.get(f"/api/crawler/{crawl_id}/results").json()
    urls = [p["final_url"] for p in results["pages"]]
    assert len(urls) == len(set(urls)), f"Duplicate URLs crawled: {urls}"
    assert all(u.startswith("https://books.toscrape.com") for u in urls), f"External URL crawled: {urls}"
    first_detail = client.get(f"/api/crawler/{crawl_id}/pages/{results['pages'][0]['page_id']}").json()
    assert len(first_detail["headings"]) > 0, "Expected headings on books.toscrape.com"
    assert first_detail["internal_links_count"] > 0, "Expected internal links on books.toscrape.com"
    print(f"[PASS] Multi-page BFS + max_pages=5 + deduplication + same-origin on books.toscrape.com ({len(urls)} pages, headings={len(first_detail['headings'])})")


def test_cancellation(client: TestClient):
    res = client.post(
        "/api/crawler/start",
        json={"url": "https://books.toscrape.com/", "max_pages": 50, "max_depth": 4},
    )
    assert res.status_code == 200, res.text
    crawl_id = res.json()["crawl_id"]

    time.sleep(2.5)
    cancel_res = client.post(f"/api/crawler/{crawl_id}/cancel")
    assert cancel_res.status_code == 200, cancel_res.text
    status = client.get(f"/api/crawler/{crawl_id}/status").json()
    assert status["status"] == "cancelled", status
    print(f"[PASS] Crawl cancellation (visited {status['pages_visited']} before cancel)")


def test_existing_chat_endpoint(client: TestClient):
    res = client.post("/api/audit/chat", json={"question": "What is a website audit?"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert "answer" in data and len(data["answer"]) > 10
    print("[PASS] Existing /api/audit/chat endpoint preserved")


if __name__ == "__main__":
    with TestClient(app) as client:
        test_ssrf_blocking(client)
        test_example_com_basic(client)
        test_js_rendered_content(client)
        test_multipage_bfs_limits_and_dedup(client)
        test_cancellation(client)
        test_existing_chat_endpoint(client)
    print("\nALL STAGE 1 CRAWLER TESTS PASSED!")
