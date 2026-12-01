"""End-to-end Playwright test to verify React frontend browser opening and preview."""
import asyncio
from playwright.async_api import async_playwright

FRONTEND_URL = "http://127.0.0.1:5174"

async def test_ui_browser_preview():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 1440, "height": 900})
        page = await context.new_page()

        print("1. Navigating to Frontend at", FRONTEND_URL)
        await page.goto(FRONTEND_URL, wait_until="networkidle")
        await page.wait_for_timeout(1000)

        # Clear any stored data to test fresh empty state
        await page.evaluate("() => { localStorage.clear(); }")
        await page.reload(wait_until="networkidle")
        await page.wait_for_timeout(1000)

        # Click Split View toggle in header or sidebar to see empty state
        print("2. Checking Empty Split View...")
        split_button = page.locator('button:has-text("Split")').first
        if await split_button.count() > 0:
            await split_button.click()
            await page.wait_for_timeout(1000)

        # Capture empty split view screenshot
        await page.screenshot(path="docs/screenshots/stage1_browser_preview_empty.png")
        print("Captured docs/screenshots/stage1_browser_preview_empty.png")

        # Now submit a website URL in the chat input
        print("3. Submitting website URL 'https://example.com' into chat input...")
        chat_input = page.locator('input[placeholder*="Ask about this audit"], textarea[placeholder*="Type an audit query"]').first
        await chat_input.fill("Please audit https://example.com")
        await page.keyboard.press("Enter")

        # Wait for the browser preview to transition to loading and then loaded
        print("4. Waiting for Chromium to launch, navigate, and render screenshot...")
        # Wait up to 25s for the screenshot image to appear in the DOM
        img_locator = page.locator('img[alt*="Playwright render"]')
        await img_locator.wait_for(state="visible", timeout=30000)

        # Verify page title and URL in UI
        text_content = await page.content()
        assert "Example Domain" in text_content, "Example Domain page title not visible in UI"
        assert "example.com" in text_content, "example.com not visible in UI"

        # Verify image src is a base64 data URI
        src = await img_locator.get_attribute("src")
        assert src and src.startswith("data:image/jpeg;base64,"), f"Invalid image src: {src[:50]}"
        print(f"Verified image src starts with data:image/jpeg;base64,... (length: {len(src)})")

        await page.wait_for_timeout(2000)
        # Capture active split view with real Playwright screenshot
        await page.screenshot(path="docs/screenshots/stage1_browser_preview_active.png")
        print("Captured docs/screenshots/stage1_browser_preview_active.png")

        # Test refresh button in browser toolbar
        print("5. Testing screenshot refresh button in browser toolbar...")
        refresh_btn = page.locator('button[title*="Refresh screenshot"]').first
        await refresh_btn.click()
        await page.wait_for_timeout(2000)
        await page.screenshot(path="docs/screenshots/stage1_browser_preview_refreshed.png")
        print("Captured docs/screenshots/stage1_browser_preview_refreshed.png")

        await browser.close()
        print("=" * 60)
        print("STAGE 1 FRONTEND E2E TEST PASSED!")
        print("=" * 60)

if __name__ == "__main__":
    asyncio.run(test_ui_browser_preview())
