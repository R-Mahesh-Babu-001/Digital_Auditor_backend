"""LangSmith Observability Verification: Parent/child spans, Gemini tokens, LangGraph chat, and safe fallback."""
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
from app.observability import AuditTokenAccumulator, configure_langsmith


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


def test_token_accumulator_unit():
    acc = AuditTokenAccumulator()
    c1 = acc.add_call(
        {"input_tokens": 120, "output_tokens": 45, "total_tokens": 165, "input_token_details": {"cache_read": 10}},
        {"model_name": "gemini-3.5-flash-lite", "model_provider": "google_genai"},
        210.5,
    )
    c2 = acc.add_call(None, {"model_name": "gemini-3.5-flash-lite"}, 100.0)
    assert c1["usage_available"] is True and c1["total_tokens"] == 165
    assert c2["usage_available"] is False and c2["input_tokens"] is None
    summary = acc.to_summary_dict()
    assert summary["llm_calls"] == 2
    assert summary["total_input_tokens"] == 120
    assert summary["total_output_tokens"] == 45
    assert summary["total_tokens"] == 165
    assert summary["total_cached_tokens"] == 10
    print("[PASS] AuditTokenAccumulator exact usage & unavailable-handling unit test")


def test_real_audits_and_langsmith_traces(client: TestClient):
    configure_langsmith()
    ls_client = LangSmithClient()
    project = os.getenv("LANGSMITH_PROJECT", "digital-audit-copilot")

    captured_llm_updates = []
    orig_update = LangSmithClient.update_run

    def spy_update(self, run_id, **kwargs):
        meta = (kwargs.get("extra") or {}).get("metadata") or {}
        if "ls_model_name" in meta or "usage_metadata" in meta:
            captured_llm_updates.append(
                {
                    "run_id": str(run_id),
                    "ls_provider": meta.get("ls_provider"),
                    "ls_model_name": meta.get("ls_model_name"),
                    "requested_model": meta.get("requested_model"),
                    "usage_metadata": meta.get("usage_metadata"),
                }
            )
        return orig_update(self, run_id, **kwargs)

    LangSmithClient.update_run = spy_update
    try:
        # 1. Run real audit on https://example.com
        r1 = client.post("/api/audit/runs/start", json={"url": "https://example.com", "max_pages": 1, "max_depth": 1})
        assert r1.status_code == 200, r1.text
        a1 = r1.json()["audit_id"]
        st1 = wait_for_audit(client, a1, timeout_s=90.0)
        assert st1["status"] == "completed", st1
        assert st1.get("usage") is not None and st1["usage"]["total_tokens"] > 0, st1
        run1 = audit_service._runs[a1]
        print(f"[PASS] example.com audit completed: usage={st1['usage']}")

        # 2. Run real audit on https://books.toscrape.com/
        r2 = client.post("/api/audit/runs/start", json={"url": "https://books.toscrape.com/", "max_pages": 2, "max_depth": 1})
        assert r2.status_code == 200, r2.text
        a2 = r2.json()["audit_id"]
        st2 = wait_for_audit(client, a2, timeout_s=120.0)
        assert st2["status"] in ("completed", "partially_completed"), st2
        assert st2.get("usage") is not None and st2["usage"]["total_tokens"] > 0, st2
        run2 = audit_service._runs[a2]
        print(f"[PASS] books.toscrape.com audit completed: audited={st2['coverage']['audited_pages']}, usage={st2['usage']}")

        # 3. Run existing LangGraph general chat
        chat_res = client.post("/api/audit/chat", json={"question": "What is a security header audit?"})
        assert chat_res.status_code == 200 and len(chat_res.json().get("answer", "")) > 20
        print("[PASS] General LangGraph/Gemini chat succeeded")
    finally:
        LangSmithClient.update_run = orig_update

    assert len(captured_llm_updates) >= 3, f"Expected >=3 child LLM updates, got {captured_llm_updates}"
    for upd in captured_llm_updates:
        assert upd["ls_provider"] == "google_genai", upd
        assert upd["ls_model_name"] == "gemini-3.5-flash-lite", upd
        assert upd["usage_metadata"] and upd["usage_metadata"].get("total_tokens", 0) > 0, upd
    print(f"[PASS] Verified child LLM runs sent ls_provider=google_genai, ls_model_name=gemini-3.5-flash-lite ({len(captured_llm_updates)} runs)")

    # Verify in-memory RunTree & real Gemini token usage metadata
    for label, run in [("example.com", run1), ("books.toscrape.com", run2)]:
        assert run.llm_usage.get("usage_available") is True, f"{label} missing real Gemini usage: {run.llm_usage}"
        assert (run.llm_usage.get("llm_calls") or 0) >= 1, f"{label} expected >=1 LLM call: {run.llm_usage}"
        assert (run.llm_usage.get("total_tokens") or 0) > 0, f"{label} expected >0 tokens: {run.llm_usage}"
        assert run.root_run is not None, f"{label} missing LangSmith root_run"
        assert run.root_run.id and run.root_run.trace_id and run.root_run.dotted_order
        try:
            trace_url = run.root_run.get_url()
        except Exception:
            trace_url = "(unavailable with tracing-only key)"
        print(f"[LangSmith] {label} root_run id={run.root_run.id} trace_id={run.root_run.trace_id} url={trace_url}")

    # Flush LangSmith background queue and attempt trace read-back
    ls_client.flush()
    time.sleep(2.0)

    try:
        root_runs = list(ls_client.list_runs(project_name=project, is_root=True, limit=15))
    except Exception as exc:
        err_msg = str(exc)
        if "403" in err_msg or "projects:read" in err_msg:
            print(
                f"[INFO] LangSmith read-back skipped (ingest/tracing-only API key cannot call list_runs): {err_msg}"
            )
            return
        raise

    root_names = [r.name for r in root_runs]
    print(f"[LangSmith] Recent root runs in '{project}': {root_names[:6]}")
    assert "digital_audit" in root_names, f"Missing digital_audit root trace in {root_names}"
    assert "audit_chat_langgraph" in root_names, f"Missing audit_chat_langgraph root trace in {root_names}"

    # Inspect child runs of the most recent digital_audit trace
    latest_audit_run = next(r for r in root_runs if r.name == "digital_audit")
    child_runs = list(ls_client.list_runs(project_name=project, trace_id=latest_audit_run.trace_id, limit=100))
    child_names = {r.name for r in child_runs}
    print(f"[LangSmith] Child span names ({len(child_runs)} total runs): {sorted(child_names)}")

    for expected_span in [
        "url_validation",
        "website_crawl",
        "browser_initialization",
        "robots_txt_discovery",
        "sitemap_discovery",
        "page_visit",
        "dom_extraction",
        "accessibility_analysis",
        "network_analysis",
        "performance_analysis",
        "audit_category_execution",
        "finding_consolidation",
        "report_generation",
        "executive_summary_synthesis",
    ]:
        assert expected_span in child_names, f"Missing nested span '{expected_span}' in LangSmith!"

    llm_runs = [r for r in child_runs if r.run_type == "llm"]
    assert len(llm_runs) >= 1, "Expected at least one Gemini LLM child run in LangSmith!"
    llm_r = llm_runs[0]
    print(
        f"[LangSmith] Gemini LLM run '{llm_r.name}': input_tokens={llm_r.prompt_tokens}, "
        f"output_tokens={llm_r.completion_tokens}, total_tokens={llm_r.total_tokens}"
    )
    assert (llm_r.total_tokens or 0) > 0, "Expected non-zero Gemini token count in LangSmith"

    # Privacy check: ensure no API key or raw HTML leaked in trace inputs/outputs
    api_key = os.getenv("LANGSMITH_API_KEY", "")
    for r in child_runs:
        serialized = str(r.inputs or "") + str(r.outputs or "")
        if api_key:
            assert api_key not in serialized, "LANGSMITH_API_KEY leaked in trace!"
        assert "<html" not in serialized.lower(), "Raw HTML leaked in trace!"

    print(f"[PASS] Verified LangSmith parent/child traces, tokens, and privacy for trace_id={latest_audit_run.trace_id}")


def test_disabled_tracing_fallback(client: TestClient):
    orig_tracing = os.environ.get("LANGSMITH_TRACING")
    orig_lc = os.environ.get("LANGCHAIN_TRACING_V2")
    try:
        os.environ["LANGSMITH_TRACING"] = "false"
        os.environ["LANGCHAIN_TRACING_V2"] = "false"
        r = client.post("/api/audit/runs/start", json={"url": "https://example.com", "max_pages": 1, "max_depth": 0})
        assert r.status_code == 200
        st = wait_for_audit(client, r.json()["audit_id"], timeout_s=60.0)
        assert st["status"] == "completed"
        c = client.post("/api/audit/chat", json={"question": "Say OK"})
        assert c.status_code == 200
        print("[PASS] Disabled LangSmith tracing fallback: audit and chat both succeeded")
    finally:
        if orig_tracing is not None:
            os.environ["LANGSMITH_TRACING"] = orig_tracing
        if orig_lc is not None:
            os.environ["LANGCHAIN_TRACING_V2"] = orig_lc


if __name__ == "__main__":
    test_token_accumulator_unit()
    with TestClient(app) as client:
        test_real_audits_and_langsmith_traces(client)
        test_disabled_tracing_fallback(client)
    print("\nALL LANGSMITH OBSERVABILITY TESTS PASSED!")
