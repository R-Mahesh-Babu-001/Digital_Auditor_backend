"""Shared pytest fixtures for backend test suites."""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.main import app
from app.modules.auth.dependencies import rate_limiter
from app.modules.auth.models import Role
from app.modules.auth.store import auth_store


def authenticate_client(
    test_client: TestClient,
    email: str = "pytest_admin@example.com",
    password: str = "PytestPassword123!",
) -> TestClient:
    """Ensure the shared pytest service account exists and attach its Bearer token."""
    rate_limiter.reset()
    res = test_client.post("/api/auth/login", json={"email": email, "password": password})
    if res.status_code != 200:
        try:
            auth_store.create_user(
                email=email,
                password=password,
                full_name="Pytest Runner",
                role=Role.ADMIN,
            )
        except ValueError:
            pass
        res = test_client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    token = res.json()["access_token"]
    test_client.headers.update({"Authorization": f"Bearer {token}"})
    return test_client


@pytest.fixture(scope="module")
def client():
    """Provide an authenticated FastAPI TestClient with lifespan startup/shutdown."""
    with TestClient(app) as test_client:
        yield authenticate_client(test_client)
