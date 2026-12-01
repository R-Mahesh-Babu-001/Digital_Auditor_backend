"""Phase B Automated Tests: Sitemaps, Core Web Vitals, Cookies, Cache/Compression, and Audit Integration."""
import asyncio
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient
from app.main import app
from app.modules.audit.analyzers import run_all_analyzers
from app.modules.crawler.crawl_policy import RobotsPolicy
from app.modules.crawler.manager import crawl_manager
from app.modules.crawler.models import CookieMeta, CoreWebVitals, CrawledPageRecord, CrawlConfig, CrawlSession
from app.modules.crawler.sitemap import discover_sitemaps, parse_sitemap_xml


def wait_for_audit(client: TestClient, audit_id: str, timeout_s: float = 90.0) -> dict:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        res = client.get(f"/api/audit/runs/{audit_id}/status")
        assert res.status_code == 200, res.text
        data = res.json()
        if data["status"] not in ("crawling", "analyzing", "synthesizing"):
            return data
        time.sleep(0.5)
    raise TimeoutError(f"Audit {audit_id} timed out")


def test_sitemap_xml_parsers_and_edge_cases():
    # 1. Standard urlset
    urlset_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://example.com/</loc></url>
      <url><loc>https://example.com/about</loc></url>
    </urlset>"""
    kind, locs = parse_sitemap_xml(urlset_xml)
    assert kind == "urlset" and locs == ["https://example.com/", "https://example.com/about"]

    # 2. Sitemap index
    index_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://example.com/sitemap-posts.xml</loc></sitemap>
      <sitemap><loc>https://example.com/sitemap-pages.xml</loc></sitemap>
    </sitemapindex>"""
    kind2, locs2 = parse_sitemap_xml(index_xml)
    assert kind2 == "sitemapindex" and len(locs2) == 2

    # 3. Malformed XML raises ParseError cleanly
    try:
        parse_sitemap_xml("<urlset><broken></urlset>")
        assert False, "Expected ET.ParseError"
    except ET.ParseError:
        pass

    # 4. External sitemap URL rejected by discover_sitemaps
    rp = RobotsPolicy("https://example.com")
    rp.sitemaps = ["https://evil-external.com/sitemap.xml"]
    stats, urls = asyncio.run(discover_sitemaps("https://example.com", rp))
    assert stats.failed_sitemaps >= 1
    assert all(u.startswith("https://example.com") for u in urls)
    print("[PASS] Sitemap XML parser, sitemapindex, malformed XML, and external sitemap rejection")


def test_real_sitemap_and_robots_discovery(client: TestClient):
    # playwright.dev has robots.txt + sitemap.xml
    res = client.post("/api/audit/runs/start", json={"url": "https://playwright.dev/", "max_pages": 3, "max_depth": 1})
    assert res.status_code == 200, res.text
    data = res.json()
    st = wait_for_audit(client, data["audit_id"], timeout_s=90.0)
    assert st["status"] in ("completed", "partially_completed"), st
    assert st["coverage"]["audited_pages"] == 3

    session = crawl_manager.get_session(data["crawl_id"])
    assert session is not None
    assert session.sitemap_stats.sitemap_documents_processed >= 1
    assert session.sitemap_stats.urls_extracted > 0
    assert "sitemaps processed=" in (st["report_markdown"] or "")
    print(
        f"[PASS] Real sitemap discovery on playwright.dev: docs={session.sitemap_stats.sitemap_documents_processed}, "
        f"extracted={session.sitemap_stats.urls_extracted}, accepted={session.sitemap_stats.urls_accepted}"
    )


def test_real_cwv_and_cache_headers(client: TestClient):
    res = client.post("/api/audit/runs/start", json={"url": "https://books.toscrape.com/", "max_pages": 2, "max_depth": 1})
    assert res.status_code == 200, res.text
    data = res.json()
    st = wait_for_audit(client, data["audit_id"], timeout_s=90.0)
    assert st["status"] in ("completed", "partially_completed"), st

    session = crawl_manager.get_session(data["crawl_id"])
    assert session is not None
    rec = session.pages[session.page_order[0]]
    vitals = rec.audit_signals.vitals

    # LCP & CLS should be measured (not fabricated 0 when unavailable)
    assert vitals.lcp_status in ("measured", "unavailable", "unsupported")
    if vitals.lcp_status == "measured":
        assert vitals.lcp_ms is not None and vitals.lcp_ms > 0
    assert vitals.cls_status == "measured" and vitals.cls_score is not None

    # INP must be unavailable with None (never 0) when no qualifying user interaction occurred
    if vitals.inp_status == "unavailable":
        assert vitals.inp_ms is None

    # Cache & compression headers preserved
    assert len(rec.audit_signals.response_headers) > 0
    md = st["report_markdown"] or ""
    assert "Laboratory Core Web Vitals" in md
    assert "HTML caching/validation headers" in md
    print(
        f"[PASS] Real CWV & Cache headers: LCP={vitals.lcp_ms}ms ({vitals.lcp_status}), "
        f"CLS={vitals.cls_score} ({vitals.cls_status}), INP={vitals.inp_ms} ({vitals.inp_status})"
    )


def test_cookie_security_attributes_and_no_values():
    from datetime import datetime, timezone
    sess = CrawlSession(
        crawl_id="cookie-test",
        original_url="https://example.com/",
        origin="https://example.com",
        config=CrawlConfig(max_pages=2, max_depth=1),
        pages_discovered=1,
        pages_succeeded=1,
    )
    rec = CrawledPageRecord(
        page_id="p1",
        requested_url="https://example.com/",
        final_url="https://example.com/",
        depth=0,
        extracted_at=datetime.now(timezone.utc),
        status="succeeded",
        http_status=200,
        page_title="Example",
    )
    rec.audit_signals.cookies = [
        CookieMeta(name="session_id", domain="example.com", path="/", secure=False, http_only=False, same_site=None),
        CookieMeta(name="csrf_tok", domain="example.com", path="/", secure=True, http_only=True, same_site="Lax"),
    ]
    sess.pages["p1"] = rec
    sess.page_order.append("p1")

    _, _, findings, obs = run_all_analyzers(sess)
    rule_keys = {f.rule_key for f in findings}
    assert "cookie_missing_secure" in rule_keys
    assert "cookie_missing_httponly" in rule_keys
    assert "cookie_weak_samesite" in rule_keys
    # CookieMeta has no 'value' field at all
    assert not hasattr(rec.audit_signals.cookies[0], "value")
    print("[PASS] Cookie security attribute checks (Secure, HttpOnly, SameSite) & zero value exposure")


if __name__ == "__main__":
    test_sitemap_xml_parsers_and_edge_cases()
    test_cookie_security_attributes_and_no_values()
    with TestClient(app) as client:
        test_real_sitemap_and_robots_discovery(client)
        test_real_cwv_and_cache_headers(client)
    print("\nALL PHASE B TESTS PASSED!")
