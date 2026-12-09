"""Per-user LLM settings edited on /settings, stored in data/llm_settings.json.

The file is local state (gitignored): it may hold an API key typed in the UI for an
``llmop_http`` source. LLMOP SDK profiles store only the profile name here.

Format::

    {"version": 1, "revision": 3, "primary": "<source id>", "auto_fallback": false,
     "sources": [ {source dict, see app/llm/sources.py}, ... ]}   # list order = fallback order

When the file does not exist the settings are seeded (in memory) from the old environment
variables / .env (LLM_BACKEND, LLM_*, LLMOP_*), so existing setups keep working until the
user saves once. Every load re-reads the file, so changes apply to the next job / request
without a restart.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from ..llm import sources as S

VERSION = 1
_lock = threading.RLock()


class SettingsError(ValueError):
    def __init__(self, errors):
        self.errors = list(errors) if isinstance(errors, (list, tuple)) else [str(errors)]
        super().__init__("；".join(self.errors))


def settings_path(config) -> Path:
    p = config.get("LLM_SETTINGS_PATH") or ""
    if p:
        return Path(p)
    return Path(config.get("DATABASE") or "data/app.db").resolve().parent / "llm_settings.json"


def seed_from_config(config) -> dict:
    src = S.from_legacy_config(config, keep_placeholder=False)
    src["id"] = "env00001"  # stable until the user saves (the page and jobs refer to it)
    if src["type"] == "local_openai" and src["base_url"] in ("http://localhost:1234/v1", "http://localhost:11434/v1"):
        # preset default: 127.0.0.1 avoids Windows resolving localhost to ::1 first
        src["base_url"] = src["base_url"].replace("localhost", "127.0.0.1")
    return {"version": VERSION, "revision": 0, "primary": src["id"], "auto_fallback": False,
            "sources": [src], "seeded": True}


def _normalize(data: dict) -> dict:
    srcs = [S.normalize(s) for s in (data.get("sources") or []) if isinstance(s, dict)]
    seen = set()
    for s in srcs:  # ids must be unique
        while s["id"] in seen:
            s["id"] = S.new_id()
        seen.add(s["id"])
    primary = data.get("primary")
    ids = [s["id"] for s in srcs]
    if primary not in ids:
        # allow referring to the primary by name (hand-edited files)
        by_name = [s["id"] for s in srcs if s["name"] == primary]
        primary = by_name[0] if by_name else (ids[0] if ids else None)
    out = {"version": VERSION, "revision": int(data.get("revision") or 0), "primary": primary,
           "auto_fallback": bool(data.get("auto_fallback", False)), "sources": srcs}
    if data.get("seeded"):
        out["seeded"] = True
    return out


def load(config) -> dict:
    path = settings_path(config)
    with _lock:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return _normalize(seed_from_config(config))
        except (OSError, ValueError) as e:
            data = _normalize(seed_from_config(config))
            data["load_error"] = f"{path} 讀取失敗（{e}），目前使用環境變數的設定"
            return data
    if not isinstance(raw, dict):
        return _normalize(seed_from_config(config))
    return _normalize(raw)


def merge_incoming(stored: dict, incoming: dict) -> dict:
    """Apply a settings payload from the browser to the stored settings.

    Secrets never travel to the browser, so per source (matched by id):
    ``api_key`` missing / null -> keep the stored key; "" with ``api_key_clear`` -> remove;
    any other string -> new key.
    """
    old = {s["id"]: s for s in stored.get("sources", [])}
    out_sources = []
    for raw in incoming.get("sources") or []:
        if not isinstance(raw, dict):
            continue
        s = dict(raw)
        prev = old.get(s.get("id") or "")
        key = s.get("api_key")
        copy_from = old.get(s.pop("copy_key_from", None) or "")
        if s.pop("api_key_clear", False):
            s["api_key"] = ""
        elif key in (None, ""):
            src_prev = prev or copy_from  # "複製" a source: carry its key without sending it to the browser
            s["api_key"] = src_prev.get("api_key", "") if src_prev else ""
        for k in ("api_key_set", "api_key_masked", "api_key_env_present", "effective_model", "type_label"):
            s.pop(k, None)
        out_sources.append(s)
    data = {"primary": incoming.get("primary", stored.get("primary")),
            "auto_fallback": incoming.get("auto_fallback", stored.get("auto_fallback", False)),
            "sources": out_sources, "revision": stored.get("revision", 0)}
    return _normalize(data)


def validate(data: dict) -> list[str]:
    errs = []
    srcs = data.get("sources") or []
    if not srcs:
        errs.append("至少要有一個來源")
    names = [s["name"] for s in srcs]
    for n in sorted({n for n in names if n and names.count(n) > 1}):
        errs.append(f"來源名稱「{n}」重複了，請改成不同的名稱")
    for s in srcs:
        errs += S.validate(s, transport=profile_transport(s))
    prim = next((s for s in srcs if s["id"] == data.get("primary")), None)
    if srcs and prim is None:
        errs.append("請指定主要來源")
    elif prim is not None and not prim["enabled"]:
        errs.append(f"主要來源「{prim['name']}」被停用了：請啟用它，或把別的來源設為主要")
    return errs


def save(config, data: dict) -> dict:
    data = _normalize(data)
    errs = validate(data)
    if errs:
        raise SettingsError(errs)
    path = settings_path(config)
    with _lock:
        try:
            cur = json.loads(path.read_text(encoding="utf-8"))
            rev = int(cur.get("revision") or 0)
        except (OSError, ValueError, AttributeError):
            rev = 0
        data["revision"] = rev + 1
        data.pop("seeded", None)
        data.pop("load_error", None)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)  # may hold an API key; best effort (no-op on Windows)
        except OSError:
            pass
        os.replace(tmp, path)
    return data


# ---------------------------------------------------------------------- lookups
def find_source(data: dict, name_or_id: str | None = None) -> dict | None:
    """By id or name; None -> the primary source."""
    srcs = data.get("sources") or []
    if not name_or_id:
        return next((s for s in srcs if s["id"] == data.get("primary")), srcs[0] if srcs else None)
    return next((s for s in srcs if s["id"] == name_or_id), None) or \
        next((s for s in srcs if s["name"] == name_or_id), None)


def fallback_candidates(data: dict, exclude: list[str] | tuple = ()) -> list[dict]:
    """Enabled sources marked allow_as_fallback, in list order, minus `exclude` (names or ids)."""
    ex = set(exclude)
    return [s for s in data.get("sources") or []
            if s["enabled"] and s["allow_as_fallback"] and s["name"] not in ex and s["id"] not in ex]


def profile_transport(source: dict) -> str | None:
    """'plain' / 'e2e' for an llmop_profile source (reads the local profile file), else None."""
    if source.get("type") != "llmop_profile" or not source.get("profile"):
        return None
    try:
        import llmop.sdk as sdk
        c = sdk.Client.from_profile(source["profile"], home=source.get("llmop_home") or None)
    except Exception:  # noqa: BLE001 - not installed / not found: validation stays lenient
        return None
    try:
        return c.transport
    finally:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


def public(data: dict) -> dict:
    """Settings safe for the browser (keys masked)."""
    out = {k: v for k, v in data.items() if k != "sources"}
    out["sources"] = [S.public_view(s) for s in data.get("sources") or []]
    return out
