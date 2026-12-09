"""Glue between the settings store, the LLM clients and the database.

* ``build_client(config, source)``: a fresh client for one job / request (never long-lived;
  settings edits apply to the next job). Chat attempts are logged to ``llm_calls``
  (timings, token counts, finish_reason, kind_hint/code — never content, never keys), and
  the client starts with the source's measured tokens/second.
* ``source_stats(db_path)``: per-source numbers for the settings page.
* ``connection_test(config, source, send)``: the five-step test of INTEGRATION_GUIDE 2.8.
"""
from __future__ import annotations

import time

from .. import db as dbmod
from ..llm import get_llm_client
from ..llm import sources as S
from ..llm.base import DEFAULT_TOKENS_PER_SECOND, LLMError
from . import llm_settings

TOKS_WINDOW = 20  # rolling average over the last N successful calls


# ---------------------------------------------------------------------- logging
def make_call_logger(db_path: str):
    def log(rec: dict):
        conn = dbmod.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO llm_calls(ts, source, seconds, prompt_tokens, completion_tokens, "
                "finish_reason, kind_hint, code, ok) VALUES (?,?,?,?,?,?,?,?,?)",
                (dbmod.now_iso(), str(rec.get("source") or "?"), _round(rec.get("seconds")),
                 rec.get("prompt_tokens"), rec.get("completion_tokens"), rec.get("finish_reason"),
                 rec.get("kind_hint"), rec.get("code"), 1 if rec.get("ok") else 0))
            conn.commit()
        finally:
            conn.close()
    return log


def _round(v):
    try:
        return round(float(v), 3)
    except (TypeError, ValueError):
        return None


def measured_tokens_per_second(db_path: str, source_name: str) -> float | None:
    conn = dbmod.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT completion_tokens, seconds FROM llm_calls WHERE source=? AND ok=1 "
            "AND completion_tokens > 0 AND seconds > 0.05 ORDER BY id DESC LIMIT ?",
            (source_name, TOKS_WINDOW)).fetchall()
    finally:
        conn.close()
    toks = sum(r["completion_tokens"] for r in rows)
    secs = sum(r["seconds"] for r in rows)
    return toks / secs if secs > 0 else None


def source_stats(db_path: str) -> dict:
    """{source name: {calls, ok, ok_rate, avg_seconds, tokens_per_second, last_error}}."""
    conn = dbmod.connect(db_path)
    out = {}
    try:
        for r in conn.execute(
                "SELECT source, COUNT(*) AS calls, SUM(ok) AS oks, AVG(seconds) AS avg_s "
                "FROM llm_calls GROUP BY source"):
            out[r["source"]] = {"calls": r["calls"], "ok": r["oks"] or 0,
                                "ok_rate": (r["oks"] or 0) / r["calls"] if r["calls"] else None,
                                "avg_seconds": _round(r["avg_s"]), "last_error": None}
        for name, st in out.items():
            e = conn.execute("SELECT ts, kind_hint, code FROM llm_calls WHERE source=? AND ok=0 "
                             "ORDER BY id DESC LIMIT 1", (name,)).fetchone()
            if e:
                st["last_error"] = dict(e)
    finally:
        conn.close()
    for name, st in out.items():
        tps = measured_tokens_per_second(db_path, name)
        st["tokens_per_second"] = round(tps, 1) if tps else None
    return out


# ---------------------------------------------------------------------- clients
def resolve_source(config, source=None) -> dict:
    """source: None (primary) | name | id | source dict (unsaved form; secrets merged by id)."""
    settings = llm_settings.load(config)
    if isinstance(source, dict):
        stored = llm_settings.find_source(settings, source.get("id")) if source.get("id") else None
        if stored is None and source.get("copy_key_from"):
            stored = llm_settings.find_source(settings, source["copy_key_from"])
        s = dict(source)
        if s.get("api_key_clear"):
            s["api_key"] = ""
        elif not s.get("api_key") and stored:
            s["api_key"] = stored.get("api_key", "")
        return S.normalize(s)
    found = llm_settings.find_source(settings, source)
    if found is None:
        raise LLMError(f"找不到 LLM 來源「{source}」，請到 LLM 設定檢查", kind_hint="bad_request",
                       code="source_not_found")
    return found


def build_client(config, source=None, *, log=True):
    """-> (client, source dict). Raises LLMError (e.g. llmop not installed)."""
    src = resolve_source(config, source)
    if src["type"] == "fake":
        return get_llm_client(src), src
    kw = {}
    db_path = config.get("DATABASE")
    if log and db_path:
        kw["call_logger"] = make_call_logger(db_path)
        try:
            kw["tokens_per_second"] = measured_tokens_per_second(db_path, src["name"]) \
                or DEFAULT_TOKENS_PER_SECOND
        except Exception:  # noqa: BLE001
            pass
    return get_llm_client(src, **kw), src


def close_client(client):
    fn = getattr(client, "close", None)
    if fn:
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------- connection test
STEP_NAMES = {1: "設定檔存在", 2: "連得到、連結沒換", 3: "key 有效", 4: "有模型", 5: "真的送得出去"}


def connection_test(config, source=None, *, send: bool = False) -> dict:
    """Run the five steps in order, stop at the first failure (INTEGRATION_GUIDE 2.8)."""
    steps: list[dict] = []
    result = {"ok": False, "steps": steps, "models": [], "source": None}

    def add(n, status, message, **extra):
        steps.append({"n": n, "name": STEP_NAMES[n], "status": status, "message": message, **extra})

    try:
        src = resolve_source(config, source)
    except LLMError as e:
        add(1, "fail", str(e))
        return result
    result["source"] = src["name"]
    t = src["type"]
    client = None
    try:
        # 1 profile exists
        if t == "llmop_profile":
            try:
                client, _ = build_client(config, src)
                c = client.sdk_client()
                result["transport"] = c.transport
                add(1, "pass", f"找到設定檔「{src['profile']}」（{'加密 e2e' if c.transport == 'e2e' else '明文 plain'}）")
            except LLMError as e:
                if e.code == "profile_not_found":
                    add(1, "fail", f"找不到設定檔「{src['profile']}」；請確認名稱，或程式是不是用同一個使用者執行"
                                   "（Windows 服務用別的帳號執行時要設 LLMOP_HOME）")
                else:
                    add(1, "fail", e.message or str(e))
                return result
        else:
            add(1, "skip", "這種來源不用 SDK 設定檔")
            client, _ = build_client(config, src)

        # 2 reachable / link unchanged
        models = None
        try:
            if t == "llmop_profile" and not client.link_ok():
                # /health failed: models() tells link_changed from offline
                models = client.list_models()
            else:
                models = client.list_models()
            add(2, "pass", "連得到伺服器" + ("，API 連結沒有換" if t != "local_openai" and t != "fake" else ""))
        except LLMError as e:
            if e.kind_hint == "link_changed":
                msg = ("API 連結換了：請向服務提供者拿新連結，" +
                       ("用下方「更換 API 連結」換上（每個設定檔各換一次）" if t == "llmop_profile"
                        else "把網址改成 <新連結>/v1"))
            elif e.kind_hint == "offline":
                msg = e.message
            else:
                msg = e.message or str(e)
            add(2, "fail", msg, kind_hint=e.kind_hint, code=e.code)
            return result

        # 3 key valid
        if t in ("local_openai", "fake"):
            add(3, "skip", "本機伺服器不用 key")
        elif t == "llmop_http" and not S.resolve_api_key(src) and S.is_local_url(src.get("base_url", "")):
            add(3, "skip", "本機閘道免 key（server.local_keyless）")
        else:
            try:
                info = client.me()
                if isinstance(info, dict) and info.get("account_error") == "encryption_required":
                    add(3, "pass", "key 有效（這把 key 只能走加密）")
                else:
                    acct = (info or {}).get("account") if t == "llmop_profile" else info
                    extra = ""
                    if isinstance(acct, dict) and acct.get("expires_at"):
                        extra = f"，到期：{acct['expires_at']}"
                    add(3, "pass", "key 有效" + extra)
            except LLMError as e:
                if e.code == "encryption_required":
                    add(3, "fail", "key 是有效的，但只能走加密：請改用「LLMOP 設定檔」來源"
                                   "（llmop client add 建立的加密設定檔）", kind_hint=e.kind_hint, code=e.code)
                elif e.kind_hint == "link_changed":
                    add(3, "fail", "API 連結換了（/v1/me 回 404）", kind_hint=e.kind_hint, code=e.code)
                else:
                    add(3, "fail", e.message or str(e), kind_hint=e.kind_hint, code=e.code)
                return result

        # 4 has models
        result["models"] = models or []
        ids = [m["id"] for m in models or []]
        if not ids:
            if t == "llmop_profile" and result.get("transport") == "e2e":
                add(4, "fail", "解密端不在線或沒有模型，請通知服務提供者")
            elif t == "local_openai":
                add(4, "fail", "伺服器上沒有載入任何模型：請在 LM Studio 載入模型（或 ollama pull）")
            else:
                add(4, "fail", "伺服器沒有列出任何模型，請通知服務提供者")
            return result
        want = S.effective_model(src)
        if want and want not in ids:
            add(4, "warn", f"有 {len(ids)} 個模型，但目前設定的「{want}」不在清單裡：請從清單選一個"
                           "（不改的話送出時可能回 model_not_found）")
        else:
            add(4, "pass", f"有 {len(ids)} 個模型" + (f"，包含「{want}」" if want else "（未指定模型，由伺服器決定）"))

        # 5 really send (tiny quota)
        if not send:
            add(5, "skip", "沒有勾選「包含實際送出測試」")
        else:
            try:
                r = _ping(client)
                txt = (r.content or "").strip()
                if txt:
                    add(5, "pass", f"送出成功（{r.seconds:.1f} 秒）")
                else:
                    add(5, "pass", f"送出成功（{r.seconds:.1f} 秒；模型 1 個 token 來不及回字，空白也算通過）")
            except LLMError as e:
                msg = e.message or str(e)
                if e.code == "bad_signature":
                    msg = "簽章公鑰對不上，請服務提供者換綁（llmop client prepare 印出的 public_key）"
                add(5, "fail", msg, kind_hint=e.kind_hint, code=e.code)
                return result
        result["ok"] = True
        return result
    except LLMError as e:  # unexpected (e.g. llmop not installed for a later step)
        n = (steps[-1]["n"] + 1) if steps else 1
        add(min(n, 5), "fail", e.message or str(e), kind_hint=e.kind_hint, code=e.code)
        return result
    finally:
        close_client(client)


def _ping(client):
    """One max_tokens=1 chat with content 'ping' (no empty-reply ladder)."""
    if not hasattr(client, "_timed_chat"):  # fake
        from ..llm.base import ChatResult
        t0 = time.monotonic()
        return ChatResult(client.complete("ping") or "", "stop", None, None, time.monotonic() - t0)
    return client._timed_chat([{"role": "user", "content": "ping"}], 0.0, 1)
