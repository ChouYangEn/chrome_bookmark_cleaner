from .base import FakeLLMClient, LLMClient, LLMError


def get_llm_client(config) -> LLMClient:
    backend = (config.get("LLM_BACKEND") or "openai_compat").lower()
    if backend == "fake":
        return FakeLLMClient()
    if backend == "llmop":
        from .llmop_adapter import LLMOPClient
        return LLMOPClient(config)
    from .openai_compat import OpenAICompatClient
    return OpenAICompatClient(config)


__all__ = ["get_llm_client", "LLMClient", "LLMError", "FakeLLMClient"]
