"""Phase 1 Verification: LangSmith Threads UUID v7 lifecycle, propagation, and isolation."""
import asyncio
import os
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient
from langsmith import Client as LangSmithClient

from app.main import app
from app.modules.audit.service import audit_service
from app.observability import (
    configure_langsmith,
    ensure_thread_id,
    generate_uuid7,
    get_current_thread_id,
    thread_context,
)


def test_uuid7_and_concurrent_isolation():
    t1 = generate_uuid7()
    t2 = generate_uuid7()
    assert t1 != t2
    # Version 7 nibble check: 15th hex char (index 14 in hyphenated UUID) == '7'
    assert t1[14] == "7" and t2[14] == "7", (t1, t2)
    assert ensure_thread_id("not-a-uuid") != "not-a-uuid"
    assert ensure_thread_id(t1) == t1

    async def _worker(tid: str, delay: float) -> list[str]:
        seen = []
        with thread_context(tid):
            for _ in range(5):
                seen.append(get_current_thread_id())
                await asyncio.sleep(delay)
        return seen

    async def _run_concurrent():
        r1, r2 = await asyncio.gather(_worker(t1, 0.01), _worker(t2, 0.013))
        assert all(x == t1 for x in r1), r1
        assert all(x == t2 for x in r2), r2
        assert get_current_thread_id() is None

    asyncio.run(_run_concurrent())
    print(f"[PASS] UUID v7 generation & concurrent ContextVar isolation ({t1} vs {t2})")


def test_thread_propagation_end_to_end():
    configure_langsmith()
    t1 = generate_uuid7()
    t2 = generate_uuid7()

    recorded_creates = []
    recorded_updates = []
    orig_create = LangSmithClient.create_run
    orig_update = LangSmithClient.update_run

    def spy_create(self, *args, **kwargs):
        meta = (kwargs.get("extra") or {}).get("metadata") or {}
        recorded_creates.append(
            {
                "name": kwargs.get("name"),
                "run_type": kwargs.get("run_type"),
                "thread_id": meta.get("thread_id"),
            }
        )
        return orig_create(self, *args, **kwargs)

    def spy_update(self, run_id, **kwargs):
        meta = (kwargs.get("extra") or {}).get("metadata") or {}
        recorded_updates.append(
            {
                "run_id": str(run_id),
                "thread_id": meta.get("thread_id"),
                "ls_model_name": meta.get("ls_model_name"),
                "ls_provider": meta.get("ls_provider"),
                "usage_metadata": meta.get("usage_metadata"),
            }
        )
        return orig_update(self, run_id, **kwargs)

    LangSmithClient.create_run = spy_create
    LangSmithClient.update_run = spy_update
    try:
        with TestClient(app) as client:
            # Conversation 1 - Turn 1
            c1 = client.post("/api/audit/chat", json={"question": "What is HSTS?", "thread_id": t1})
            assert c1.status_code == 200 and c1.json()["thread_id"] == t1

            # Conversation 1 - Audit initiated from same conversation
            a1_res = client.post(
                "/api/audit/runs/start",
                json={"url": "https://example.com", "max_pages": 1, "max_depth": 1, "thread_id": t1},
            )
            assert a1_res.status_code == 200 and a1_res.json()["thread_id"] == t1
            audit_id = a1_res.json()["audit_id"]
            assert audit_id != t1
            for _ in range(120):
                st = client.get(f"/api/audit/runs/{audit_id}/status").json()
                if st["status"] not in ("crawling", "analyzing", "synthesizing"):
                    break
                time.sleep(0.5)
            assert st["status"] == "completed" and st["thread_id"] == t1
            assert st["usage"]["total_tokens"] > 0

            # Conversation 1 - Follow-up turn
            c1_f = client.post("/api/audit/chat", json={"question": "Why does HSTS matter?", "thread_id": t1})
            assert c1_f.status_code == 200 and c1_f.json()["thread_id"] == t1

            # Conversation 2 - Independent conversation
            c2 = client.post("/api/audit/chat", json={"question": "What is robots.txt?", "thread_id": t2})
            assert c2.status_code == 200 and c2.json()["thread_id"] == t2

            run1 = audit_service._runs[audit_id]
            assert run1.root_run is not None
            assert run1.root_run.extra["metadata"]["thread_id"] == t1

        LangSmithClient().flush()
    finally:
        LangSmithClient.create_run = orig_create
        LangSmithClient.update_run = orig_update

    # Verify thread_id attached across all captured spans & child LLM runs
    t1_names = {r["name"] for r in recorded_creates if r["thread_id"] == t1}
    t2_names = {r["name"] for r in recorded_creates if r["thread_id"] == t2}
    print(f"[LangSmith Threads] t1={t1} span names: {sorted(n for n in t1_names if n)}")
    print(f"[LangSmith Threads] t2={t2} span names: {sorted(n for n in t2_names if n)}")

    for expected in [
        "audit_chat_langgraph",
        "digital_audit",
        "website_crawl",
        "browser_initialization",
        "page_visit",
        "dom_extraction",
        "accessibility_analysis",
        "network_analysis",
        "performance_analysis",
        "audit_category_execution",
        "finding_consolidation",
        "report_generation",
        "executive_summary_synthesis",
        "ChatGoogleGenerativeAI",
    ]:
        assert expected in t1_names, f"Missing thread_id={t1} on span '{expected}'"

    assert "ChatGoogleGenerativeAI" in t2_names, f"Missing thread_id={t2} on ChatGoogleGenerativeAI"
    llm_updates_t1 = [u for u in recorded_updates if u["thread_id"] == t1 and u["ls_model_name"] == "gemini-3.5-flash-lite"]
    llm_updates_t2 = [u for u in recorded_updates if u["thread_id"] == t2 and u["ls_model_name"] == "gemini-3.5-flash-lite"]
    assert len(llm_updates_t1) >= 3, f"Expected >=3 child LLM updates on t1, got {llm_updates_t1}"
    assert len(llm_updates_t2) >= 1, f"Expected >=1 child LLM update on t2, got {llm_updates_t2}"
    print(f"[PASS] Verified LangSmith thread propagation across chat, audit, crawler, and Gemini LLM runs (t1={t1}, t2={t2})")


if __name__ == "__main__":
    test_uuid7_and_concurrent_isolation()
    test_thread_propagation_end_to_end()
    print("\nALL PHASE 1 THREAD TESTS PASSED!")
