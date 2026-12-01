"""Axe-core accessibility runner for Playwright pages."""
import asyncio
import logging
from axe_playwright_python.async_playwright import Axe
from playwright.async_api import Page

from app.modules.crawler.models import AxeSummary, AxeViolation

logger = logging.getLogger(__name__)

_AXE_RUNNER = Axe()
_AXE_OPTIONS = {"resultTypes": ["violations", "incomplete", "passes", "inapplicable"]}


async def run_axe_audit(page: Page, timeout_s: float = 15.0) -> AxeSummary:
    """
    Execute axe-core against the current rendered Playwright page.
    Distinguishes violations, passes, incomplete checks, and inapplicable rules.
    """
    try:
        results = await asyncio.wait_for(
            _AXE_RUNNER.run(page, options=_AXE_OPTIONS),
            timeout=timeout_s,
        )
        raw = results.response if hasattr(results, "response") else {}

        violations: list[AxeViolation] = []
        for v in raw.get("violations", []):
            tags = [t for t in v.get("tags", []) if "wcag" in t.lower() or "best-practice" in t.lower()]
            nodes = v.get("nodes", [])
            selectors: list[str] = []
            for n in nodes[:5]:
                tgt = n.get("target") or []
                if tgt:
                    selectors.append(str(tgt[0]))
            violations.append(
                AxeViolation(
                    rule_id=v.get("id", "unknown"),
                    impact=v.get("impact") or "moderate",
                    description=v.get("description") or v.get("help") or "",
                    help_text=v.get("help") or "",
                    help_url=v.get("helpUrl") or "",
                    wcag_tags=tags,
                    node_count=len(nodes),
                    sample_selectors=selectors,
                )
            )

        incomplete_list = raw.get("incomplete", [])
        incomplete_rules = [item.get("id", "unknown") for item in incomplete_list[:15]]

        return AxeSummary(
            executed=True,
            violations=violations,
            passes_count=len(raw.get("passes", [])),
            incomplete_count=len(incomplete_list),
            inapplicable_count=len(raw.get("inapplicable", [])),
            incomplete_rules=incomplete_rules,
        )
    except Exception as exc:
        logger.warning("axe-core execution failed: %s", exc)
        return AxeSummary(executed=False, error=str(exc))
