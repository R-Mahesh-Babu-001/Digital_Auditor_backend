"""Phase C Automated Tests: axe-core, Live Network Observability, Integrations, and Resource Caching."""
import asyncio
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient
from playwright.async_api import async_playwright

from app.main import app
from app.modules.audit.analyzers import run_all_analyzers
from app.modules.crawler.accessibility import run_axe_audit
from app.modules.crawler.manager import crawl_manager
from app.modules.crawler.models import (
    CrawledPageRecord,
    CrawlConfig,
    CrawlSession,
    NetworkEventRecord,
    NetworkSummary,
)
from app.modules.crawler.network_observer import detect_integration_for_url, redact_url


def wait_for_audit(client: TestClient, audit_id: str, timeout_s: float = 120.0) -> dict:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        res = client.get(f"/api/audit/runs/{audit_id}/status")
        assert res.status_code == 200, res.text
        data = res.json()
        if data["status"] not in ("crawling", "analyzing", "synthesizing"):
            return data
        time.sleep(0.5)
    raise TimeoutError(f"Audit {audit_id} timed out")


def test_network_redaction_and_integrations():
    # Sensitive query param redaction
    raw = "https://example.com/cb?token=secret123&api_key=abc&page=2&email=user@test.com"
    redacted = redact_url(raw)
    assert "secret123" not in redacted and "abc" not in redacted and "user@test.com" not in redacted
    assert "page=2" in redacted

    # Strict integration detection + false-positive prevention
    assert detect_integration_for_url("www.googletagmanager.com", "/gtm.js") == "Google Tag Manager"
    assert detect_integration_for_url("www.google-analytics.com", "/g/collect") == "Google Analytics / GA4"
    assert detect_integration_for_url("widget.intercom.io", "/widget/123") == "Intercom"
    assert detect_integration_for_url("cdnjs.cloudflare.com", "/ajax/libs/jquery.js") == "Cloudflare CDN"
    assert detect_integration_for_url("my-google-analytics-blog.com", "/post") is None
    assert detect_integration_for_url("unknown-cdn-example.net", "/app.js") is None
    print("[PASS] Network URL redaction & strict third-party integration detection")


def test_axe_core_on_synthetic_violations():
    async def _run():
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page()
            await page.set_content("""
                <html>
                  <body>
                    <img src="x.png">
                    <form><input type="text"></form>
                    <button></button>
                    <div role="invalidrole" style="color: #eeeeee; background: #ffffff;">Low contrast text</div>
                  </body>
                </html>
            """)
            summary = await run_axe_audit(page)
            await browser.close()
            return summary

    axe = asyncio.run(_run())
    assert axe.executed is True, axe.error
    rule_ids = {v.rule_id for v in axe.violations}
    assert "image-alt" in rule_ids
    assert "label" in rule_ids
    assert "button-name" in rule_ids
    assert "color-contrast" in rule_ids
    assert "aria-roles" in rule_ids
    assert axe.passes_count >= 0 and axe.inapplicable_count >= 0
    print(f"[PASS] axe-core detected real violations: {sorted(rule_ids)} (passes={axe.passes_count}, incomplete={axe.incomplete_count})")


def test_resource_level_caching_and_failed_resources():
    sess = CrawlSession(
        crawl_id="phase-c-res",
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
    rec.audit_signals.network = NetworkSummary(
        total_requests=4,
        failed_requests=1,
        third_party_requests=1,
        first_party_hosts=["example.com"],
        third_party_hosts=["cdn.jsdelivr.net"],
        events=[
            NetworkEventRecord(url="https://example.com/", host="example.com", method="GET", resource_type="document", status=200, cache_control="no-cache", content_encoding="gzip"),
            NetworkEventRecord(url="https://example.com/app.js", host="example.com", method="GET", resource_type="script", status=200, cache_control=None, content_encoding=None),
            NetworkEventRecord(url="https://example.com/logo.png", host="example.com", method="GET", resource_type="image", status=200, cache_control=None),
            NetworkEventRecord(url="https://example.com/missing.css", host="example.com", method="GET", resource_type="stylesheet", status=404, failed=True, failure_reason="HTTP 404"),
        ],
        detected_integrations={"jsDelivr CDN": ["https://cdn.jsdelivr.net/npm/pkg"]},
    )
    sess.pages["p1"] = rec
    sess.page_order.append("p1")

    _, inv, findings, _ = run_all_analyzers(sess)
    rule_keys = {f.rule_key for f in findings}
    assert "missing_static_asset_cache" in rule_keys
    assert "uncompressed_static_assets" in rule_keys
    assert "failed_network_resources" in rule_keys
    assert "jsDelivr CDN" in inv["confirmed_network_integrations"]
    print("[PASS] Resource-level cache, compression, failed subresource & confirmed integration rules")


def test_real_websites_phase_c(client: TestClient):
    for url, max_p in [
        ("https://example.com", 1),
        ("https://books.toscrape.com/", 3),
        ("https://playwright.dev/", 2),
    ]:
        res = client.post("/api/audit/runs/start", json={"url": url, "max_pages": max_p, "max_depth": 1})
        assert res.status_code == 200, res.text
        data = res.json()
        st = wait_for_audit(client, data["audit_id"], timeout_s=150.0)
        assert st["status"] in ("completed", "partially_completed"), st

        session = crawl_manager.get_session(data["crawl_id"])
        assert session is not None
        rec = session.pages[session.page_order[0]]
        assert rec.audit_signals.axe.executed is True
        assert rec.audit_signals.network.total_requests >= 1
        md = st["report_markdown"] or ""
        assert "axe-core executed on" in md
        assert "Live network requests captured" in md
        print(
            f"[PASS] Real site {url}: audited={st['coverage']['audited_pages']}, "
            f"axe_violations={len(rec.audit_signals.axe.violations)}, "
            f"net_reqs={rec.audit_signals.network.total_requests}, findings={st['findings_count']}"
        )


if __name__ == "__main__":
    test_network_redaction_and_integrations()
    test_axe_core_on_synthetic_violations()
    test_resource_level_caching_and_failed_resources()
    with TestClient(app) as client:
        test_real_websites_phase_c(client)
    print("\nALL PHASE C TESTS PASSED!")
