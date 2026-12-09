"""Accuracy Review Tests: CSRF cookies, axe severity, canonical heuristic, binary skips, alt sitemaps."""
import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.modules.audit.analyzers import run_all_analyzers
from app.modules.crawler import sitemap as sitemap_mod
from app.modules.crawler.crawl_policy import RobotsPolicy, evaluate_url_policy
from app.modules.crawler.models import (
    AxeSummary,
    AxeViolation,
    CookieMeta,
    CrawledPageRecord,
    CrawlConfig,
    CrawlSession,
)


def test_binary_extensions_skipped():
    for url in [
        "https://www.python.org/ftp/python/3.15.2/Python-3.15.2.tar.xz",
        "https://www.python.org/ftp/python/pymanager/python-manager-26.4.msix",
        "https://www.python.org/files/pkg.whl",
    ]:
        allowed, reason = evaluate_url_policy(url, "https://www.python.org")
        assert allowed is False, f"Expected skip for {url}"
    print("[PASS] Binary download extensions (.tar.xz, .msix, .whl) skipped by policy")


def test_csrf_cookie_and_canonical_and_axe_severity():
    sess = CrawlSession(
        crawl_id="acc-test",
        original_url="https://www.python.org/",
        origin="https://www.python.org",
        config=CrawlConfig(max_pages=2, max_depth=1),
        pages_discovered=1,
        pages_succeeded=1,
    )
    rec = CrawledPageRecord(
        page_id="p1",
        requested_url="https://www.python.org/",
        final_url="https://www.python.org/",
        depth=0,
        extracted_at=datetime.now(timezone.utc),
        status="succeeded",
        http_status=200,
        page_title="Welcome to Python.org",
        canonical_url=None,
    )
    rec.audit_signals.cookie_names = ["csrftoken"]
    rec.audit_signals.cookies = [
        CookieMeta(name="csrftoken", domain="www.python.org", path="/", secure=True, http_only=False, same_site="Lax")
    ]
    rec.audit_signals.axe = AxeSummary(
        executed=True,
        violations=[
            AxeViolation(
                rule_id="tabindex",
                impact="serious",
                description="tabindex > 0",
                help_text="Elements should not have tabindex greater than zero",
                help_url="https://dequeuniversity.com/rules/axe/4.14/tabindex",
                wcag_tags=["best-practice"],
                node_count=2,
                sample_selectors=["#id-search-field"],
            ),
            AxeViolation(
                rule_id="color-contrast",
                impact="serious",
                description="Contrast too low",
                help_text="Elements must meet minimum color contrast ratio thresholds",
                help_url="https://dequeuniversity.com/rules/axe/4.14/color-contrast",
                wcag_tags=["wcag2aa", "wcag143"],
                node_count=8,
                sample_selectors=["a.nav"],
            ),
        ],
    )
    sess.pages["p1"] = rec
    sess.page_order.append("p1")

    _, _, findings, obs = run_all_analyzers(sess)
    by_key = {f.rule_key: f for f in findings}

    # 1. Django csrftoken does not trigger false-positive CMP or HttpOnly findings
    assert "cookies_without_consent_ui" not in by_key, "csrftoken should not trigger CMP finding"
    assert "cookie_missing_httponly" not in by_key, "csrftoken should not trigger HttpOnly defect"

    # 2. Best-practice-only axe serious rule capped at Medium; WCAG serious rule remains High
    assert by_key["axe_tabindex"].severity == "Medium"
    assert by_key["axe_color-contrast"].severity == "High"

    # 3. Missing canonical is Low + Heuristic
    assert by_key["missing_canonical"].severity == "Low"
    assert by_key["missing_canonical"].evidence_type == "Heuristic"
    print("[PASS] CSRF cookie false positives removed, axe best-practice severity capped, canonical marked Heuristic/Low")


def test_alternative_sitemap_probing():
    import socket
    rp = RobotsPolicy("https://example.com")

    async def fake_fetch(url: str, origin: str, user_agent: str):
        if url == "https://example.com/sitemap_index.xml":
            return """<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://example.com/ok</loc></url></urlset>"""
        return None

    orig_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return orig_getaddrinfo(host, port, *args, **kwargs)

    with patch.object(sitemap_mod, "_fetch_sitemap_xml", side_effect=fake_fetch), patch("socket.getaddrinfo", side_effect=fake_getaddrinfo):
        stats, urls = asyncio.run(sitemap_mod.discover_sitemaps("https://example.com", rp))

    assert urls == ["https://example.com/ok"]
    assert stats.sitemap_documents_processed == 1
    assert stats.failed_sitemaps == 0
    print("[PASS] Alternative sitemap (/sitemap_index.xml) probed without false failure count")


if __name__ == "__main__":
    test_binary_extensions_skipped()
    test_csrf_cookie_and_canonical_and_axe_severity()
    test_alternative_sitemap_probing()
    print("\nALL ACCURACY REVIEW TESTS PASSED!")
