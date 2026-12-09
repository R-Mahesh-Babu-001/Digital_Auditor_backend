"""LangSmith observability, safe nested spans, and Gemini token usage tracking."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, Iterator, Optional
import uuid

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

_CONFIGURED = False
_TRACER_HOOK_INSTALLED = False


def _extract_resolved_model_from_outputs(outputs: Optional[dict[str, Any]]) -> tuple[Optional[str], Optional[str]]:
    if not isinstance(outputs, dict):
        return None, None
    generations = outputs.get("generations")
    if not isinstance(generations, list):
        return None, None
    for gen_list in generations:
        if not isinstance(gen_list, list):
            continue
        for gen in gen_list:
            if not isinstance(gen, dict):
                continue
            msg = gen.get("message")
            if isinstance(msg, dict):
                kwargs = msg.get("kwargs") or {}
                rm = kwargs.get("response_metadata") or {}
                if isinstance(rm, dict) and rm.get("model_name"):
                    return str(rm["model_name"]), (str(rm["model_provider"]) if rm.get("model_provider") else None)
            gi = gen.get("generation_info") or {}
            if isinstance(gi, dict) and gi.get("model_name"):
                return str(gi["model_name"]), None
    return None, None


def _install_resolved_model_tracer_hook() -> None:
    """
    Ensure LangChainTracer updates ls_model_name / ls_provider on child LLM runs
    to the actual resolved model returned by Google Gemini (e.g. gemini-3.5-flash-lite)
    instead of keeping a rolling alias (e.g. gemini-flash-lite-latest).
    """
    global _TRACER_HOOK_INSTALLED
    if _TRACER_HOOK_INSTALLED:
        return
    try:
        from langchain_core.tracers.langchain import LangChainTracer

        orig_on_llm_end = LangChainTracer._on_llm_end

        def _patched_on_llm_end(self, run) -> None:
            try:
                resolved_model, resolved_provider = _extract_resolved_model_from_outputs(getattr(run, "outputs", None))
                if resolved_model:
                    if not isinstance(run.extra, dict):
                        run.extra = {}
                    meta = run.extra.setdefault("metadata", {})
                    prev_model = meta.get("ls_model_name")
                    if prev_model and prev_model != resolved_model:
                        meta.setdefault("requested_model", prev_model)
                    meta["ls_model_name"] = resolved_model
                    if resolved_provider:
                        meta["ls_provider"] = resolved_provider
            except Exception:
                pass
            orig_on_llm_end(self, run)

        LangChainTracer._on_llm_end = _patched_on_llm_end
        _TRACER_HOOK_INSTALLED = True
    except Exception as exc:
        logger.warning("Failed to install LangChainTracer resolved-model hook: %s", type(exc).__name__)


def configure_langsmith() -> bool:
    """
    Load backend .env and synchronize LANGSMITH_* variables with LANGCHAIN_*
    so LangGraph and LangChain callbacks trace automatically when enabled.
    Never logs or exposes secret keys.
    """
    global _CONFIGURED
    base_dir = Path(__file__).resolve().parents[2]
    load_dotenv(base_dir / ".env")

    tracing_raw = os.getenv("LANGSMITH_TRACING", os.getenv("LANGCHAIN_TRACING_V2", "false")).strip().lower()
    enabled = tracing_raw in ("true", "1", "yes", "on")
    api_key = os.getenv("LANGSMITH_API_KEY", os.getenv("LANGCHAIN_API_KEY", "")).strip()
    project = os.getenv("LANGSMITH_PROJECT", os.getenv("LANGCHAIN_PROJECT", "digital-audit-copilot")).strip()
    endpoint = os.getenv("LANGSMITH_ENDPOINT", os.getenv("LANGCHAIN_ENDPOINT", "https://api.smith.langchain.com")).strip()

    if enabled and api_key:
        os.environ["LANGSMITH_TRACING"] = "true"
        os.environ["LANGCHAIN_TRACING_V2"] = "true"
        os.environ["LANGCHAIN_API_KEY"] = api_key
        os.environ["LANGSMITH_PROJECT"] = project
        os.environ["LANGCHAIN_PROJECT"] = project
        os.environ["LANGSMITH_ENDPOINT"] = endpoint
        os.environ["LANGCHAIN_ENDPOINT"] = endpoint
        _install_resolved_model_tracer_hook()
        if not _CONFIGURED:
            logger.info("LangSmith tracing enabled (project=%s, endpoint=%s)", project, endpoint)
            _CONFIGURED = True
        return True

    os.environ["LANGCHAIN_TRACING_V2"] = "false"
    if enabled and not api_key and not _CONFIGURED:
        logger.warning("LANGSMITH_TRACING is true but LANGSMITH_API_KEY is missing; tracing disabled safely.")
        _CONFIGURED = True
    return False


def is_langsmith_enabled() -> bool:
    tracing = os.getenv("LANGSMITH_TRACING", os.getenv("LANGCHAIN_TRACING_V2", "false")).strip().lower()
    api_key = os.getenv("LANGSMITH_API_KEY", os.getenv("LANGCHAIN_API_KEY", "")).strip()
    return tracing in ("true", "1", "yes", "on") and bool(api_key)


@dataclass
class AuditTokenAccumulator:
    """Aggregates actual provider-reported token usage across LLM calls in one audit."""

    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    usage_available: bool = False
    total_llm_duration_ms: float = 0.0
    models: list[str] = field(default_factory=list)
    providers: list[str] = field(default_factory=list)
    invocations: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total_input_tokens(self) -> Optional[int]:
        return self.input_tokens if self.usage_available else None

    @property
    def total_output_tokens(self) -> Optional[int]:
        return self.output_tokens if self.usage_available else None

    @property
    def total_cached_tokens(self) -> Optional[int]:
        return self.cached_tokens if self.usage_available else None

    def add_call(
        self,
        usage_metadata: Optional[dict[str, Any]],
        response_metadata: Optional[dict[str, Any]],
        duration_ms: float,
        operation: str = "llm_invocation",
    ) -> dict[str, Any]:
        self.llm_calls += 1
        self.total_llm_duration_ms = round(self.total_llm_duration_ms + duration_ms, 2)

        resp_meta = response_metadata or {}
        model_name = str(resp_meta.get("model_name") or os.getenv("GEMINI_MODEL", "unknown"))
        provider = str(resp_meta.get("model_provider") or "google_genai")
        if model_name not in self.models:
            self.models.append(model_name)
        if provider not in self.providers:
            self.providers.append(provider)

        if isinstance(usage_metadata, dict) and (
            "input_tokens" in usage_metadata or "output_tokens" in usage_metadata or "total_tokens" in usage_metadata
        ):
            in_tok = usage_metadata.get("input_tokens")
            out_tok = usage_metadata.get("output_tokens")
            tot_tok = usage_metadata.get("total_tokens")
            details = usage_metadata.get("input_token_details") or {}
            cached = details.get("cache_read", 0) if isinstance(details, dict) else 0

            if isinstance(in_tok, int):
                self.input_tokens += in_tok
            if isinstance(out_tok, int):
                self.output_tokens += out_tok
            if isinstance(tot_tok, int):
                self.total_tokens += tot_tok
            elif isinstance(in_tok, int) and isinstance(out_tok, int):
                tot_tok = in_tok + out_tok
                self.total_tokens += tot_tok
            if isinstance(cached, int):
                self.cached_tokens += cached
            self.usage_available = True

            record = {
                "usage_available": True,
                "operation": operation,
                "model": model_name,
                "provider": provider,
                "model_name": model_name,
                "provider_name": provider,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "total_tokens": tot_tok,
                "cached_tokens": cached,
                "duration_ms": round(duration_ms, 2),
            }
            self.invocations.append(record)
            return record

        record = {
            "usage_available": False,
            "operation": operation,
            "model": model_name,
            "provider": provider,
            "model_name": model_name,
            "provider_name": provider,
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
            "cached_tokens": None,
            "duration_ms": round(duration_ms, 2),
        }
        self.invocations.append(record)
        return record

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "llm_calls": self.llm_calls,
            "usage_available": self.usage_available,
            "total_input_tokens": self.input_tokens if self.usage_available else None,
            "total_output_tokens": self.output_tokens if self.usage_available else None,
            "total_tokens": self.total_tokens if self.usage_available else None,
            "total_cached_tokens": self.cached_tokens if self.usage_available else None,
            "total_llm_duration_ms": self.total_llm_duration_ms,
            "models": list(self.models),
            "providers": list(self.providers),
        }

    def to_api_usage(self) -> dict[str, Any]:
        return {
            "llm_calls": self.llm_calls,
            "input_tokens": self.input_tokens if self.usage_available else None,
            "output_tokens": self.output_tokens if self.usage_available else None,
            "total_tokens": self.total_tokens if self.usage_available else None,
            "cached_tokens": self.cached_tokens if self.usage_available else None,
        }


_token_acc_var: ContextVar[Optional[AuditTokenAccumulator]] = ContextVar("audit_token_acc", default=None)
_thread_id_var: ContextVar[Optional[str]] = ContextVar("audit_thread_id", default=None)

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def generate_uuid7() -> str:
    """Generate an RFC 9562 UUID v7 string."""
    if hasattr(uuid, "uuid7"):
        return str(uuid.uuid7())
    ts_ms = int(time.time() * 1000) & ((1 << 48) - 1)
    rand_a = int.from_bytes(os.urandom(2), "big") & 0x0FFF
    rand_b = int.from_bytes(os.urandom(8), "big") & ((1 << 62) - 1)
    val = (ts_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0x2 << 62) | rand_b
    return str(uuid.UUID(int=val))


def ensure_thread_id(thread_id: Optional[str] = None) -> str:
    """Return a valid thread_id, generating a fresh UUID v7 if missing or invalid."""
    if isinstance(thread_id, str):
        cleaned = thread_id.strip()
        if _UUID_RE.match(cleaned):
            return cleaned.lower()
    return generate_uuid7()


def get_current_thread_id() -> Optional[str]:
    return _thread_id_var.get()


def set_current_thread_id(thread_id: Optional[str]):
    return _thread_id_var.set(thread_id)


@contextmanager
def thread_context(thread_id: Optional[str]) -> Iterator[Optional[str]]:
    """Bind a conversation thread_id into a concurrency-isolated ContextVar scope."""
    token = _thread_id_var.set(thread_id)
    try:
        yield thread_id
    finally:
        _thread_id_var.reset(token)


def get_current_token_accumulator() -> Optional[AuditTokenAccumulator]:
    return _token_acc_var.get()


def set_current_token_accumulator(acc: Optional[AuditTokenAccumulator]):
    return _token_acc_var.set(acc)


def record_llm_usage(
    response: Any,
    duration_ms: float,
    operation: str = "llm_invocation",
) -> dict[str, Any]:
    """Extract real usage_metadata from a LangChain AIMessage and record usage."""
    try:
        usage_meta = getattr(response, "usage_metadata", None)
        resp_meta = getattr(response, "response_metadata", None)
        acc = _token_acc_var.get()
        if acc is not None:
            return acc.add_call(usage_meta, resp_meta, duration_ms, operation=operation)
        temp = AuditTokenAccumulator()
        return temp.add_call(usage_meta, resp_meta, duration_ms, operation=operation)
    except Exception as exc:
        logger.warning("LLM usage recording failed safely: %s", type(exc).__name__)
        return {
            "usage_available": False,
            "operation": operation,
            "model": os.getenv("GEMINI_MODEL", "unknown"),
            "provider": "google_genai",
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
            "cached_tokens": None,
            "duration_ms": round(duration_ms, 2),
        }


class _NoOpRunTree:
    """Fallback run object when LangSmith tracing is disabled or unavailable."""

    def end(self, outputs: Optional[dict[str, Any]] = None, error: Optional[str] = None) -> None:
        pass

    def add_metadata(self, metadata: dict[str, Any]) -> None:
        pass


@contextmanager
def safe_span(
    name: str,
    run_type: str = "chain",
    inputs: Optional[dict[str, Any]] = None,
    metadata: Optional[dict[str, Any]] = None,
    tags: Optional[list[str]] = None,
    parent: Any = None,
) -> Iterator[Any]:
    """
    Create a LangSmith traceable span that never interrupts execution if tracing is
    disabled, misconfigured, or unreachable.
    """
    if not is_langsmith_enabled():
        yield _NoOpRunTree()
        return

    merged_meta = dict(metadata or {})
    tid = get_current_thread_id()
    if tid and "thread_id" not in merged_meta:
        merged_meta["thread_id"] = tid

    try:
        from langsmith import trace

        ctx = trace(
            name=name,
            run_type=run_type,
            inputs=inputs or {},
            metadata=merged_meta,
            tags=tags or [],
            parent=parent,
        )
        run_tree = ctx.__enter__()
    except Exception as exc:
        logger.warning("LangSmith span '%s' failed safely: %s", name, type(exc).__name__)
        yield _NoOpRunTree()
        return

    try:
        yield run_tree
    except BaseException as exc:
        try:
            ctx.__exit__(type(exc), exc, exc.__traceback__)
        except Exception:
            pass
        raise
    else:
        try:
            ctx.__exit__(None, None, None)
        except Exception as exc:
            logger.warning("LangSmith span '%s' exit failed safely: %s", name, type(exc).__name__)


def create_root_run(
    name: str,
    inputs: Optional[dict[str, Any]] = None,
    metadata: Optional[dict[str, Any]] = None,
    tags: Optional[list[str]] = None,
) -> tuple[Any, Optional[dict[str, str]]]:
    """Create and post a parent LangSmith RunTree for an async multi-task audit."""
    if not is_langsmith_enabled():
        return _NoOpRunTree(), None
    merged_meta = dict(metadata or {})
    tid = get_current_thread_id()
    if tid and "thread_id" not in merged_meta:
        merged_meta["thread_id"] = tid
    try:
        from langsmith.run_trees import RunTree

        rt = RunTree(
            name=name,
            run_type="chain",
            inputs=inputs or {},
            extra={"metadata": merged_meta},
            tags=tags or [],
            project_name=os.getenv("LANGSMITH_PROJECT", "digital-audit-copilot"),
        )
        rt.post()
        return rt, rt.to_headers()
    except Exception as exc:
        logger.warning("LangSmith root run '%s' failed safely: %s", name, type(exc).__name__)
        return _NoOpRunTree(), None


def finish_root_run(
    root_run: Any,
    outputs: Optional[dict[str, Any]] = None,
    metadata: Optional[dict[str, Any]] = None,
    error: Optional[str] = None,
) -> None:
    """Safely finalize and patch a parent LangSmith RunTree."""
    if isinstance(root_run, _NoOpRunTree) or root_run is None:
        return
    try:
        if metadata:
            root_run.add_metadata(metadata)
        root_run.end(outputs=outputs or {}, error=error)
        root_run.patch()
    except Exception as exc:
        logger.warning("LangSmith root run finish failed safely: %s", type(exc).__name__)
