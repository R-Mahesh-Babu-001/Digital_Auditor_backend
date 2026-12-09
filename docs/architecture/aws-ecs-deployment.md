# AWS ECS / ECR Deployment Guide — Digital Audit Copilot Backend

This document covers AWS deployment requirements separately from the local Docker configuration.

## 1. ECR Image Publishing
- Build from `digital-audit-backend/` context using `deployment/Dockerfile` (`linux/amd64` or matching ECS Fargate/EC2 architecture).
- Tag images with immutable Git SHA or release version tags (avoid relying solely on `:latest` in production ECS task definitions).

## 2. ECS Task Sizing & Shared Memory
- **CPU / Memory:** Recommend at least **2 vCPU / 4 GB RAM** per task because the container runs FastAPI, ChromaDB/ONNXRuntime, headed Chromium inside Xvfb, FFmpeg MJPEG encoding, and Tesseract OCR.
- **Shared Memory (`/dev/shm`):**
  - On **ECS EC2 launch type**, configure `linuxParameters.sharedMemorySize` (e.g., `1024` MiB) in the container definition.
  - On **ECS Fargate**, `--disable-dev-shm-usage` is already enabled in `BrowserManager` and `CrawlManager`, so Chromium falls back to `/tmp` safely.

## 3. Writable Paths & Persistent Storage (EFS)
- Do **not** set `readonlyRootFilesystem: true` unless you mount writable volumes for:
  - `/app/data` (EFS access point owned by UID/GID `10001:10001` for `chroma/`, `documents/`, `attachments/`, `knowledge.sqlite3`, `conversations.sqlite3`)
  - `/tmp` (ephemeral writable volume for Xvfb `.X11-unix` sockets, Chromium temp files, and Tesseract/PyMuPDF temp buffers)
- Note: SQLite (`knowledge.sqlite3`, `conversations.sqlite3`) and embedded ChromaDB are single-writer per file; run **1 active task** (`desiredCount: 1`) against a shared EFS volume unless migrating to a multi-writer database.

## 4. Secrets Manager Integration
- Never bake `.env` or API keys into the ECR image.
- Inject `GOOGLE_API_KEY` and `LANGSMITH_API_KEY` via ECS Task Definition `secrets` (from AWS Secrets Manager or SSM Parameter Store).
- Non-secret runtime config (`GEMINI_MODEL`, `GEMINI_EMBEDDING_MODEL`, `GEMINI_EMBEDDING_DIMENSIONS`, `OCR_ENABLED`, `OCR_LANGUAGE`, `DATA_DIR`) can be set in `environment`.

## 5. ALB Health Checks & Graceful Shutdown
- **ALB Target Group Health Check:** `GET /health` on port `8000` (expected `200 OK`, `{"status": "running"}`).
- **Graceful Shutdown:** `tini` forwards `SIGTERM` to `uvicorn`, triggering FastAPI `lifespan` cleanup (`browser_manager.cleanup_all()` and `crawl_manager.cleanup_all()`). Set ECS `stopTimeout` to `30`–`60` seconds.
- **Logging:** `PYTHONUNBUFFERED=1` sends all Uvicorn/application logs to `stdout`/`stderr` for ECS `awslogs` (CloudWatch Logs).

## 6. Browser Security & SSRF
- Chromium runs as non-root UID/GID `10001`.
- Application-level SSRF protection (`app/modules/browser/security.py`) blocks private/loopback/link-local/cloud-metadata IPs (including `169.254.169.254` ECS/EC2 metadata) on initial URLs, redirects, sitemaps, and Playwright subresource routes.
- Additionally, configure ECS Task Security Groups / VPC egress rules to restrict outbound access to internal VPC CIDRs and instance metadata where appropriate.

---

## 7. Private S3 Document Storage & Least-Privilege IAM Policy

- **Bucket Configuration:** Private S3 bucket with **Block Public Access** enabled, versioning enabled, and default encryption (`SSE-S3` AES256 or `SSE-KMS` via `S3_KMS_KEY_ID`).
- **Environment Variables:** Set `STORAGE_BACKEND=s3`, `AWS_REGION=<region>`, `S3_DOCUMENTS_BUCKET=<bucket-name>`, and optionally `S3_KMS_KEY_ID=<kms-key-arn>`. Do **not** set `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`; `boto3` uses the ECS Task IAM Role automatically.
- **Object Key Prefixes:**
  - `guidelines/{workspace_id}/{document_id}/original/{filename}`
  - `chat-attachments/{workspace_id}/{conversation_id}/{document_id}/original/{filename}`
  - `audit-artifacts/{workspace_id}/{audit_run_id}/{filename}`

### Minimum ECS Task Role IAM Policy

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "DocumentObjectAccess",
      "Effect": "Allow",
      "Action": [
        "s3:PutObject",
        "s3:GetObject",
        "s3:DeleteObject"
      ],
      "Resource": [
        "arn:aws:s3:::YOUR_S3_DOCUMENTS_BUCKET/guidelines/*",
        "arn:aws:s3:::YOUR_S3_DOCUMENTS_BUCKET/chat-attachments/*",
        "arn:aws:s3:::YOUR_S3_DOCUMENTS_BUCKET/audit-artifacts/*"
      ]
    }
  ]
}
```
*(If using `S3_KMS_KEY_ID`, also grant `kms:Encrypt`, `kms:Decrypt`, and `kms:GenerateDataKey` on that specific KMS key ARN.)*

---

## 8. Multi-Task ECS Production Migration Recommendations

While S3 stores original uploaded documents durably across tasks, the current metadata catalogues (`knowledge.sqlite3`, `conversations.sqlite3`) and embedded vector store (`ChromaDB` on `/app/data/chroma`) are single-writer local/EFS files. Before scaling beyond `desiredCount: 1` ECS task:
1. Migrate SQLite catalogues (`DocumentCatalogue`, `AttachmentCatalogue`, `ConversationStore`, `SQLiteCheckpointSaver`) to **Amazon RDS PostgreSQL**.
2. Migrate embedded `ChromaDB` to a dedicated vector service (e.g., **hosted ChromaDB** or **pgvector** on RDS PostgreSQL).
