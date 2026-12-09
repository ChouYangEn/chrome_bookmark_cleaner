from . import presets
from .base import FakeLLMClient, LLMClient, LLMError


def get_llm_client(config) -> LLMClient:
    backend = (config.get("LLM_BACKEND") or "openai_compat").lower()
    if backend == "fake":
        return FakeLLMClient()
    # Resolve LLM_PROVIDER / LLM_QUANT presets into LLM_BASE_URL / LLM_MODEL (explicit values win).
    cfg = presets.effective_config(config)
    if backend == "llmop":
        from .llmop_adapter import LLMOPClient
        return LLMOPClient(cfg)
    from .openai_compat import OpenAICompatClient
    return OpenAICompatClient(cfg)


__all__ = ["get_llm_client", "LLMClient", "LLMError", "FakeLLMClient", "presets"]
