"""LLM_PROVIDER / LLM_QUANT presets, /api/llm/models and the .env loader."""
import os
import shutil
from pathlib import Path

import pytest
import requests

from app import create_app
from app.llm import get_llm_client, presets
from app.llm.openai_compat import OpenAICompatClient

ROOT = Path(__file__).resolve().parent.parent


def test_resolve_defaults_and_overrides():
    r = presets.resolve({})
    assert r["provider"] == "lmstudio" and r["quant"] == "q6"
    assert r["base_url"] == "http://localhost:1234/v1"
    assert r["model"] == presets.DEFAULT_MODELS["lmstudio"]["q6"]
    assert r["model_source"].startswith("placeholder")

    r = presets.resolve({"LLM_PROVIDER": "Ollama", "LLM_QUANT": "q8"})
    assert r["base_url"] == "http://localhost:11434/v1" and r["model"] == "qwen3:8b-q8_0"

    r = presets.resolve({"LLM_PROVIDER": "ollama", "LLM_MODEL_Q6": "hf.co/x/y:Q6_K"})
    assert r["model"] == "hf.co/x/y:Q6_K" and r["model_source"] == "LLM_MODEL_Q6"

    r = presets.resolve({"LLM_QUANT": "q8", "LLM_MODEL_Q8": "m8", "LLM_MODEL": "explicit",
                         "LLM_BASE_URL": "http://h:9/v1/"})
    assert r["model"] == "explicit" and r["base_url"] == "http://h:9/v1"

    assert presets.resolve({"LLM_PROVIDER": "bogus", "LLM_QUANT": "q4"})["provider"] == "lmstudio"


def _app(tmp_path, **cfg):
    schema = tmp_path / "schema.json"
    shutil.copy(ROOT / "data" / "schema.json", schema)
    return create_app({"TESTING": True, "DATABASE": str(tmp_path / "t.db"),
                       "SCHEMA_PATH": str(schema), **cfg})


def test_create_app_overrides_follow_provider(tmp_path):
    # Config holds import-time auto values; overriding only LLM_PROVIDER/LLM_QUANT must re-resolve.
    app = _app(tmp_path, LLM_BACKEND="openai_compat", LLM_PROVIDER="ollama", LLM_QUANT="q8")
    if app.config.get("LLM_BASE_URL_FROM_ENV") or app.config.get("LLM_MODEL_FROM_ENV"):
        pytest.skip("LLM_BASE_URL / LLM_MODEL set in the test environment")
    c = get_llm_client(app.config)
    assert isinstance(c, OpenAICompatClient)
    assert c.base_url == "http://localhost:11434/v1" and c.model == "qwen3:8b-q8_0"


def test_llmop_uses_resolved_model(tmp_path):
    app = _app(tmp_path, LLM_BACKEND="llmop", LLM_MODEL_Q6="my-q6")
    if app.config.get("LLM_MODEL_FROM_ENV"):
        pytest.skip("LLM_MODEL set in the test environment")
    assert get_llm_client(app.config).model == "my-q6"


class Resp:
    def __init__(self, status, data):
        self.status_code, self._data, self.text, self.headers = status, data, str(data), {}

    def json(self):
        return self._data


def test_api_llm_models(tmp_path, monkeypatch):
    seen = []

    def fake_get(url, headers=None, timeout=None):
        seen.append(url)
        return Resp(200, {"data": [{"id": "qwen/qwen3-8b"}, {"id": "text-embedding-nomic"}]})

    monkeypatch.setattr(requests, "get", fake_get)
    app = _app(tmp_path, LLM_BACKEND="openai_compat", LLM_BASE_URL="http://lm:1234/v1",
               LLM_MODEL="text-embedding-nomic")
    r = app.test_client().get("/api/llm/models").get_json()
    assert seen == ["http://lm:1234/v1/models"]
    assert r["ok"] and r["ids"] == ["qwen/qwen3-8b", "text-embedding-nomic"]
    assert r["configured_model_found"] is True
    assert r["llmop_init"].startswith("llmop init --backend-type lmstudio --backend-url http://lm:1234")


def test_api_llm_models_unreachable(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise requests.exceptions.ConnectionError("refused")

    monkeypatch.setattr(requests, "get", boom)
    app = _app(tmp_path, LLM_BACKEND="openai_compat", LLM_BASE_URL="http://127.0.0.1:9/v1")
    resp = app.test_client().get("/api/llm/models")
    assert resp.status_code == 502 and resp.get_json()["ok"] is False


def test_api_llm_models_llmop_and_fake(tmp_path, monkeypatch):
    monkeypatch.setattr(requests, "get", lambda url, headers=None, timeout=None:
                        Resp(200, {"data": [{"id": "qwen3.5:9b"}]}))
    app = _app(tmp_path, LLM_BACKEND="llmop", LLMOP_MODEL="qwen3.5:9b")
    r = app.test_client().get("/api/llm/models").get_json()
    assert r["ids"] == ["qwen3.5:9b"] and r["base_url"] == "http://127.0.0.1:8781/v1"
    (tmp_path / "f").mkdir()
    app = _app(tmp_path / "f", LLM_BACKEND="fake")
    assert app.test_client().get("/api/llm/models").get_json()["ids"] == ["fake"]


def test_schema_page_shows_llm_summary(tmp_path):
    html = _app(tmp_path, LLM_BACKEND="openai_compat", LLM_PROVIDER="ollama",
                LLM_MODEL_Q8="qwen3:8b-q8_0", LLM_QUANT="q8").test_client().get("/schema").get_data(as_text=True)
    assert 'href="/settings"' in html and "Ollama" in html and "唯讀" not in html


def test_dotenv_loader(tmp_path, monkeypatch):
    src = (ROOT / "run.py").read_text(encoding="utf-8")
    # exec only the loader function (importing run.py would build the app)
    ns = {"__file__": str(ROOT / "run.py")}
    exec(src.split("load_dotenv()  #")[0], ns)
    env = tmp_path / ".env"
    env.write_text('# c\nexport T_A=1\nT_B="x y"\nT_C=v # note\nT_D=\nT_KEEP=new\n', encoding="utf-8")
    for k in ("T_A", "T_B", "T_C", "T_D"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("T_KEEP", "old")
    ns["load_dotenv"](env)
    assert os.environ["T_A"] == "1" and os.environ["T_B"] == "x y" and os.environ["T_C"] == "v"
    assert "T_D" not in os.environ and os.environ["T_KEEP"] == "old"
