import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    library = tmp_path / "Music"
    library.mkdir()
    monkeypatch.setenv("ANTRA_LIBRARY_ROOT", str(library))
    monkeypatch.setenv("ANTRA_ALLOW_WRITES", "0")
    monkeypatch.setenv("ANTRA_API_RATE_LIMIT", "100000")
    from app.config import reset_settings_cache
    from app.deps import reset_limiter
    reset_settings_cache()
    reset_limiter()
    yield
    reset_settings_cache()
    reset_limiter()


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from app.main import create_app
    return TestClient(create_app())
