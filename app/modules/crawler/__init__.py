"""Playwright-based website crawler module."""
from app.modules.crawler.router import router as crawler_router
from app.modules.crawler.manager import crawl_manager

__all__ = ["crawler_router", "crawl_manager"]
