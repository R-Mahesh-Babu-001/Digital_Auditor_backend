"""Browser package."""
from app.modules.browser.router import router as browser_router
from app.modules.browser.manager import browser_manager

__all__ = ["browser_router", "browser_manager"]
