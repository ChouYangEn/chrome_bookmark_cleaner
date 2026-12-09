from typing import Protocol


class LLMError(RuntimeError):
    pass


class LLMConnectionError(LLMError):
    """The LLM server could not be reached at all (job runner aborts early on these)."""


class LLMClient(Protocol):
    def complete(self, prompt: str, *, system: str | None = None,
                 temperature: float = 0.0, max_tokens: int = 512) -> str: ...

    def embed(self, texts: list[str]) -> list[list[float]] | None: ...


class FakeLLMClient:
    """Deterministic backend for tests: echoes the first option listed after 'OPTIONS:'."""

    def complete(self, prompt, *, system=None, temperature=0.0, max_tokens=512):
        for line in prompt.splitlines():
            s = line.strip()
            if s.startswith("- "):
                return '{"value": "%s", "confidence": 0.5}' % s[2:].split("：")[0].split(":")[0].strip()
        return '{"value": null}'

    def embed(self, texts):
        return None
