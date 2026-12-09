"""LLM "sources": the named, ordered connection settings edited on /settings.

A source is a plain dict (stored in data/llm_settings.json by app/services/llm_settings.py):

    {"id": "a1b2c3d4", "name": "LM Studio", "type": "local_openai", "enabled": true,
     "base_url": "http://127.0.0.1:1234/v1", "api_key": "", "api_key_env": "",
     "profile": "", "llmop_home": "",
     "model": "", "model_q6": "", "model_q8": "", "active_slot": "",
     "timeout": 600, "max_tokens": 8192, "temperature": 0.0, "allow_as_fallback": false}

Types (LLMOP INTEGRATION_GUIDE 2.1):
  llmop_profile  llmop.sdk profile; only the profile NAME is stored here (key lives in
                 $LLMOP_HOME/client/<name>/). Plain or end-to-end encrypted.
  local_openai   LM Studio / Ollama / llama.cpp OpenAI-compatible server on this machine.
  llmop_http     plain OpenAI-compatible HTTP to an LLMOP gateway (local 8781 or <API_LINK>/v1).
  fake           deterministic test stub (LLM_BACKEND=fake).
"""
from __future__ import annotations

import os
import re
import uuid
from urllib.parse import urlparse

from . import presets
from .base import DEFAULT_MAX_TOKENS

TYPES = ("llmop_profile", "local_openai", "llmop_http", "fake")
TYPE_LABELS = {
    "llmop_profile": "LLMOP 設定檔",
    "local_openai": "本機 OpenAI 相容（LM Studio／Ollama）",
    "llmop_http": "LLMOP 閘道（明文 HTTP）",
    "fake": "測試用（fake）",
}
SLOTS = ("", "q6", "q8")

LM_STUDIO_URL = "http://127.0.0.1:1234/v1"
OLLAMA_URL = "http://127.0.0.1:11434/v1"
LLMOP_LOCAL_URL = "http://127.0.0.1:8781/v1"

# Timeouts (guide 2.2): per source, different defaults per kind.
TIMEOUT_LOCAL = 600
TIMEOUT_PLAIN_TUNNEL = 95
TIMEOUT_PLAIN_TUNNEL_MAX = 100   # Cloudflare cuts non-streaming requests at ~100 s
TIMEOUT_E2E = 600
TIMEOUT_E2E_MAX = 1800
TIMEOUT_LOCAL_MAX = 3600

FIELDS = ("id", "name", "type", "enabled", "base_url", "api_key", "api_key_env", "profile",
          "llmop_home", "model", "model_q6", "model_q8", "active_slot", "timeout", "max_tokens",
          "temperature", "allow_as_fallback")
SECRET_FIELDS = ("api_key",)


def new_id() -> str:
    return uuid.uuid4().hex[:8]


def effective_timeout(source: dict, transport: str | None = None, plain_tunnel: bool = False) -> float:
    """Configured timeout (or the default for the kind); plain through the relay never > 100 s."""
    try:
        t = float(source.get("timeout") or 0) or float(default_timeout(source, transport))
    except (TypeError, ValueError):
        t = float(default_timeout(source, transport))
    if plain_tunnel:
        t = min(t, float(TIMEOUT_PLAIN_TUNNEL_MAX))
    return t


def blank_source(type_: str = "local_openai", name: str | None = None) -> dict:
    src = {"id": new_id(), "name": name or "", "type": type_, "enabled": True,
           "base_url": "", "api_key": "", "api_key_env": "", "profile": "", "llmop_home": "",
           "model": "", "model_q6": "", "model_q8": "", "active_slot": "",
           "timeout": None, "max_tokens": DEFAULT_MAX_TOKENS, "temperature": 0.0,
           "allow_as_fallback": False}
    if type_ == "local_openai":
        src["base_url"] = LM_STUDIO_URL
        src["name"] = name or "LM Studio"
    elif type_ == "llmop_http":
        src["base_url"] = LLMOP_LOCAL_URL
        src["name"] = name or "LLMOP 閘道"
    elif type_ == "llmop_profile":
        src["name"] = name or "LLMOP"
    elif type_ == "fake":
        src["name"] = name or "fake"
    src["timeout"] = None if type_ == "llmop_profile" else default_timeout(src)
    return src


# ---------------------------------------------------------------------- helpers
def _host(url: str) -> str:
    try:
        return (urlparse(url or "").hostname or "").lower()
    except ValueError:
        return ""


def is_local_url(url: str) -> bool:
    h = _host(url)
    return h in ("localhost", "127.0.0.1", "::1") or h.startswith("127.")


def is_plain_via_tunnel(source: dict, transport: str | None = None) -> bool:
    """Plain (non-encrypted) request that crosses the relay (Cloudflare ~100 s limit)."""
    t = source.get("type")
    if t == "llmop_http":
        return not is_local_url(source.get("base_url", ""))
    if t == "llmop_profile":
        return (transport or source.get("_transport")) == "plain" and \
            not is_local_url(source.get("_api_link", "https://x"))
    return False


def default_timeout(source: dict, transport: str | None = None) -> int:
    t = source.get("type")
    if t == "llmop_http":
        return TIMEOUT_PLAIN_TUNNEL if is_plain_via_tunnel(source) else TIMEOUT_LOCAL
    if t == "llmop_profile":
        tr = transport or source.get("_transport")
        return TIMEOUT_PLAIN_TUNNEL if tr == "plain" else TIMEOUT_E2E
    return TIMEOUT_LOCAL


def max_timeout(source: dict, transport: str | None = None) -> int:
    t = source.get("type")
    if t == "llmop_http":
        return TIMEOUT_PLAIN_TUNNEL_MAX if is_plain_via_tunnel(source) else TIMEOUT_LOCAL_MAX
    if t == "llmop_profile":
        tr = transport or source.get("_transport")
        return TIMEOUT_PLAIN_TUNNEL_MAX if tr == "plain" else TIMEOUT_E2E_MAX
    return TIMEOUT_LOCAL_MAX


def effective_model(source: dict) -> str:
    slot = source.get("active_slot") or ""
    if slot in ("q6", "q8") and (source.get(f"model_{slot}") or "").strip():
        return source[f"model_{slot}"].strip()
    return (source.get("model") or "").strip()


def resolve_api_key(source: dict) -> str:
    """The key to send: the local settings file value, else the named environment variable."""
    key = (source.get("api_key") or "").strip()
    if key:
        return key
    env = (source.get("api_key_env") or "").strip()
    return os.environ.get(env, "").strip() if env else ""


def mask_secret(value: str) -> str:
    v = value or ""
    if not v:
        return ""
    if len(v) <= 8:
        return "••••"
    return f"{v[:8]}…{v[-4:]}" if v.startswith("sk-") else f"••••{v[-4:]}"


def public_view(source: dict) -> dict:
    """Source dict safe to send to the browser: secrets replaced by masks."""
    out = {k: source.get(k) for k in FIELDS if k not in SECRET_FIELDS}
    key = source.get("api_key") or ""
    out["api_key_set"] = bool(key)
    out["api_key_masked"] = mask_secret(key)
    env = (source.get("api_key_env") or "").strip()
    out["api_key_env_present"] = bool(env and os.environ.get(env))
    out["effective_model"] = effective_model(source)
    out["type_label"] = TYPE_LABELS.get(source.get("type"), source.get("type"))
    return out


# ---------------------------------------------------------------------- normalize / validate
_URL_RE = re.compile(r"^https?://[^\s/]+(/[^\s]*)?$", re.I)
_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _bool(v, default=False):
    if v is None:
        return default
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def normalize(raw: dict) -> dict:
    """Coerce types and fill defaults (no validation errors here)."""
    t = raw.get("type") if raw.get("type") in TYPES else "local_openai"
    had_timeout = raw.get("timeout") not in (None, "")
    src = blank_source(t)
    for k in FIELDS:
        if k in raw and raw[k] is not None:
            src[k] = raw[k]
    for k in ("name", "base_url", "api_key", "api_key_env", "profile", "llmop_home", "model",
              "model_q6", "model_q8"):
        src[k] = str(src.get(k) or "").strip()
    src["id"] = str(src.get("id") or "").strip() or new_id()
    src["type"] = t
    src["base_url"] = src["base_url"].rstrip("/")
    src["enabled"] = _bool(src.get("enabled"), True)
    src["allow_as_fallback"] = _bool(src.get("allow_as_fallback"), False)
    src["active_slot"] = src.get("active_slot") if src.get("active_slot") in SLOTS else ""
    if not had_timeout:
        src["timeout"] = default_timeout(src)
    for k, conv, dflt in (("timeout", float, default_timeout(src)),
                          ("max_tokens", int, DEFAULT_MAX_TOKENS), ("temperature", float, 0.0)):
        if k == "timeout" and t == "llmop_profile" and not had_timeout:
            src[k] = None  # automatic: 95 s for plain profiles, 600 s for encrypted ones
            continue
        try:
            v = conv(float(src.get(k))) if conv is int else conv(src.get(k))
        except (TypeError, ValueError):
            v = dflt
        src[k] = v
    if src["timeout"] is not None and src["timeout"] == int(src["timeout"]):
        src["timeout"] = int(src["timeout"])
    # private runtime hints (transport of a profile) are never stored
    for k in list(src):
        if k not in FIELDS:
            src.pop(k)
    return src


def validate(src: dict, transport: str | None = None) -> list[str]:
    """Human-readable problems (Chinese). Empty list = OK."""
    errs = []
    name = src.get("name") or ""
    label = f"來源「{name or '(未命名)'}」"
    if not name:
        errs.append(f"{label}：請填名稱")
    t = src.get("type")
    if t in ("local_openai", "llmop_http"):
        url = src.get("base_url") or ""
        if not _URL_RE.match(url):
            errs.append(f"{label}：網址格式不對（要像 http://127.0.0.1:1234/v1）")
        elif not urlparse(url).path.rstrip("/").endswith("/v1"):
            errs.append(f"{label}：網址通常要以 /v1 結尾（例如 http://127.0.0.1:1234/v1）")
        try:
            port = urlparse(url).port
        except ValueError:
            errs.append(f"{label}：埠號不對")
            port = None
        del port
    if t == "llmop_profile":
        prof = src.get("profile") or ""
        if not prof:
            errs.append(f"{label}：請選擇 LLMOP 設定檔名稱")
        elif not _PROFILE_RE.match(prof):
            errs.append(f"{label}：設定檔名稱只能用英數字、底線、點與連字號")
    env = src.get("api_key_env") or ""
    if env and not _ENV_RE.match(env):
        errs.append(f"{label}：環境變數名稱只能用英數字與底線（例如 LLMOP_API_KEY）")
    key = src.get("api_key") or ""
    if key and any(ch.isspace() for ch in key):
        errs.append(f"{label}：API key 不可以有空白")
    hi = max_timeout(src, transport)
    try:
        timeout = float(src.get("timeout"))
    except (TypeError, ValueError):
        timeout = -1
    if src.get("timeout") is None and t == "llmop_profile":
        pass  # automatic by transport
    elif timeout < 5 or timeout > hi:
        why = ""
        if hi == TIMEOUT_PLAIN_TUNNEL_MAX:
            why = "（明文經 Cloudflare 超過約 100 秒一定被切斷，設再長也沒有用；長回答請用加密）"
        errs.append(f"{label}：逾時要在 5～{hi} 秒之間{why}")
    try:
        mt = int(src.get("max_tokens"))
    except (TypeError, ValueError):
        mt = 0
    if mt < 1 or mt > 262144:
        errs.append(f"{label}：max_tokens 要在 1～262144 之間（建議 8192 以上）")
    try:
        temp = float(src.get("temperature"))
    except (TypeError, ValueError):
        temp = -1
    if not 0 <= temp <= 2:
        errs.append(f"{label}：temperature 要在 0～2 之間")
    return errs


# ---------------------------------------------------------------------- legacy env config
def from_legacy_config(config, *, keep_placeholder: bool = True) -> dict:
    """Translate the old env-var config (LLM_BACKEND, LLM_*, LLMOP_*) into one source dict.

    Used to seed data/llm_settings.json on first run and by get_llm_client(config).
    Keys are referenced through ``api_key_env`` (not copied) when they came from the
    environment, so the settings file never receives a secret it did not have to.
    """
    get = config.get
    backend = (get("LLM_BACKEND") or "openai_compat").lower()
    if backend == "fake":
        return normalize({"type": "fake", "name": "fake"})
    r = presets.resolve(config)
    model = r["model"]
    if not keep_placeholder and r["model_source"].startswith("placeholder"):
        model = ""
    legacy_timeout = get("LLM_TIMEOUT")
    try:
        legacy_timeout = float(legacy_timeout) if legacy_timeout not in (None, "") else None
    except (TypeError, ValueError):
        legacy_timeout = None
    if legacy_timeout == 120.0 and not os.environ.get("LLM_TIMEOUT"):
        legacy_timeout = None  # the old built-in default; the guide's local default is 600
    if backend == "llmop":
        prof = (get("LLMOP_PROFILE") or "").strip()
        mode = (get("LLMOP_MODE") or "auto").strip().lower()
        llmop_model = get("LLMOP_MODEL") or model
        lt = get("LLMOP_TIMEOUT")
        try:
            lt = float(lt) if lt not in (None, "") else legacy_timeout
        except (TypeError, ValueError):
            lt = legacy_timeout
        if prof and mode != "http":
            src = {"type": "llmop_profile", "name": f"LLMOP（{prof}）", "profile": prof,
                   "llmop_home": get("LLMOP_HOME") or "", "model": get("LLMOP_MODEL") or "",
                   "timeout": lt}
        else:
            src = {"type": "llmop_http", "name": "LLMOP 閘道",
                   "base_url": get("LLMOP_BASE_URL") or LLMOP_LOCAL_URL, "model": llmop_model}
            key = get("LLMOP_API_KEY") or ""
            if key and os.environ.get("LLMOP_API_KEY") == key:
                src["api_key_env"] = "LLMOP_API_KEY"
            elif key:
                src["api_key"] = key
            src["timeout"] = lt
        return normalize({k: v for k, v in src.items() if v is not None})
    name = "Ollama" if r["provider"] == "ollama" else "LM Studio"
    src = {"type": "local_openai", "name": name, "base_url": r["base_url"], "model": model,
           "model_q6": get("LLM_MODEL_Q6") or "", "model_q8": get("LLM_MODEL_Q8") or ""}
    if r["model_source"] in ("LLM_MODEL_Q6", "LLM_MODEL_Q8"):
        src["active_slot"] = r["quant"]
    key = get("LLM_API_KEY") or ""
    if key and os.environ.get("LLM_API_KEY") == key:
        src["api_key_env"] = "LLM_API_KEY"
    elif key:
        src["api_key"] = key
    if legacy_timeout:
        src["timeout"] = legacy_timeout
    return normalize(src)
