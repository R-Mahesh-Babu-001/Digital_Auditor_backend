"""Real-time crawl progress event tracking and SSE broadcasting."""
from datetime import datetime, timezone
from typing import Optional

from app.modules.crawler.models import CrawlEvent, CrawlSession

MAX_STORED_EVENTS = 250


def emit_event(
    session: CrawlSession,
    event_type: str,
    message: str,
    url: Optional[str] = None,
    depth: Optional[int] = None,
) -> CrawlEvent:
    """Record a real crawl progress event and notify any active SSE subscribers."""
    event = CrawlEvent(
        event_type=event_type,
        timestamp=datetime.now(timezone.utc),
        message=message,
        url=url,
        depth=depth,
    )
    session.events.append(event)
    if len(session.events) > MAX_STORED_EVENTS:
        session.events = session.events[-MAX_STORED_EVENTS:]

    payload = {
        "event_type": event.event_type,
        "timestamp": event.timestamp.isoformat(),
        "message": event.message,
        "url": event.url,
        "depth": event.depth,
        "pages_discovered": session.pages_discovered,
        "pages_queued": session.pages_queued,
        "pages_visited": session.pages_visited,
        "pages_succeeded": session.pages_succeeded,
        "pages_failed": session.pages_failed,
        "pages_skipped": session.pages_skipped,
        "status": session.status,
    }

    for queue in list(session.subscribers):
        try:
            queue.put_nowait(payload)
        except Exception:
            pass

    return event
