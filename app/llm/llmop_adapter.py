"""Backend for the user's LLMOP package (LocalLLMOutsiderProvider, ``llmop``).

LLMOP is a small gateway (``llmop serve``) that sits in front of a local LLM server
(Ollama / LM Studio / vLLM / llama.cpp) and exposes an OpenAI-compatible API with API
keys, per-key limits and a queue. A client program talks to it in one of two ways
(see the LLMOP docs: README "給別的程式用（SDK）", docs/SDK.md, docs/INTEGRATION_GUIDE.md 2.1):

``http`` mode (default; no extra Python package needed)
    Plain OpenAI-compatible HTTP via ``requests``. On the machine running
    ``llmop serve`` the local endpoint is ``http://127.0.0.1:8781/v1`` and needs no key
    when ``server.local_keyless: true`` (the default). Through a tunnel use
    ``<API link>/v1`` plus an ``sk-llop-...`` key.

``sdk`` mode (set ``LLMOP_PROFILE``)
    Uses ``llmop.sdk.Client.from_profile(<name>)``. The API link, key and (for
    encrypted keys) signing key / pinned decryptor live in the user's LLMOP profile
    (``$LLMOP_HOME/client/<name>/``), never in this project. Required for end-to-end
    encrypted keys. The package is imported lazily, so the app runs without it.

Config keys (all optional, see app/config.py and docs/LLM_SETUP.md):
    LLMOP_MODE      auto | http | sdk   (auto = sdk if LLMOP_PROFILE is set, else http)
    LLMOP_BASE_URL  http mode base URL, default http://127.0.0.1:8781/v1
    LLMOP_API_KEY   http mode key (sk-llop-...); empty = keyless local endpoint
    LLMOP_MODEL     model name sent; falls back to LLM_MODEL. Ignored by a gateway
                    configured with a single ``model:``.
    LLMOP_PROFILE   sdk mode profile name (made with ``llmop client add-plain`` / ``add``)
    LLMOP_HOME      sdk mode profile directory (default: the package's $LLMOP_HOME / ~/.llmop)
    LLMOP_TIMEOUT   seconds per request, falls back to LLM_TIMEOUT
    LLMOP_EMBED     1/0 - try /v1/embeddings (default 1; returns None when unsupported)
    LLMOP_EMPTY_RETRIES  retries with a bigger max_tokens when a thinking model returns
                    empty content with finish_reason=length (default 1)
"""
from __future__ import annotations

import threading

import requests

from .base import LLMConnectionError, LLMError

DEFAULT_LOCAL_URL = "http://127.0.0.1:8781/v1"
INSTALL_HINT = (
    "LLMOP 的 SDK 模式需要安裝 llmop 套件（不在 PyPI 上）："
    'pip install "localllm-outsider-provider[sdk] @ https://github.com/ChouYangEn/'
    'LocalLLMOutsiderProvider/releases/download/v0.4.0a4/localllm_outsider_provider-0.4.0a4-py3-none-any.whl"'
    "，或從本機原始碼 pip install \"<路徑>/localllmoutsiderprovider[sdk]\"。"
    "若只用明文本機端點，可不設 LLMOP_PROFILE，改用 http 模式（LLMOP_BASE_URL）。"
)
# Bigger max_tokens ceiling used when retrying an empty reply from a thinking model.
_RETRY_CAP = 8192


def _truthy(v, default=True):
    if v is None or v == "":
        return default
    return str(v).strip().lower() not in ("0", "false", "no", "off")


def _import_sdk():
    try:
        import llmop.sdk as sdk  # noqa: WPS433 (lazy on purpose)
    except ImportError as e:
        raise LLMError(f"{INSTALL_HINT}（ImportError: {e}）") from e
    return sdk


class LLMOPClient:
    """LLMClient implementation backed by an LLMOP gateway."""

    def __init__(self, config):
        get = config.get
        self.profile = (get("LLMOP_PROFILE") or "").strip()
        mode = (get("LLMOP_MODE") or "auto").strip().lower()
        if mode not in ("auto", "http", "sdk"):
            raise LLMError(f"LLMOP_MODE 只能是 auto / http / sdk，收到：{mode!r}")
        if mode == "auto":
            mode = "sdk" if self.profile else "http"
        if mode == "sdk" and not self.profile:
            raise LLMError("LLMOP_MODE=sdk 需要設定 LLMOP_PROFILE（llmop client add-plain / add 建立的設定檔名稱）")
        self.mode = mode
        self.base_url = (get("LLMOP_BASE_URL") or DEFAULT_LOCAL_URL).rstrip("/")
        self.api_key = get("LLMOP_API_KEY") or ""
        self.model = get("LLMOP_MODEL") or get("LLM_MODEL") or ""
        self.home = get("LLMOP_HOME") or None
        self.timeout = float(get("LLMOP_TIMEOUT") or get("LLM_TIMEOUT") or 120)
        self.embed_enabled = _truthy(get("LLMOP_EMBED"), True)
        self.empty_retries = int(get("LLMOP_EMPTY_RETRIES") if get("LLMOP_EMPTY_RETRIES") not in (None, "") else 1)
        self._embed_supported = True
        self._local = threading.local()  # llmop.sdk.Client is not safe to share across threads
        if self.mode == "sdk":
            self._sdk = _import_sdk()  # fail fast with the install hint

    # ------------------------------------------------------------------ public API
    def complete(self, prompt, *, system=None, temperature=0.0, max_tokens=512):
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        tokens = int(max_tokens)
        for attempt in range(self.empty_retries + 1):
            data = self._chat(messages, temperature, tokens)
            content, finish = self._extract(data)
            if content.strip() or finish != "length" or attempt == self.empty_retries:
                return content
            if tokens >= _RETRY_CAP:
                return content
            # Thinking model spent the whole budget "thinking": retry with more room.
            tokens = min(tokens * 4, _RETRY_CAP)
        return ""  # pragma: no cover

    def embed(self, texts):
        if not texts or not self.embed_enabled or not self._embed_supported:
            return None
        if self.mode == "sdk":
            client = self._sdk_client()
            if client.transport != "plain":
                return None  # the encrypted relay has no embeddings endpoint
            base, key = client.profile.api_link.rstrip("/") + "/v1", client.profile.api_key
        else:
            base, key = self.base_url, self.api_key
        payload = {"input": list(texts)}
        if self.model:
            payload["model"] = self.model
        try:
            r = self._post(base, key, "/embeddings", payload)
        except LLMError:
            return None
        if r.status_code >= 400:
            if r.status_code in (404, 405, 501):
                code = self._err_code(r)
                if code != "model_not_found":
                    self._embed_supported = False
            return None
        try:
            data = sorted(r.json()["data"], key=lambda d: d.get("index", 0))
            vecs = [d["embedding"] for d in data]
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        return vecs if len(vecs) == len(texts) else None

    def list_models(self):
        """Models the gateway offers for this key: list of {"id", ...} dicts."""
        if self.mode == "sdk":
            client = self._sdk_client()
            try:
                entries = client.models()
            except self._sdk.SdkError as e:
                raise self._sdk_error(e) from e
            return [{"id": m.id, "owned_by": getattr(m, "owned_by", ""),
                     "context_length": getattr(m, "context_length", None)} for m in entries]
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            r = requests.get(f"{self.base_url}/models", headers=headers, timeout=min(self.timeout, 15))
        except requests.exceptions.ConnectionError as e:
            raise LLMConnectionError(f"無法連線到 LLMOP {self.base_url}: {e}") from e
        except requests.exceptions.RequestException as e:
            raise LLMError(f"LLMOP 請求失敗: {e}") from e
        if r.status_code >= 400:
            raise self._http_error(r)
        try:
            data = r.json().get("data") or []
        except (ValueError, AttributeError) as e:
            raise LLMError(f"無法解析模型清單: {(r.text or '')[:300]}") from e
        return [m for m in data if isinstance(m, dict) and m.get("id")]

    # ------------------------------------------------------------------ internals
    def _chat(self, messages, temperature, max_tokens):
        body = {"messages": messages, "temperature": temperature}
        if self.mode == "sdk":
            return self._chat_sdk(body, max_tokens)
        payload = dict(body, max_tokens=max_tokens, stream=False)
        payload["model"] = self.model or "default"
        r = self._post(self.base_url, self.api_key, "/chat/completions", payload)
        if r.status_code >= 400:
            raise self._http_error(r)
        try:
            return r.json()
        except ValueError as e:
            raise LLMError(f"無法解析 LLMOP 回應: {(r.text or '')[:300]}") from e

    def _sdk_client(self):
        client = getattr(self._local, "client", None)
        if client is None:
            try:
                client = self._sdk.Client.from_profile(self.profile, home=self.home)
            except self._sdk.SdkError as e:
                raise self._sdk_error(e) from e
            self._local.client = client
        return client

    def _chat_sdk(self, body, max_tokens):
        client = self._sdk_client()
        try:
            return client.chat(body, model=self.model or None, max_tokens=max_tokens,
                               deadline=self.timeout)
        except self._sdk.SdkError as e:
            raise self._sdk_error(e) from e

    def _sdk_error(self, e):
        kind = getattr(e, "kind_hint", "unknown")
        code = getattr(e, "code", "")
        msg = getattr(e, "message", "") or str(e)
        retry = getattr(e, "retry_after", None)
        text = f"LLMOP 錯誤（{kind}/{code}）：{msg}"
        if retry:
            text += f"（約 {retry:.0f} 秒後可重試）"
        if kind == "link_changed":
            text += "。請執行 llmop client set-link --profile %s <新連結>" % self.profile
        if code == "profile_not_found":
            text += "。請先用 llmop client add-plain / add 建立設定檔，或檢查 LLMOP_PROFILE / LLMOP_HOME"
        if kind == "offline":
            return LLMConnectionError(text)
        return LLMError(text)

    def _post(self, base, key, path, payload):
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        url = f"{base}{path}"
        try:
            return requests.post(url, json=payload, headers=headers, timeout=self.timeout)
        except requests.exceptions.ConnectionError as e:
            raise LLMConnectionError(
                f"無法連線到 LLMOP {base}（請確認 llmop serve 已啟動，並檢查 LLMOP_BASE_URL）: {e}") from e
        except requests.exceptions.Timeout as e:
            raise LLMError(f"LLMOP 請求逾時（{self.timeout:.0f} 秒）: {url}") from e
        except requests.exceptions.RequestException as e:
            raise LLMError(f"LLMOP 請求失敗: {e}") from e

    @staticmethod
    def _err_code(r):
        try:
            err = r.json().get("error")
            return err.get("code") if isinstance(err, dict) else None
        except (ValueError, AttributeError):
            return None

    def _http_error(self, r):
        status = r.status_code
        code, detail = None, (r.text or "")[:300]
        try:
            err = r.json().get("error")
            if isinstance(err, dict):
                code, detail = err.get("code"), err.get("message") or detail
        except (ValueError, AttributeError):
            pass
        if status == 404 and code is None:
            return LLMError("LLMOP 回 404（不是 JSON）：API 連結可能已更換，或 LLMOP_BASE_URL 少了 /v1")
        if status in (401, 403):
            if code == "encryption_required":
                return LLMError("這把 LLMOP key 只能走加密：請改用 SDK 模式（設定 LLMOP_PROFILE）")
            return LLMError(f"LLMOP 驗證失敗（HTTP {status} {code or ''}），請檢查 LLMOP_API_KEY: {detail}")
        if status == 429:
            retry = r.headers.get("Retry-After")
            hint = f"，約 {retry} 秒後恢復" if retry else ""
            return LLMError(f"LLMOP 額度或頻率限制（{code or 'rate_limited'}{hint}）: {detail}")
        if status in (502, 530) and code is None:
            return LLMConnectionError(f"LLMOP 閘道或通道沒有回應（HTTP {status}）: {detail}")
        if status == 524:
            return LLMError("回答太久被 Cloudflare 在約 100 秒切斷（524）：請縮短 max_tokens 或改走加密")
        return LLMError(f"LLMOP 回傳錯誤 HTTP {status} {code or ''}: {detail}")

    @staticmethod
    def _extract(data):
        try:
            choice = data["choices"][0]
            content = (choice.get("message") or {}).get("content") or ""
            return content, choice.get("finish_reason")
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError(f"無法解析 LLMOP 回應: {str(data)[:300]}") from e
