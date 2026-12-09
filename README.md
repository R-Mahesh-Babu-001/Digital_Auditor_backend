# Digital Audit Copilot — Backend

FastAPI backend powering the LangGraph + Google Gemini audit assistant, Playwright Chromium + Xvfb + FFmpeg live website auditor, and ChromaDB + Gemini Embedding 2 guideline RAG system.

## Requirements

- Python `3.14.4` (see `.python-version`)
- `uv` (`0.13.10`)
- System packages for live crawler: `Xvfb`, `ffmpeg`, Playwright Chromium dependencies
- Docker Engine & Docker Compose v2 (for containerized execution)

## Environment Setup

```bash
cd digital-audit-backend
cp .env.example .env
# Set GOOGLE_API_KEY (and optionally LANGSMITH_API_KEY)
```

## Local Development

```bash
cd digital-audit-backend
uv sync --frozen
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

## Docker Commands (Run from Project Root)

```bash
# Build
docker compose -f digital-audit-backend/deployment/compose.yaml build

# Start
docker compose -f digital-audit-backend/deployment/compose.yaml up -d

# Logs
docker compose -f digital-audit-backend/deployment/compose.yaml logs -f

# Stop
docker compose -f digital-audit-backend/deployment/compose.yaml down
```

## Running Tests

```bash
cd digital-audit-backend
.venv/bin/pytest tests/test_knowledge_rag.py -v
```

## Documentation

- [System Architecture](docs/architecture/system-architecture.md)
- [RAG Architecture](docs/architecture/rag-architecture.md)
- [Docker Architecture](docs/architecture/docker-architecture.md)
- [API Reference](docs/api/api-reference.md)
- [Implementation Roadmap](docs/implementation/implementation-roadmap.md)
- [Implementation Report](docs/implementation/implementation-report.md)
- [Troubleshooting](docs/troubleshooting/common-issues.md)
