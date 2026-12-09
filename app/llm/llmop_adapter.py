"""``llmop_profile`` source: the user's LLMOP package (LocalLLMOutsiderProvider) via its SDK.

Only the profile NAME is stored in this project; the API link, key and (for encrypted
profiles) signing key / pinned decryptor live in ``$LLMOP_HOME/client/<name>/``
(INTEGRATION_GUIDE 2.1). Per guide 2.7 we do not hold a long-lived ``Client``: one is created
per job / request (this object's lifetime) with ``Client.from_profile`` and, on
``link_changed``, dropped and re-created once before giving up (another program may have run
``llmop client set-link``). The package is imported lazily so the app runs without it.
"""
from __future__ import annotations

import time

import requests

from . import errors
from .base import BaseSourceClient, LLMError, parse_chat_reply
from .sources import normalize

INSTALL_HINT = (
    "需要安裝 llmop 套件（不在 PyPI 上）："
    'pip install "localllm-outsider-provider[sdk] @ https://github.com/ChouYangEn/'
    'LocalLLMOutsiderProvider/releases/download/v0.4.0a4/localllm_outsider_provider-0.4.0a4-py3-none-any.whl"'
    "，或從本機原始碼 pip install \"<路徑>/localllmoutsiderprovider[sdk]\"。"
    "裝好後重新啟動本程式。不想裝的話，可以改用「LLMOP 閘道（明文 HTTP）」來源。"
)


def import_sdk():
    try:
        import llmop.sdk as sdk  # noqa: WPS433 (lazy on purpose)
    except ImportError as e:
        raise LLMError(f"{INSTALL_HINT}（ImportError: {e}）", kind_hint="bad_request",
                       code="sdk_not_installed") from e
    return sdk


def sdk_available() -> bool:
    try:
        import llmop.sdk  # noqa: F401
    except ImportError:
        return False
    return True


def list_profiles(home: str | None = None) -> list[dict]:
    """[{name, transport, api_link_host, status}] for the profile dropdown (never keys)."""
    sdk = import_sdk()
    out = []
    try:
        names = sdk.list_profiles(home=home or None)
    except sdk.SdkError as e:
        raise errors.from_sdk(e) from e
    for name in names:
        info = {"name": name, "transport": "", "api_link_host": "", "status": ""}
        try:
            c = sdk.Client.from_profile(name, home=home or None)
            try:
                info["transport"] = c.transport
                p = c.profile
                info["status"] = getattr(p, "status", "") or ""
                from urllib.parse import urlparse
                info["api_link_host"] = urlparse(getattr(p, "api_link", "") or "").hostname or ""
                info["local"] = info["api_link_host"] in ("127.0.0.1", "localhost", "::1")
            finally:
                c.close()
        except Exception as e:  # noqa: BLE001 - show the profile anyway
            info["error"] = str(e)[:200]
        out.append(info)
    return out


def set_link(profile: str, url: str, home: str | None = None) -> bool:
    """llmop.sdk.set_link + a /health probe. Returns link_ok."""
    sdk = import_sdk()
    try:
        sdk.set_link(url, profile=profile, home=home or None)
        c = sdk.Client.from_profile(profile, home=home or None)
        try:
            return bool(c.link_ok())
        finally:
            c.close()
    except sdk.SdkError as e:
        raise errors.from_sdk(e, profile=profile) from e


class LLMOPProfileClient(BaseSourceClient):
    def __init__(self, source: dict, *, call_logger=None, tokens_per_second=None):
        self.source = normalize(source)
        self.profile_name = self.source.get("profile") or ""
        self.home = self.source.get("llmop_home") or None
        self.call_logger = call_logger
        if tokens_per_second:
            self.tokens_per_second = float(tokens_per_second)
        if not self.profile_name:
            raise LLMError("LLMOP 設定檔來源沒有選設定檔名稱，請到 LLM 設定選擇", kind_hint="bad_request",
                           code="profile_not_found")
        self._sdk = import_sdk()  # fail fast with the install hint
        self._client = None
        self._embed_supported = True

    # ------------------------------------------------------------------ sdk client
    def sdk_client(self):
        if self._client is None:
            try:
                self._client = self._sdk.Client.from_profile(self.profile_name, home=self.home)
            except self._sdk.SdkError as e:
                raise self._err(e) from e
        return self._client

    def drop_client(self):
        c, self._client = self._client, None
        if c is not None:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass

    def close(self):
        self.drop_client()

    @property
    def transport_hint(self):
        try:
            return self.sdk_client().transport
        except LLMError:
            return None

    def is_plain_via_tunnel(self) -> bool:
        try:
            c = self.sdk_client()
        except LLMError:
            return False
        from .sources import is_local_url
        return c.transport == "plain" and not is_local_url(getattr(c.profile, "api_link", "") or "")

    @property
    def timeout(self) -> float:
        from .sources import effective_timeout
        return effective_timeout(self.source, self.transport_hint, plain_tunnel=self.is_plain_via_tunnel())

    def _err(self, e):
        return errors.from_sdk(e, profile=self.profile_name)

    def _call(self, fn):
        """Run fn(client); on link_changed drop the Client, re-read the profile, try once more."""
        try:
            return fn(self.sdk_client())
        except self._sdk.SdkError as e:
            if getattr(e, "kind_hint", "") != "link_changed":
                raise self._err(e) from e
        self.drop_client()
        try:
            return fn(self.sdk_client())
        except self._sdk.SdkError as e:
            raise self._err(e) from e

    # ------------------------------------------------------------------ BaseSourceClient
    def _chat_once(self, messages, temperature, max_tokens):
        body = {"messages": messages, "temperature": temperature}
        model = self.model or None
        t0 = time.monotonic()
        data = self._call(lambda c: c.chat(body, model=model, max_tokens=int(max_tokens),
                                           deadline=self.timeout))
        return parse_chat_reply(data, time.monotonic() - t0)

    def list_models(self):
        entries = self._call(lambda c: c.models())
        return [{"id": m.id, "owned_by": getattr(m, "owned_by", ""),
                 "context_length": getattr(m, "context_length", None)} for m in entries]

    def me(self):
        return self._call(lambda c: c.me())

    def link_ok(self) -> bool:
        return bool(self.sdk_client().link_ok())

    def embed(self, texts):
        """Plain profiles: POST <api_link>/v1/embeddings. Encrypted (e2e) has no embeddings."""
        if not texts or not self._embed_supported:
            return None
        try:
            c = self.sdk_client()
        except LLMError:
            return None
        if c.transport != "plain":
            return None
        base = (c.profile.api_link or "").rstrip("/") + "/v1"
        payload = {"input": list(texts)}
        if self.model:
            payload["model"] = self.model
        try:
            r = requests.post(f"{base}/embeddings", json=payload, timeout=self.timeout,
                              headers={"Authorization": f"Bearer {c.profile.api_key}",
                                       "Content-Type": "application/json"})
        except requests.exceptions.RequestException:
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
