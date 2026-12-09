from . import presets
from .base import FakeLLMClient, LLMCallError, LLMClient, LLMConnectionError, LLMError


class FakeSourceClient(FakeLLMClient):
    """FakeLLMClient that also knows its source (type "fake")."""

    def __init__(self, source=None, **_):
        self.source = source or {"name": "fake", "type": "fake"}

    @property
    def name(self):
        return self.source.get("name", "fake")


def get_llm_client(source_or_config, **kw) -> LLMClient:
    """Build a client.

    * a source dict (has "type"; see app/llm/sources.py) -> the client for that type;
      ``kw`` may carry ``call_logger`` / ``tokens_per_second``.
    * a legacy config mapping (LLM_BACKEND, LLM_*, LLMOP_*) -> converted with
      ``sources.from_legacy_config`` (LLM_BACKEND=fake keeps the deterministic stub).
    """
    from .sources import from_legacy_config
    src = source_or_config
    if not (hasattr(src, "get") and src.get("type")):
        src = from_legacy_config(src)
    t = src.get("type")
    if t == "fake":
        return FakeSourceClient(src)
    if t == "llmop_profile":
        from .llmop_adapter import LLMOPProfileClient
        return LLMOPProfileClient(src, **kw)
    from .openai_compat import OpenAICompatClient
    return OpenAICompatClient(src, **kw)


__all__ = ["get_llm_client", "LLMClient", "LLMError", "LLMCallError", "LLMConnectionError",
           "FakeLLMClient", "presets"]
