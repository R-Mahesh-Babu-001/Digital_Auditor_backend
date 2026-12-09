# Docker Architecture — Digital Audit Copilot Backend

## 1. Container Overview

The FastAPI backend (`digital-audit-backend/`) is containerized via `digital-audit-backend/deployment/Dockerfile` and orchestrated via `digital-audit-backend/deployment/compose.yaml` (using `context: ..`, i.e., `digital-audit-backend/`, with `.dockerignore` at the backend root). The React/Vite frontend runs via its Vite dev/build workflow (`npm run dev` / `npm run build`), proxying `/api` and `/health` to `http://127.0.0.1:8000`.

---

## 2. Image Build & Dependencies

- **Base Image:** `python:3.14-slim` (matching the project's Python 3.14.4 runtime).
- **Package Installation:** `python -m pip install --no-cache-dir -r requirements.txt` (pinned production dependencies exported from `pyproject.toml`/`uv.lock`, without `uv` or dev dependencies inside the image).
- **Browser, Streaming & OCR System Packages:**
  - `xvfb` — per-crawl virtual X11 display (`:110`–`:199`) for headed Playwright Chromium.
  - `ffmpeg` — captures Xvfb display via `x11grab` and streams live MJPEG to `/api/crawler/{crawl_id}/stream`.
  - `tesseract-ocr`, `tesseract-ocr-eng`, `tesseract-ocr-osd` — Tesseract OCR engine, English traineddata, and orientation/script detection for scanned PDFs (paired with `pytesseract`, `PyMuPDF`, and `Pillow`).
  - `tini` — lightweight init process (`ENTRYPOINT ["tini", "--", "/usr/local/bin/entrypoint.sh"]`) to reap zombie processes when crawls are cancelled or the container stops.
  - `curl` — container healthcheck probe against `GET /health`.
- **Playwright Chromium:** Installed via `playwright install --with-deps chromium` into `PLAYWRIGHT_BROWSERS_PATH=/ms-playwright` with `o+rX` permissions so the non-root user (`appuser`, UID/GID `10001`) can launch Chromium.

For AWS ECS / ECR deployment sizing, EFS writable mounts, Secrets Manager, and ALB configuration, see [aws-ecs-deployment.md](aws-ecs-deployment.md).

---

## 3. Non-Root Execution & Security Decisions

- **Non-root user:** `appuser` (UID/GID `10001`) owns `/app` and `/app/data`.
- **Runtime secrets:** Secrets (`GOOGLE_API_KEY`, `LANGSMITH_API_KEY`) are injected at runtime via `env_file: ./digital-audit-backend/.env` in `compose.yaml`. `.dockerignore` excludes `.env`, `.venv/`, `data/`, and `*.sqlite3` so no secrets or runtime data are baked into the image.
- **Shared memory:** `shm_size: "1gb"` is configured in `compose.yaml` for Chromium stability alongside `--disable-dev-shm-usage`.
- **Privilege hardening:** `security_opt: ["no-new-privileges:true"]` is enabled.
- **SSRF protection:** Docker does not replace application-level SSRF checks; `app/modules/browser/security.py` (`validate_url_security`, `is_ip_forbidden`) remains active for all crawl URLs and Playwright subresource routes.

---

## 4. Persistent Volumes

A named Docker volume `digital_audit_data` is mounted at `/app/data`:
- `/app/data/chroma/` — ChromaDB persistent vector store (`CHROMA_PERSIST_DIRECTORY`).
- `/app/data/documents/` — Uploaded guideline files (`KNOWLEDGE_DOCUMENTS_DIR`).
- `/app/data/knowledge.sqlite3` — SQLite document catalogue (`KNOWLEDGE_DB_PATH`).

---

## 5. Startup & Shutdown

- **Startup:** `tini -- /usr/local/bin/entrypoint.sh` (from `deployment/docker/entrypoint.sh`), which ensures `/app/data/chroma` and `/app/data/documents` exist and executes `uvicorn app.main:app --host 0.0.0.0 --port 8000`.
- **Healthcheck:** `curl -fsS http://127.0.0.1:8000/health` every 30s.
- **Shutdown:** FastAPI `lifespan` calls `browser_manager.cleanup_all()` and `crawl_manager.cleanup_all()`, terminating active Playwright contexts, Xvfb displays, and FFmpeg streams, with `tini` reaping any remaining child processes.

## 6. Commands (from Project Root)

```bash
docker compose -f digital-audit-backend/deployment/compose.yaml build
docker compose -f digital-audit-backend/deployment/compose.yaml up -d
docker compose -f digital-audit-backend/deployment/compose.yaml logs -f
docker compose -f digital-audit-backend/deployment/compose.yaml down
```
