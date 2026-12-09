import shutil
from pathlib import Path

import pytest

from app import create_app

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def app(tmp_path):
    schema = tmp_path / "schema.json"
    shutil.copy(ROOT / "data" / "schema.json", schema)
    app = create_app({
        "TESTING": True,
        "DATABASE": str(tmp_path / "test.db"),
        "SCHEMA_PATH": str(schema),
        "LLM_BACKEND": "fake",
        "LLM_RETRY_DELAY": 0,
    })
    yield app


@pytest.fixture
def client(app):
    return app.test_client()
