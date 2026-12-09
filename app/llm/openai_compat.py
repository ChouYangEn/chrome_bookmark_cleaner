"""OpenAI-compatible HTTP client: ``local_openai`` (LM Studio / Ollama / llama.cpp) and
``llmop_http`` (plain /v1 of an LLMOP gateway, local 8781 or <API_LINK>/v1)."""
from __future__ import annotations

import time

import requests

from . import errors
from .base import BaseSourceClient, LLMError, parse_chat_reply
from .sources import from_legacy_config, normalize, resolve_api_key


class OpenAICompatClient(BaseSourceClient):
    def __init__(self, source: dict, *, call_logger=None, tokens_per_second=None):
        if "type" not in source:  # legacy env-style config mapping
            source = from_legacy_config(source)
        self.source = normalize(source)
        self.source_type = self.source.get("type") or "local_openai"
        self.base_url = (self.source.get("base_url") or "").rstrip("/")
        self.api_key = resolve_api_key(self.source)
        self.embed_model = self.model
        self.call_logger = call_logger
        if tokens_per_second:
            self.tokens_per_second = float(tokens_per_second)
        self._embed_supported = True

    # ------------------------------------------------------------------ http
    def _headers(self):
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def _request(self, method, path, payload=None, timeout=None):
        url = f"{self.base_url}{path}"
        timeout = self.timeout if timeout is None else timeout
        try:
            if method == "GET":
                return requests.get(url, headers=self._headers(), timeout=timeout)
            return requests.post(url, json=payload, headers=self._headers(), timeout=timeout)
        except requests.exceptions.RequestException as e:
            raise errors.from_requests_exc(e, source_type=self.source_type, url=self.base_url,
                                           timeout=timeout) from e

    def _check(self, r, path):
        if r.status_code >= 400:
            raise errors.from_http(r, source_type=self.source_type, url=f"{self.base_url}{path}")
        return r

    def _json(self, r):
        try:
            return r.json()
        except ValueError as e:
            if self.source_type == "llmop_http":
                # A 200 HTML page means the secret path / link is wrong.
                raise LLMError("伺服器回的不是 JSON：API 連結可能已更換，或網址少了 /v1",
                               kind_hint="link_changed", code="not_json") from e
            raise LLMError(f"伺服器回的不是 JSON：{(r.text or '')[:200]}", kind_hint="server",
                           code="bad_response") from e

    # ------------------------------------------------------------------ BaseSourceClient
    def _chat_once(self, messages, temperature, max_tokens):
        payload = {"messages": messages, "temperature": temperature,
                   "max_tokens": int(max_tokens), "stream": False}
        if self.model:
            payload["model"] = self.model
        elif self.source_type == "llmop_http":
            payload["model"] = "default"  # the gateway picks its configured model
        t0 = time.monotonic()
        r = self._check(self._request("POST", "/chat/completions", payload), "/chat/completions")
        return parse_chat_reply(self._json(r), time.monotonic() - t0)

    def list_models(self):
        """GET {base}/models -> list of {"id", "context_length"?, ...}."""
        r = self._check(self._request("GET", "/models", timeout=min(self.timeout, 15)), "/models")
        data = self._json(r)
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise LLMError(f"無法解析模型清單：{str(data)[:200]}", kind_hint="server", code="bad_response")
        out = []
        for m in items:
            if isinstance(m, dict) and m.get("id"):
                d = {"id": m["id"], "owned_by": m.get("owned_by", "")}
                ctx = m.get("context_length") or m.get("max_context_length") or m.get("loaded_context_length")
                d["context_length"] = ctx if isinstance(ctx, int) else None
                out.append(d)
        return out

    def me(self):
        """GET {base}/me (LLMOP gateways only). Raises LLMError (auth / encryption_required …)."""
        if self.source_type != "llmop_http":
            return None
        r = self._check(self._request("GET", "/me", timeout=min(self.timeout, 15)), "/me")
        return self._json(r)

    def embed(self, texts):
        if not self._embed_supported or not texts:
            return None
        payload = {"input": list(texts)}
        if self.embed_model:
            payload["model"] = self.embed_model
        try:
            r = self._request("POST", "/embeddings", payload)
        except LLMError:
            return None
        if r.status_code >= 400:
            if r.status_code in (404, 405, 501):
                self._embed_supported = False
            return None
        try:
            data = sorted(r.json()["data"], key=lambda d: d.get("index", 0))
            vecs = [d["embedding"] for d in data]
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        return vecs if len(vecs) == len(texts) else None
