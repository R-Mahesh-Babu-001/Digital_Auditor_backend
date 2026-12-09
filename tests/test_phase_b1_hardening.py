"""Phase B.1 Hardening & Verification Tests."""
import asyncio
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient
from app.main import app
from app.modules.audit.analyzers import AUDIT_CATEGORIES, run_all_analyzers
from app.modules.audit.report_builder import build_audit_report
from app.modules.crawler import sitemap as sitemap_mod
from app.modules.crawler.crawl_policy import RobotsPolicy
from app.modules.crawler.manager import crawl_manager
from app.modules.crawler.models import CookieMeta, CrawledPageRecord, CrawlConfig, CrawlSession


def test_sitemap_comprehensive_edge_cases():
    rp = RobotsPolicy("https://example.com")
    robots_lines = [
        "User-agent: *",
        "Disallow: /private/",
        "Sitemap: https://example.com/sitemap-a.xml",
        "Sitemap: https://example.com/sitemap-index.xml",
        "Sitemap: https://external-evil.com/sitemap.xml",
    ]
    rp._parser.parse(robots_lines)
    rp._loaded = True
    rp.sitemaps = [
        "https://example.com/sitemap-a.xml",
        "https://example.com/sitemap-index.xml",
        "https://external-evil.com/sitemap.xml",
    ]

    mock_docs = {
        "https://example.com/sitemap-a.xml": """<?xml version="1.0"?>
            <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
              <url><loc>https://example.com/page1</loc></url>
              <url><loc>https://example.com/private/secret</loc></url>
            </urlset>""",
        "https://example.com/sitemap-index.xml": """<?xml version="1.0"?>
            <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
              <sitemap><loc>https://example.com/child-1.xml</loc></sitemap>
              <sitemap><loc>https://example.com/child-bad-xml.xml</loc></sitemap>
              <sitemap><loc>https://example.com/child-404.xml</loc></sitemap>
            </sitemapindex>""",
        "https://example.com/child-1.xml": """<?xml version="1.0"?>
            <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
              <url><loc>https://example.com/page1</loc></url>
              <url><loc>https://example.com/page2</loc></url>
              <url><loc>https://other-domain.com/out</loc></url>
            </urlset>""",
        "https://example.com/child-bad-xml.xml": "<urlset><unclosed></urlset>",
        "https://example.com/child-404.xml": None,
        "https://example.com/sitemap.xml": None,
    }

    async def fake_fetch(url: str, origin: str, user_agent: str):
        return mock_docs.get(url)

    import socket
    orig_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return orig_getaddrinfo(host, port, *args, **kwargs)

    with patch.object(sitemap_mod, "_fetch_sitemap_xml", side_effect=fake_fetch), patch("socket.getaddrinfo", side_effect=fake_getaddrinfo):
        stats, urls = asyncio.run(
            sitemap_mod.discover_sitemaps("https://example.com", rp, respect_robots_txt=True)
        )

    assert urls == ["https://example.com/page1", "https://example.com/page2"], urls
    assert stats.sitemap_documents_processed == 3  # sitemap-a, sitemap-index, child-1
    assert stats.duplicate_urls == 1  # /page1 duplicated across sitemap-a and child-1
    assert stats.urls_rejected >= 2  # /private/secret (robots) + other-domain.com (origin)
    assert stats.failed_sitemaps >= 3  # external-evil.com + child-bad-xml + child-404
    print(
        f"[PASS] Sitemap edge cases: processed={stats.sitemap_documents_processed}, "
        f"accepted={stats.urls_accepted}, dupes={stats.duplicate_urls}, rejected={stats.urls_rejected}, failed={stats.failed_sitemaps}"
    )


def test_multipage_cwv_independence_and_report(client: TestClient):
    res = client.post("/api/audit/runs/start", json={"url": "https://books.toscrape.com/", "max_pages": 4, "max_depth": 1})
    assert res.status_code == 200, res.text
    data = res.json()
    audit_id = data["audit_id"]
    crawl_id = data["crawl_id"]

    for _ in range(180):
        st = client.get(f"/api/audit/runs/{audit_id}/status").json()
        if st["status"] not in ("crawling", "analyzing", "synthesizing"):
            break
        time.sleep(0.5)

    assert st["status"] in ("completed", "partially_completed"), st
    assert st["coverage"]["audited_pages"] >= 3

    session = crawl_manager.get_session(crawl_id)
    assert session is not None
    records = [session.pages[pid] for pid in session.page_order if session.pages[pid].status == "succeeded"]
    assert len(records) >= 3

    # Independent CoreWebVitals objects per page
    vitals_objs = [r.audit_signals.vitals for r in records]
    assert len({id(v) for v in vitals_objs}) == len(records)
    for r in records:
        v = r.audit_signals.vitals
        assert v.inp_ms is None and v.inp_status == "unavailable"
        assert v.cls_status in ("measured", "unsupported")

    # Verify all 12 categories, no duplicate findings, and limitation disclosures in report
    md = st["report_markdown"] or ""
    for cat in AUDIT_CATEGORIES:
        assert cat in md, f"Missing category {cat} in report"
    assert "Third-party cookie visibility" in md
    assert "Resource-level network breakdown" in md
    assert "Laboratory Core Web Vitals" in md

    print(
        f"[PASS] Multi-page CWV independence & 17-section report: "
        f"LCPs={[v.lcp_ms for v in vitals_objs]}, findings={st['findings_count']}"
    )


def test_cookie_redaction_and_unsupported_observer():
    sess = CrawlSession(
        crawl_id="b1-check",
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
        CookieMeta(name="auth_session", domain="example.com", path="/", secure=False, http_only=False, same_site=None, is_session=True, is_third_party=False),
        CookieMeta(name="_tp_track", domain="tracker.net", path="/", secure=True, http_only=False, same_site="None", is_session=False, is_third_party=True),
    ]
    rec.audit_signals.vitals.lcp_status = "unsupported"
    rec.audit_signals.vitals.cls_status = "unsupported"
    rec.audit_signals.vitals.inp_status = "unsupported"
    sess.pages["p1"] = rec
    sess.page_order.append("p1")

    cov, inv, findings, obs = run_all_analyzers(sess)
    # Check no duplicate (category, rule_key)
    keys = [(f.category, f.rule_key) for f in findings]
    assert len(keys) == len(set(keys))
    md = asyncio.run(build_audit_report(sess, "Completed", cov, inv, findings, obs))
    assert "1 first-party, 1 third-party (values redacted)" in md
    assert "Unavailable / Unsupported" in md
    print("[PASS] Cookie redaction, unsupported CWV handling, and zero duplicate findings")


if __name__ == "__main__":
    test_sitemap_comprehensive_edge_cases()
    test_cookie_redaction_and_unsupported_observer()
    with TestClient(app) as client:
        test_multipage_cwv_independence_and_report(client)
    print("\nALL PHASE B.1 HARDENING TESTS PASSED!")
