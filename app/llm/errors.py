"""Classify LLM failures into kind_hint (LLMOP INTEGRATION_GUIDE 2.5) with honest messages.

Rule: the error code wins over the HTTP status (403 ``key_disabled`` is auth, 403
``encryption_required`` is bad_request and means the key is VALID).
"""
from __future__ import annotations

import requests

from .base import LLMError, make_error

# error.code -> kind_hint (guide 2.5 table; superset of llmop.sdk.errors._CODE_KIND)
CODE_KIND = {
    "invalid_api_key": "auth", "key_expired": "auth", "key_revoked": "auth",
    "key_disabled": "auth", "unauthorized": "auth", "account_disabled": "auth",
    "rate_limit_exceeded": "rate", "tokens_limit_exceeded": "rate", "queue_wait": "rate",
    "quota_exceeded": "quota", "insufficient_quota": "quota", "key_exhausted": "quota",
    "backend_timeout": "timeout", "timeout": "timeout",
    "worker_disconnected": "offline", "model_unavailable": "offline", "network_error": "offline",
    "backend_error": "server", "internal_error": "server", "queue_full": "server",
    "gateway_busy": "server", "bad_response": "server",
    "bad_signature": "trust", "fingerprint_mismatch": "trust", "not_pinned": "trust",
    "decrypt_failed": "trust", "untrusted_client": "trust", "unknown_key_id": "trust",
    "encryption_required": "bad_request", "model_not_found": "bad_request",
    "model_not_allowed": "bad_request", "context_length_exceeded": "bad_request",
    "stale_timestamp": "bad_request", "profile_not_found": "bad_request",
    "profile_incomplete": "bad_request", "invalid_request_error": "bad_request",
    "link_changed": "link_changed",
}

CODE_MESSAGES = {
    "key_expired": "API key 已過期，請聯絡服務提供者延長或發新的 key",
    "key_revoked": "API key 已被撤銷，請聯絡服務提供者發新的 key",
    "invalid_api_key": "API key 不對（打錯或已失效），請檢查 key",
    "key_disabled": "API key 被服務提供者暫停了，請聯絡服務提供者",
    "unauthorized": "key 不能用（過期／暫停／打錯）；可以用「測試連線」第 3 步查原因",
    "encryption_required": "這把 key 是有效的，但只能走加密：請改用「LLMOP 設定檔」來源（llmop client add 建立的加密設定檔）",
    "model_not_found": "伺服器上沒有這個模型（或這把 key 不能用它）。請按「從伺服器載入模型清單」選一個",
    "model_not_allowed": "這把 key 不能用這個模型，請改選清單裡的模型",
    "context_length_exceeded": "輸入超過模型目前載入的 context 長度",
    "stale_timestamp": "電腦時間不準（差超過 5 分鐘），請校正系統時間",
    "profile_not_found": "找不到 LLMOP 設定檔；請確認名稱，或程式是不是用同一個使用者執行（必要時設定 LLMOP_HOME）",
    "profile_incomplete": "LLMOP 設定檔還沒完成（例如加密設定檔還沒釘選解密端）；請照 llmop client add 的說明補完",
    "bad_signature": "簽章公鑰對不上，請服務提供者在管理頁替這把 key 換綁你的簽章公鑰（llmop client prepare 印出的 public_key）",
    "fingerprint_mismatch": "解密端指紋對不上：請先停下來，跟服務提供者核對指紋",
    "not_pinned": "加密設定檔還沒有釘選解密端：請用 llmop client pin --fingerprint <指紋> 釘選",
    "decrypt_failed": "解不開伺服器的回覆：請停下來，跟服務提供者核對指紋與金鑰",
    "worker_disconnected": "服務提供者那邊的解密端斷線了，請通知服務提供者",
    "model_unavailable": "服務提供者那邊沒有在線的解密端或模型，請通知服務提供者",
    "backend_error": "服務提供者那邊的模型出錯了（502），等一下可能就好",
    "queue_full": "服務那邊排隊已滿，等一下再試",
    "backend_timeout": "服務提供者那邊的模型沒有回應（太久沒有進展），請通知他",
    "internal_error": "服務那邊出錯（500），等一下再試；一直這樣請通知服務提供者",
}

KIND_ADVICE = {
    "auth": "key 不能用，請聯絡服務提供者",
    "rate": "額度暫時用完",
    "quota": "額度暫時用完",
    "offline": "連不上服務",
    "server": "服務那邊出錯",
    "link_changed": "API 連結已更換，請向服務提供者拿新連結，然後到 LLM 設定「更換 API 連結」",
    "trust": "加密的信任檢查沒過，已停下來（不會自動換來源）",
    "bad_request": "請求或設定有問題",
    "timeout": "回答太久",
    "unknown": "未知的錯誤",
}


def _retry_after(headers) -> float | None:
    try:
        v = (headers or {}).get("Retry-After")
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _parse_error_body(resp):
    """-> (is_json, code, message)."""
    try:
        data = resp.json()
    except ValueError:
        return False, "", (getattr(resp, "text", "") or "")[:300]
    if not isinstance(data, dict):
        return True, "", str(data)[:300]
    err = data.get("error")
    if isinstance(err, dict):
        code = err.get("code") or ""
        if not code and err.get("type") in CODE_KIND:
            code = err.get("type")
        return True, str(code), str(err.get("message") or "")[:300]
    if isinstance(err, str):
        return True, "", err[:300]
    return True, "", str(data)[:300]


def from_http(resp, *, source_type: str = "llmop_http", url: str = "") -> LLMError:
    """Classify an HTTP error response (status >= 400)."""
    status = resp.status_code
    is_json, code, detail = _parse_error_body(resp)
    low = (detail or "").lower()
    if not code and "context" in low and ("exceed" in low or "too long" in low or "length" in low):
        code = "context_length_exceeded"
    if not code and status == 404 and is_json and "model" in low:
        code = "model_not_found"
    retry = _retry_after(getattr(resp, "headers", {}))
    kw = {"code": code, "status": status, "retry_after": retry}
    kind = CODE_KIND.get(code)
    if kind is None:
        if status == 404 and not is_json:
            if source_type == "local_openai":
                return make_error(f"找不到端點（HTTP 404）：{url or '網址'} 可能少了 /v1，或伺服器不是 OpenAI 相容的",
                                  kind_hint="bad_request", code="endpoint_not_found", status=404)
            return make_error("API 連結已更換（秘密路徑回 404，不是 JSON）。請向服務提供者拿新連結，"
                              "到 LLM 設定更換連結（網址要以 /v1 結尾）", kind_hint="link_changed", **kw)
        if status == 524:
            return make_error("回答太久，被中繼站（Cloudflare）在約 100 秒切斷（HTTP 524）。調長逾時沒有用："
                              "請改用加密的來源，或縮短回答", kind_hint="timeout", timeout_cause="relay_cut", **kw)
        if status == 504:
            return make_error("服務提供者那邊的模型沒有回應（HTTP 504），請通知他", kind_hint="timeout",
                              timeout_cause="backend_timeout", **kw)
        if status == 530 or (status == 502 and not is_json):
            return make_error(f"連不上服務：通道或閘道沒有在跑（HTTP {status}），請通知服務提供者",
                              kind_hint="offline", **kw)
        if status == 401 or status == 403:
            kind = "auth"
        elif status == 429:
            kind = "rate"
        elif status >= 500:
            kind = "server"
        elif 400 <= status < 500:
            kind = "bad_request"
        else:
            kind = "unknown"
    if kind == "timeout" and code == "backend_timeout":
        kw["timeout_cause"] = "backend_timeout"
    text = CODE_MESSAGES.get(code) or KIND_ADVICE.get(kind, "")
    if kind in ("rate", "quota"):
        text = rate_message(retry)
    elif kind == "auth" and not code:
        text = "驗證失敗：API key 不對或不能用，請檢查 key"
    msg = f"{text}（HTTP {status}{' ' + code if code else ''}）"
    if detail and detail not in msg:
        msg += f"：{detail}"
    return make_error(msg, kind_hint=kind, **kw)


def rate_message(retry_after: float | None) -> str:
    if retry_after is None:
        return "額度暫時用完（伺服器沒說多久後恢復）"
    if retry_after < 90:
        return f"額度暫時用完，約 {retry_after:.0f} 秒後恢復"
    return f"額度暫時用完，約 {max(1, round(retry_after / 60))} 分鐘後恢復"


def from_requests_exc(exc, *, source_type: str, url: str, timeout: float) -> LLMError:
    """Classify a requests exception (no HTTP response)."""
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return make_error(offline_message(source_type, url) + f"（{exc.__class__.__name__}）",
                          kind_hint="offline", code="connect_timeout")
    if isinstance(exc, requests.exceptions.Timeout):
        return make_error(f"等了 {timeout:.0f} 秒還沒好（這是本程式的逾時設定，可以在 LLM 設定裡調長；"
                          "明文經中繼站最多約 100 秒）", kind_hint="timeout", code="client_timeout",
                          timeout_cause="our_timeout")
    if isinstance(exc, requests.exceptions.ConnectionError):
        return make_error(offline_message(source_type, url), kind_hint="offline", code="connection_refused")
    return make_error(f"請求失敗：{exc}", kind_hint="unknown", code="request_failed")


def offline_message(source_type: str, url: str) -> str:
    if source_type == "local_openai":
        return (f"連不到 {url}。請確認 LM Studio／Ollama 已啟動並開啟 Server，"
                "且埠號與畫面上顯示的一致")
    if source_type == "llmop_http":
        return f"連不上 LLMOP {url}。本機閘道請確認 llmop serve 已啟動；經通道的請通知服務提供者"
    return f"連不上服務 {url}，請通知服務提供者"


def from_sdk(e, *, profile: str = "") -> LLMError:
    """llmop.sdk.SdkError -> LLMError, using e.kind_hint directly (guide 2.5)."""
    kind = getattr(e, "kind_hint", "unknown") or "unknown"
    code = getattr(e, "code", "") or ""
    status = getattr(e, "status", None)
    retry = getattr(e, "retry_after", None)
    detail = getattr(e, "message", "") or str(e)
    cause = None
    if kind == "timeout":
        if status == 524:
            cause = "relay_cut"
            text = "回答太久，被中繼站（Cloudflare）在約 100 秒切斷。調長逾時沒有用：請改用加密的來源，或縮短回答"
        elif status == 504 or code == "backend_timeout":
            cause = "backend_timeout"
            text = "服務提供者那邊的模型沒有回應，請通知他"
        else:
            cause = "our_timeout"
            text = "超過本程式設定的時間還沒好（可以在 LLM 設定裡把這個來源的逾時調長，加密最多 1800 秒）"
    elif kind in ("rate", "quota"):
        text = rate_message(retry)
    elif kind == "link_changed":
        text = (f"API 連結已更換，請向服務提供者拿新連結，然後到 LLM 設定按「更換 API 連結」"
                f"（或執行 llmop client set-link --profile {profile or '<名稱>'} <新連結>）")
    else:
        text = CODE_MESSAGES.get(code) or KIND_ADVICE.get(kind, "")
    msg = f"{text}（{kind}{'/' + code if code else ''}）"
    if detail and detail not in msg:
        msg += f"：{detail}"
    return make_error(msg, kind_hint=kind, code=code, status=status, retry_after=retry,
                      timeout_cause=cause)


def user_message(err: LLMError, source_name: str = "") -> str:
    """One-line explanation for the job UI: '<來源> 沒有回應（真正的原因）'."""
    prefix = f"「{source_name}」" if source_name else ""
    return f"{prefix}失敗：{err.message or err}"
