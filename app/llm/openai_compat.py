"""OpenAI-compatible HTTP backend (Ollama / LM Studio / llama.cpp server / OpenAI)."""
import requests

from .base import LLMConnectionError, LLMError


class OpenAICompatClient:
    def __init__(self, config):
        self.base_url = (config.get("LLM_BASE_URL") or "http://localhost:11434/v1").rstrip("/")
        self.model = config.get("LLM_MODEL") or ""
        self.api_key = config.get("LLM_API_KEY") or ""
        self.timeout = float(config.get("LLM_TIMEOUT") or 120)
        self.embed_model = config.get("LLM_EMBED_MODEL") or self.model
        self._embed_supported = True

    def _headers(self):
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def _post(self, path, payload):
        url = f"{self.base_url}{path}"
        try:
            r = requests.post(url, json=payload, headers=self._headers(), timeout=self.timeout)
        except requests.exceptions.ConnectionError as e:
            raise LLMConnectionError(
                f"無法連線到 LLM 伺服器 {self.base_url}（請確認 Ollama / LM Studio 已啟動，"
                f"並檢查 LLM_BASE_URL）: {e}") from e
        except requests.exceptions.Timeout as e:
            raise LLMError(f"LLM 請求逾時（{self.timeout:.0f} 秒）: {url}") from e
        except requests.exceptions.RequestException as e:
            raise LLMError(f"LLM 請求失敗: {e}") from e
        return r

    @staticmethod
    def _err_detail(r):
        try:
            data = r.json()
            err = data.get("error")
            if isinstance(err, dict):
                return err.get("message") or str(err)
            return str(err or data)[:300]
        except ValueError:
            return (r.text or "")[:300]

    def complete(self, prompt, *, system=None, temperature=0.0, max_tokens=512):
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        payload = {"model": self.model, "messages": messages,
                   "temperature": temperature, "max_tokens": max_tokens, "stream": False}
        r = self._post("/chat/completions", payload)
        if r.status_code == 401 or r.status_code == 403:
            raise LLMError(f"LLM 驗證失敗（HTTP {r.status_code}），請檢查 LLM_API_KEY: {self._err_detail(r)}")
        if r.status_code == 404:
            raise LLMError(f"找不到端點或模型（HTTP 404）。請確認 LLM_BASE_URL 是否包含 /v1，"
                           f"以及模型「{self.model}」是否存在: {self._err_detail(r)}")
        if r.status_code >= 400:
            raise LLMError(f"LLM 回傳錯誤 HTTP {r.status_code}: {self._err_detail(r)}")
        try:
            data = r.json()
            msg = data["choices"][0]["message"]
            content = msg.get("content")
            if not content and msg.get("reasoning_content"):
                content = msg["reasoning_content"]
            return content or ""
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise LLMError(f"無法解析 LLM 回應: {(r.text or '')[:300]}") from e

    def embed(self, texts):
        if not self._embed_supported or not texts:
            return None
        try:
            r = self._post("/embeddings", {"model": self.embed_model, "input": list(texts)})
        except LLMError:
            return None
        if r.status_code in (404, 405, 501) or r.status_code >= 400:
            if r.status_code in (404, 405, 501):
                self._embed_supported = False
            return None
        try:
            data = r.json()["data"]
            data = sorted(data, key=lambda d: d.get("index", 0))
            vecs = [d["embedding"] for d in data]
        except (ValueError, KeyError, TypeError):
            return None
        if len(vecs) != len(texts):
            return None
        return vecs

    def list_models(self):
        """GET {base}/models -> list of {"id", ...} dicts (raises LLMError on failure)."""
        url = f"{self.base_url}/models"
        try:
            r = requests.get(url, headers=self._headers(), timeout=min(self.timeout, 15))
        except requests.exceptions.ConnectionError as e:
            raise LLMConnectionError(f"無法連線到 LLM 伺服器 {self.base_url}: {e}") from e
        except requests.exceptions.RequestException as e:
            raise LLMError(f"LLM 請求失敗: {e}") from e
        if r.status_code >= 400:
            raise LLMError(f"列出模型失敗 HTTP {r.status_code}: {self._err_detail(r)}")
        try:
            data = r.json().get("data") or []
        except (ValueError, AttributeError) as e:
            raise LLMError(f"無法解析模型清單: {(r.text or '')[:300]}") from e
        return [m for m in data if isinstance(m, dict) and m.get("id")]
