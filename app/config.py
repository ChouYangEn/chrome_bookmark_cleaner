import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev")
    DATABASE = os.environ.get("DATABASE", str(BASE_DIR / "data" / "app.db"))
    SCHEMA_PATH = os.environ.get("SCHEMA_PATH", str(BASE_DIR / "data" / "schema.json"))
    MAX_CONTENT_LENGTH = 50 * 1024 * 1024

    # LLM settings (see ARCHITECTURE.md)
    LLM_BACKEND = os.environ.get("LLM_BACKEND", "openai_compat")  # openai_compat | llmop | fake
    LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1")
    LLM_MODEL = os.environ.get("LLM_MODEL", "qwen2.5:7b-instruct")
    LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
    LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "120"))

    PAGE_SIZE = 20
