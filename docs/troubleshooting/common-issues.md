# Troubleshooting — Common Issues

## 1. Docker Socket Permission Denied
- **Symptom:** `permission denied while trying to connect to the docker API at unix:///var/run/docker.sock`
- **Fix:** Ensure your user is in the `docker` group (`sudo usermod -aG docker $USER` and re-login) or run on a host with Docker daemon access.

## 2. Gemini Embedding / Chat 403 or Missing Key
- **Symptom:** `502` error on `/api/knowledge/upload` or `/api/audit/chat`.
- **Fix:** Verify `GOOGLE_API_KEY` in `digital-audit-backend/.env` and ensure outbound network access to `generativelanguage.googleapis.com` is permitted.

## 3. Scanned PDF Rejected
- **Symptom:** `400: PDF '...' contains no extractable text (it may be scanned or image-only; OCR is not enabled).`
- **Cause:** `pypdf` extracts embedded text only; OCR is intentionally not enabled so empty/scanned PDFs are never silently marked as indexed.

## 4. Port 8000 or 5173 Already in Use
- **Fix:** Stop existing `uvicorn` or `vite` processes before starting local dev servers or `docker compose up`.
