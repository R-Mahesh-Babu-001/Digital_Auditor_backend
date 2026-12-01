"""Comprehensive test script for Stage 1 Playwright website opening and browser preview."""
import asyncio
import json
import urllib.request
import urllib.error
import time

BASE_URL = "http://127.0.0.1:8000"


def request_json(method, path, data=None):
    url = f"{BASE_URL}{path}"
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8") if data else None,
        headers={"Content-Type": "application/json"} if data else {},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"raw": body}


def run_tests():
    print("=" * 60)
    print("STAGE 1 AUTOMATED VERIFICATION SUITE")
    print("=" * 60)

    # 1. Health check
    code, res = request_json("GET", "/health")
    assert code == 200 and res.get("status") == "running", f"Health check failed: {res}"
    print("[PASS] 1. Backend health check: /health running")

    # 2. Open valid public website (example.com)
    print("Testing Playwright Chromium opening https://example.com...")
    code, res = request_json("POST", "/api/browser/open", {"url": "https://example.com"})
    assert code == 200, f"Expected 200, got {code}: {res}"
    session_id = res.get("session_id")
    final_url = res.get("final_url")
    page_title = res.get("page_title")
    screenshot = res.get("screenshot", "")

    assert session_id, "Missing session_id"
    assert "example.com" in final_url, f"Unexpected final_url: {final_url}"
    assert "Example Domain" in page_title, f"Unexpected title: {page_title}"
    assert screenshot.startswith("data:image/jpeg;base64,"), "Invalid screenshot format"
    assert len(screenshot) > 5000, "Screenshot data too small"
    print(f"[PASS] 2. Opened valid public website: title='{page_title}', url='{final_url}', session={session_id}")
    print(f"[PASS] 3. Chromium generated real screenshot (size: {len(screenshot)} chars)")

    # 4. Refresh screenshot
    print("Testing screenshot refresh endpoint...")
    code, refresh_res = request_json("GET", f"/api/browser/{session_id}/screenshot")
    assert code == 200, f"Refresh failed: {refresh_res}"
    assert refresh_res.get("screenshot", "").startswith("data:image/jpeg;base64,"), "Invalid refresh screenshot"
    print("[PASS] 4. Screenshot refresh successful")

    # 5. Session status
    code, status_res = request_json("GET", f"/api/browser/{session_id}/status")
    assert code == 200 and status_res.get("status") == "loaded", f"Status failed: {status_res}"
    print("[PASS] 5. Session status retrieved")

    # 6. Session cleanup
    print("Testing session deletion and resource release...")
    code, del_res = request_json("DELETE", f"/api/browser/{session_id}")
    assert code == 200 and del_res.get("status") == "closed", f"Delete failed: {del_res}"
    print("[PASS] 6. Browser session closed and released")

    # Verify session is really gone
    code, _ = request_json("GET", f"/api/browser/{session_id}/screenshot")
    assert code == 404, f"Expected 404 for deleted session, got {code}"
    print("[PASS] 7. Verified session lookup returns 404 after cleanup")

    # 8. SSRF Protection: Loopback IP
    code, res = request_json("POST", "/api/browser/open", {"url": "http://127.0.0.1:8000"})
    assert code == 400 and "Loopback" in res.get("detail", ""), f"SSRF loopback not blocked: {res}"
    print("[PASS] 8. SSRF blocked: 127.0.0.1 (Loopback)")

    # 9. SSRF Protection: localhost
    code, res = request_json("POST", "/api/browser/open", {"url": "http://localhost:5173"})
    assert code == 400 and "localhost" in res.get("detail", ""), f"SSRF localhost not blocked: {res}"
    print("[PASS] 9. SSRF blocked: localhost")

    # 10. SSRF Protection: Cloud metadata (169.254.169.254)
    code, res = request_json("POST", "/api/browser/open", {"url": "http://169.254.169.254/latest/meta-data"})
    assert code == 400 and ("metadata" in res.get("detail", "") or "Link-local" in res.get("detail", "")), f"SSRF metadata not blocked: {res}"
    print("[PASS] 10. SSRF blocked: 169.254.169.254 (Cloud metadata)")

    # 11. SSRF Protection: Private IPv4 (10.0.0.1)
    code, res = request_json("POST", "/api/browser/open", {"url": "http://10.0.0.1"})
    assert code == 400 and "Private network" in res.get("detail", ""), f"SSRF private network not blocked: {res}"
    print("[PASS] 11. SSRF blocked: 10.0.0.1 (Private IP)")

    # 12. Invalid schemes
    code, res = request_json("POST", "/api/browser/open", {"url": "ftp://files.example.com"})
    assert code == 400 and "Unsupported protocol" in res.get("detail", ""), f"Invalid scheme not rejected: {res}"
    print("[PASS] 12. Invalid protocol rejected (ftp://)")

    # 13. General audit chat endpoint still functioning
    print("Testing general AI audit chat endpoint...")
    code, chat_res = request_json("POST", "/api/audit/chat", {"question": "Briefly state what an audit workpaper is in 1 sentence."})
    assert code == 200 and len(chat_res.get("answer", "")) > 10, f"Chat failed: {chat_res}"
    print(f"[PASS] 13. Existing AI Chat endpoint operational: '{chat_res.get('answer')[:60]}...'")

    print("=" * 60)
    print("ALL 13 BACKEND VERIFICATION TESTS PASSED SUCCESSFULLY!")
    print("=" * 60)

if __name__ == "__main__":
    run_tests()
