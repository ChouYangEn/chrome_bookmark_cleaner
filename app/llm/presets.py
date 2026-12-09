"""Local-LLM presets: provider (lmstudio | ollama) x quant (q6 | q8) -> base URL + model.

Resolution order (see docs/LLM_SETUP.md):
  base URL : LLM_BASE_URL (explicit)  >  PROVIDERS[LLM_PROVIDER]["base_url"]
  model    : LLM_MODEL (explicit)     >  LLM_MODEL_Q6 / LLM_MODEL_Q8 (per LLM_QUANT)
                                      >  DEFAULT_MODELS[provider][quant]

The DEFAULT_MODELS values are PLACEHOLDERS (the exact Qwen version is not decided yet):
copy the exact id from GET {base}/models (shown on the /schema page) into LLM_MODEL_Q6 /
LLM_MODEL_Q8 or LLM_MODEL.
"""
from __future__ import annotations

PROVIDERS = {
    # LM Studio: `lms server start --port 1234`; OpenAI-compatible /v1/models, /v1/chat/completions,
    # /v1/embeddings. No real API key needed.
    "lmstudio": {"base_url": "http://localhost:1234/v1", "llmop_backend_url": "http://127.0.0.1:1234"},
    # Ollama: native API on :11434, OpenAI-compatible under /v1.
    "ollama": {"base_url": "http://localhost:11434/v1", "llmop_backend_url": "http://127.0.0.1:11434"},
}
DEFAULT_PROVIDER = "lmstudio"
QUANTS = ("q6", "q8")
DEFAULT_QUANT = "q6"

# PLACEHOLDERS - confirm against GET {base}/models on the user's machine.
DEFAULT_MODELS = {
    # LM Studio exposes one id per model; which quant runs is whichever GGUF is loaded,
    # so both quants map to the same id unless the user loads them under different ids.
    "lmstudio": {"q6": "qwen/qwen3-8b", "q8": "qwen/qwen3-8b"},
    # Official Ollama library tags are lowercase (`qwen3:8b-q8_0`). A Q6_K tag may not exist
    # in the library; then pull a GGUF from Hugging Face, e.g.
    #   ollama pull hf.co/<user>/<Qwen3-8B-GGUF repo>:Q6_K
    # and put that exact name in LLM_MODEL_Q6.
    "ollama": {"q6": "qwen3:8b-q6_K", "q8": "qwen3:8b-q8_0"},
}


def _norm(value, allowed, default):
    v = (value or "").strip().lower()
    return v if v in allowed else default


def provider_of(config) -> str:
    return _norm(config.get("LLM_PROVIDER"), PROVIDERS, DEFAULT_PROVIDER)


def quant_of(config) -> str:
    return _norm(config.get("LLM_QUANT"), QUANTS, DEFAULT_QUANT)


def _explicit(config, key) -> bool:
    """True when `key` was set by the user (env, or create_app overrides).

    app.config.Config records the import-time auto value in `_<key>_AUTO`; a value still
    equal to it (and not flagged as coming from the environment) is not explicit.
    """
    value = config.get(key)
    if not value:
        return False
    if config.get(f"{key}_FROM_ENV"):
        return True
    return value != config.get(f"_{key}_AUTO")


def resolve(config) -> dict:
    """Return {"provider", "quant", "base_url", "model", "base_url_source", "model_source"}."""
    provider, quant = provider_of(config), quant_of(config)
    if _explicit(config, "LLM_BASE_URL"):
        base, base_src = config.get("LLM_BASE_URL"), "LLM_BASE_URL"
    else:
        base, base_src = PROVIDERS[provider]["base_url"], f"preset:{provider}"
    qkey = f"LLM_MODEL_{quant.upper()}"
    if _explicit(config, "LLM_MODEL"):
        model, model_src = config.get("LLM_MODEL"), "LLM_MODEL"
    elif config.get(qkey):
        model, model_src = config.get(qkey), qkey
    else:
        model, model_src = DEFAULT_MODELS[provider][quant], f"placeholder:{provider}/{quant}"
    return {"provider": provider, "quant": quant, "base_url": base.rstrip("/"), "model": model,
            "base_url_source": base_src, "model_source": model_src}


def effective_config(config) -> dict:
    """A plain dict copy of `config` with LLM_BASE_URL / LLM_MODEL resolved."""
    out = dict(config)
    r = resolve(config)
    out["LLM_BASE_URL"], out["LLM_MODEL"] = r["base_url"], r["model"]
    out["LLM_PROVIDER"], out["LLM_QUANT"] = r["provider"], r["quant"]
    return out


def llmop_init_command(config) -> str:
    """The `llmop init` line that makes an LLMOP gateway use the same backend + model."""
    r = resolve(config)
    url = PROVIDERS[r["provider"]]["llmop_backend_url"]
    if r["base_url_source"] == "LLM_BASE_URL":
        url = r["base_url"][:-3] if r["base_url"].endswith("/v1") else r["base_url"]
    return f"llmop init --backend-type {r['provider']} --backend-url {url} --model {r['model']}"
