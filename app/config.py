import os
from pathlib import Path

from .llm import presets as _presets

BASE_DIR = Path(__file__).resolve().parent.parent


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev")
    DATABASE = os.environ.get("DATABASE", str(BASE_DIR / "data" / "app.db"))
    SCHEMA_PATH = os.environ.get("SCHEMA_PATH", str(BASE_DIR / "data" / "schema.json"))
    MAX_CONTENT_LENGTH = 50 * 1024 * 1024

    # LLM settings are edited on the /settings page and stored in LLM_SETTINGS_PATH
    # (default: llm_settings.json next to DATABASE, i.e. data/llm_settings.json; gitignored).
    # The LLM_* / LLMOP_* variables below only SEED that file on first run (docs/LLM_SETUP.md).
    LLM_SETTINGS_PATH = os.environ.get("LLM_SETTINGS_PATH", "")
    LLM_RETRY_DELAY = float(os.environ.get("LLM_RETRY_DELAY", "3"))  # offline/server retry spacing (s)
    LLM_BACKEND = os.environ.get("LLM_BACKEND", "openai_compat")  # openai_compat | llmop | fake
    # Local-LLM presets (app/llm/presets.py, docs/LLM_SETUP.md). LLM_BASE_URL / LLM_MODEL set
    # explicitly in the environment override the presets; otherwise they are derived from
    # LLM_PROVIDER (lmstudio | ollama) and LLM_QUANT (q6 | q8) + LLM_MODEL_Q6 / LLM_MODEL_Q8.
    LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "lmstudio")
    LLM_QUANT = os.environ.get("LLM_QUANT", "q6")
    LLM_MODEL_Q6 = os.environ.get("LLM_MODEL_Q6", "")  # empty -> placeholder default per provider
    LLM_MODEL_Q8 = os.environ.get("LLM_MODEL_Q8", "")
    LLM_BASE_URL_FROM_ENV = bool(os.environ.get("LLM_BASE_URL"))
    LLM_MODEL_FROM_ENV = bool(os.environ.get("LLM_MODEL"))
    _LLM_BASE_URL_AUTO = _presets.resolve({**os.environ, "LLM_BASE_URL": "", "LLM_MODEL": ""})["base_url"]
    _LLM_MODEL_AUTO = _presets.resolve({**os.environ, "LLM_BASE_URL": "", "LLM_MODEL": ""})["model"]
    LLM_BASE_URL = os.environ.get("LLM_BASE_URL") or _LLM_BASE_URL_AUTO
    LLM_MODEL = os.environ.get("LLM_MODEL") or _LLM_MODEL_AUTO
    LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
    LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "120"))

    # LLMOP backend (LLM_BACKEND=llmop; see app/llm/llmop_adapter.py and docs/LLM_SETUP.md)
    LLMOP_MODE = os.environ.get("LLMOP_MODE", "auto")  # auto | http | sdk (auto: sdk if LLMOP_PROFILE set)
    LLMOP_BASE_URL = os.environ.get("LLMOP_BASE_URL", "http://127.0.0.1:8781/v1")  # http mode
    LLMOP_API_KEY = os.environ.get("LLMOP_API_KEY", "")  # sk-llop-...; empty = keyless local /v1
    LLMOP_MODEL = os.environ.get("LLMOP_MODEL", "")  # empty -> LLM_MODEL
    LLMOP_PROFILE = os.environ.get("LLMOP_PROFILE", "")  # sdk mode: llmop client profile name
    LLMOP_HOME = os.environ.get("LLMOP_HOME", "")  # sdk mode: profile dir (default ~/.llmop)
    LLMOP_TIMEOUT = os.environ.get("LLMOP_TIMEOUT", "")  # empty -> LLM_TIMEOUT

    PAGE_SIZE = 20
