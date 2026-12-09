"""LLM client interface, error types and the shared "thinking model" call logic.

Error model (docs/LLM_SETUP.md, LLMOP INTEGRATION_GUIDE 2.5): every failure is an
``LLMError`` carrying ``kind_hint`` (one of KIND_HINTS), ``code``, ``status``,
``retry_after`` and, for timeouts, ``timeout_cause`` (relay_cut / our_timeout /
backend_timeout). ``LLMConnectionError`` (kind ``offline``) is kept as a subclass so code
that only distinguishes "unreachable" keeps working.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Callable, Protocol

KIND_HINTS = ("auth", "rate", "quota", "timeout", "offline", "server", "link_changed",
              "trust", "bad_request", "unknown")

# Thinking models (guide 2.2): never a small max_tokens; retry an empty reply with more room.
DEFAULT_MAX_TOKENS = 8192
LADDER = (8192, 16384, 32768)
MAX_EMPTY_RETRIES = 2
RELAY_LIMIT_SECONDS = 95          # plain requests through Cloudflare are cut at ~100 s
DEFAULT_TOKENS_PER_SECOND = 35.0  # until we have measured the source


class LLMError(RuntimeError):
    """Base LLM error. ``kind_hint`` decides what the job runner does (see job_runner)."""

    default_kind = "unknown"

    def __init__(self, message: str = "", *, kind_hint: str | None = None, code: str | None = None,
                 status: int | None = None, retry_after: float | None = None,
                 timeout_cause: str | None = None):
        super().__init__(message)
        self.message = message
        kind = kind_hint or self.default_kind
        self.kind_hint = kind if kind in KIND_HINTS else "unknown"
        self.code = code or ""
        self.status = status
        self.retry_after = retry_after
        self.timeout_cause = timeout_cause

    def to_dict(self) -> dict:
        return {"kind_hint": self.kind_hint, "code": self.code, "status": self.status,
                "retry_after": self.retry_after, "timeout_cause": self.timeout_cause,
                "message": self.message}


class LLMConnectionError(LLMError):
    """The LLM server could not be reached at all (kind ``offline``)."""

    default_kind = "offline"


# Structured alias: new code may catch / raise LLMCallError; it *is* LLMError.
LLMCallError = LLMError


def make_error(message, *, kind_hint="unknown", **kw) -> LLMError:
    """Build the right class for a kind (offline -> LLMConnectionError)."""
    cls = LLMConnectionError if kind_hint == "offline" else LLMError
    return cls(message, kind_hint=kind_hint, **kw)


class LLMClient(Protocol):
    def complete(self, prompt: str, *, system: str | None = None,
                 temperature: float | None = None, max_tokens: int | None = None) -> str: ...

    def embed(self, texts: list[str]) -> list[list[float]] | None: ...


class FakeLLMClient:
    """Deterministic backend for tests: echoes the first option listed after 'OPTIONS:'."""

    model = "fake"

    def complete(self, prompt, *, system=None, temperature=None, max_tokens=None):
        for line in prompt.splitlines():
            s = line.strip()
            if s.startswith("- "):
                return '{"value": "%s", "confidence": 0.5}' % s[2:].split("：")[0].split(":")[0].strip()
        return '{"value": null}'

    def embed(self, texts):
        return None

    def list_models(self):
        return [{"id": "fake", "context_length": None}]

    def me(self):
        return None


# ---------------------------------------------------------------------- shared call logic
_THINK = re.compile(r"<think>.*?(</think>|$)", re.S | re.I)


def visible_text(content: str | None) -> str:
    """Content without <think>…</think> blocks (an unclosed block counts as thinking)."""
    return _THINK.sub("", content or "").strip()


@dataclass
class ChatResult:
    content: str
    finish_reason: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    seconds: float


class BaseSourceClient:
    """Common complete() for every real source type.

    Subclasses implement ``_chat_once(messages, temperature, max_tokens) -> ChatResult``
    (raising LLMError subclasses) and set ``self.source`` (the source dict).
    Hooks: ``self.call_logger(record)`` gets one dict per chat attempt (no content, no keys);
    ``self.on_retry(attempt, max_tokens)`` is called before an empty-reply retry.
    """

    source: dict
    call_logger: Callable[[dict], None] | None = None
    on_retry: Callable[[int, int], None] | None = None
    tokens_per_second: float = DEFAULT_TOKENS_PER_SECOND

    # -- config helpers
    @property
    def name(self) -> str:
        return self.source.get("name") or "?"

    @property
    def model(self) -> str:
        from .sources import effective_model
        return effective_model(self.source)

    @property
    def max_tokens(self) -> int:
        try:
            return max(1, int(self.source.get("max_tokens") or DEFAULT_MAX_TOKENS))
        except (TypeError, ValueError):
            return DEFAULT_MAX_TOKENS

    @property
    def timeout(self) -> float:
        from .sources import effective_timeout
        return effective_timeout(self.source, plain_tunnel=self.is_plain_via_tunnel())

    def is_plain_via_tunnel(self) -> bool:
        from .sources import is_plain_via_tunnel
        return is_plain_via_tunnel(self.source, transport=getattr(self, "transport_hint", None))

    # -- public
    def complete(self, prompt, *, system=None, temperature=None, max_tokens=None):
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        if temperature is None:
            try:
                temperature = float(self.source.get("temperature") or 0.0)
            except (TypeError, ValueError):
                temperature = 0.0
        first = int(max_tokens) if max_tokens else self.max_tokens
        ladder = [first] + [x for x in LADDER if x > first][:MAX_EMPTY_RETRIES]
        plain_tunnel = self.is_plain_via_tunnel()
        last_tokens = None
        content = ""
        for attempt, tokens in enumerate(ladder):
            if attempt:
                if plain_tunnel:
                    est = tokens / max(self.tokens_per_second, 1.0)
                    if est > RELAY_LIMIT_SECONDS:
                        if content:
                            return content
                        raise LLMError(
                            f"模型這次沒有回出字（思考用完了 max_tokens={ladder[attempt - 1]}）。加大上限重試估計要 "
                            f"{est:.0f} 秒（{tokens} token ÷ {self.tokens_per_second:.0f} token/秒），超過明文經中繼站"
                            f"約 {RELAY_LIMIT_SECONDS} 秒的極限，所以沒有重試。請改用加密來源（LLMOP 加密設定檔），"
                            "或換一個不先思考的模型。", kind_hint="timeout", code="too_long_for_plain")
                if self.on_retry:
                    self.on_retry(attempt, tokens)
            result = self._timed_chat(messages, temperature, tokens)
            content = result.content or ""
            empty = not visible_text(content)
            if not empty and result.finish_reason != "length":
                return content
            if attempt and last_tokens is not None and result.completion_tokens is not None \
                    and result.completion_tokens <= last_tokens and empty:
                raise LLMError(
                    f"服務提供者限制了單次輸出：把上限加大到 {tokens} 之後，輸出 token 數沒有變多"
                    f"（{result.completion_tokens}），模型還是沒回出字。請聯絡服務提供者，或換不先思考的模型。",
                    kind_hint="bad_request", code="output_capped")
            last_tokens = result.completion_tokens
            if not empty and attempt == len(ladder) - 1:
                return content
        if visible_text(content):
            return content
        raise LLMError(f"模型一直沒有回出字（已把 max_tokens 加大到 {ladder[-1]} 重試 {len(ladder) - 1} 次）。"
                       "思考型模型可能需要更大的上限，或請換模型。", kind_hint="unknown", code="empty_reply")

    def _timed_chat(self, messages, temperature, tokens) -> ChatResult:
        t0 = time.monotonic()
        try:
            result = self._chat_once(messages, temperature, tokens)
        except LLMError as e:
            self._log(seconds=time.monotonic() - t0, ok=False, kind_hint=e.kind_hint, code=e.code)
            raise
        if result.completion_tokens and result.seconds > 0.05:
            measured = result.completion_tokens / result.seconds
            # rolling average (EMA) so one odd call does not swing the estimate
            self.tokens_per_second = 0.7 * self.tokens_per_second + 0.3 * measured \
                if getattr(self, "_measured", False) else measured
            self._measured = True
        self._log(seconds=result.seconds, ok=True, prompt_tokens=result.prompt_tokens,
                  completion_tokens=result.completion_tokens, finish_reason=result.finish_reason)
        return result

    def _log(self, **rec):
        if not self.call_logger:
            return
        try:
            self.call_logger({"source": self.name, **rec})
        except Exception:  # noqa: BLE001 - logging must never break a call
            pass

    def _chat_once(self, messages, temperature, max_tokens) -> ChatResult:  # pragma: no cover
        raise NotImplementedError

    def list_models(self) -> list[dict]:  # pragma: no cover
        raise NotImplementedError

    def me(self):
        """Account info (None when the source has no such endpoint)."""
        return None

    def embed(self, texts):
        return None


def parse_chat_reply(data, seconds: float) -> ChatResult:
    """OpenAI chat.completion dict -> ChatResult (raises LLMError when malformed)."""
    try:
        choice = data["choices"][0]
        msg = choice.get("message") or {}
        content = msg.get("content") or ""
        usage = data.get("usage") or {}
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise LLMError(f"無法解析模型回應：{str(data)[:300]}", kind_hint="server", code="bad_response") from e
    return ChatResult(content=content, finish_reason=choice.get("finish_reason"),
                      prompt_tokens=_int(usage.get("prompt_tokens")),
                      completion_tokens=_int(usage.get("completion_tokens")), seconds=seconds)


def _int(v):
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None
