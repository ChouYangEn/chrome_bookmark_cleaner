"""/settings page (LLM 設定) and /api/llm/* endpoints."""
from flask import Blueprint, current_app, jsonify, render_template, request

from ..llm import sources as S
from ..llm.base import LLMError
from ..services import llm_runtime, llm_settings

bp = Blueprint("settings", __name__)


def _cfg():
    return current_app.config


def _bool(v, default=False):
    if v is None:
        return default
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _sdk_info(home=None):
    from ..llm import llmop_adapter
    info = {"installed": llmop_adapter.sdk_available(), "install_hint": llmop_adapter.INSTALL_HINT,
            "profiles": [], "error": None}
    if info["installed"]:
        try:
            info["profiles"] = llmop_adapter.list_profiles(home or None)
        except LLMError as e:
            info["error"] = e.message or str(e)
    return info


def _payload():
    data = llm_settings.load(_cfg())
    return {
        "settings": llm_settings.public(data),
        "types": [{"type": t, "label": S.TYPE_LABELS[t]} for t in S.TYPES if t != "fake"],
        "defaults": {"max_tokens": 8192, "timeouts": {
            "local": S.TIMEOUT_LOCAL, "plain_tunnel": S.TIMEOUT_PLAIN_TUNNEL,
            "plain_tunnel_max": S.TIMEOUT_PLAIN_TUNNEL_MAX, "e2e": S.TIMEOUT_E2E,
            "e2e_max": S.TIMEOUT_E2E_MAX, "local_max": S.TIMEOUT_LOCAL_MAX},
            "urls": {"lmstudio": S.LM_STUDIO_URL, "ollama": S.OLLAMA_URL, "llmop_local": S.LLMOP_LOCAL_URL}},
        "sdk": _sdk_info(),
        "stats": llm_runtime.source_stats(_cfg()["DATABASE"]),
        "path": str(llm_settings.settings_path(_cfg())),
    }


@bp.get("/settings")
def settings_page():
    return render_template("settings.html")


@bp.get("/api/llm/settings")
def get_settings():
    return jsonify(_payload())


@bp.post("/api/llm/settings")
def save_settings():
    incoming = request.get_json(silent=True)
    if not isinstance(incoming, dict):
        return jsonify(ok=False, errors=["請送出 JSON 物件"]), 400
    stored = llm_settings.load(_cfg())
    data = llm_settings.merge_incoming(stored, incoming)
    try:
        llm_settings.save(_cfg(), data)
    except llm_settings.SettingsError as e:
        return jsonify(ok=False, errors=e.errors), 400
    return jsonify(ok=True, **_payload())


@bp.post("/api/llm/slot")
def set_slot():
    """Quick Q6/Q8 toggle on a source card (saved immediately)."""
    body = request.get_json(silent=True) or {}
    slot = body.get("slot") or ""
    if slot not in S.SLOTS:
        return jsonify(ok=False, errors=["slot 只能是 q6、q8 或空白"]), 400
    data = llm_settings.load(_cfg())
    src = llm_settings.find_source(data, body.get("source"))
    if src is None:
        return jsonify(ok=False, errors=["找不到來源"]), 404
    src["active_slot"] = slot
    try:
        llm_settings.save(_cfg(), data)
    except llm_settings.SettingsError as e:
        return jsonify(ok=False, errors=e.errors), 400
    return jsonify(ok=True, **_payload())


@bp.route("/api/llm/test", methods=["GET", "POST"])
def llm_test():
    """Five-step connection test. POST {source: name|id|source dict, send: bool}."""
    body = request.get_json(silent=True) or {} if request.method == "POST" else {}
    source = body.get("source") if request.method == "POST" else request.args.get("source")
    try:
        src = llm_runtime.resolve_source(_cfg(), source)
    except LLMError as e:
        return jsonify(ok=False, error=e.message, steps=[]), 404
    default_send = src["type"] in ("local_openai", "fake")
    send = _bool(body.get("send") if request.method == "POST" else request.args.get("send"), default_send)
    res = llm_runtime.connection_test(_cfg(), src, send=send)
    failed = next((s for s in res["steps"] if s["status"] == "fail"), None)
    res["error"] = f"第 {failed['n']} 步「{failed['name']}」沒過：{failed['message']}" if failed else None
    res["type"] = src["type"]
    return jsonify(res)


def _llmop_init(src):
    if src["type"] != "local_openai":
        return None
    base = src["base_url"][:-3] if src["base_url"].endswith("/v1") else src["base_url"]
    kind = "ollama" if ":11434" in base else "lmstudio"
    model = S.effective_model(src) or "<模型>"
    return f"llmop init --backend-type {kind} --backend-url {base} --model {model}"


@bp.route("/api/llm/models", methods=["GET", "POST"])
def llm_models():
    """Model list of a source (default: primary): /v1/models or client.models()."""
    body = request.get_json(silent=True) or {} if request.method == "POST" else {}
    source = body.get("source") if request.method == "POST" else request.args.get("source")
    try:
        client, src = llm_runtime.build_client(_cfg(), llm_runtime.resolve_source(_cfg(), source), log=False)
    except LLMError as e:
        return jsonify(ok=False, error=e.message, kind_hint=e.kind_hint, models=[], ids=[]), 502
    info = {"source": src["name"], "type": src["type"], "model": S.effective_model(src),
            "base_url": (f"profile:{src['profile']}" if src["type"] == "llmop_profile" else src["base_url"]),
            "llmop_init": _llmop_init(src)}
    try:
        lister = getattr(client, "list_models", None)
        models = lister() if lister else []
    except LLMError as e:
        return jsonify(ok=False, error=e.message, kind_hint=e.kind_hint, code=e.code,
                       models=[], ids=[], **info), 502
    finally:
        llm_runtime.close_client(client)
    ids = [m["id"] for m in models]
    return jsonify(ok=True, models=models, ids=ids,
                   configured_model_found=(info["model"] in ids) if ids and info["model"] else None, **info)


@bp.get("/api/llm/profiles")
def llm_profiles():
    return jsonify(_sdk_info(request.args.get("home") or None))


@bp.post("/api/llm/profiles/set_link")
def llm_set_link():
    """更換 API 連結: llmop.sdk.set_link(url, profile=name) + /health probe (guide 2.7)."""
    body = request.get_json(silent=True) or {}
    profile = (body.get("profile") or "").strip()
    url = (body.get("url") or "").strip()
    if not profile or not url:
        return jsonify(ok=False, error="請選設定檔並貼上新的 API 連結"), 400
    if url.rstrip("/").endswith("/v1"):
        return jsonify(ok=False, error="這裡要貼 API 連結本身（不要加 /v1），例如 https://xxx.trycloudflare.com/<秘密路徑>"), 400
    from ..llm import llmop_adapter
    try:
        ok = llmop_adapter.set_link(profile, url, body.get("home") or None)
    except LLMError as e:
        return jsonify(ok=False, error=e.message, kind_hint=e.kind_hint), 400
    msg = "已換成新的 API 連結" + ("，而且連得到（/health 通過）" if ok else
                                 "，但目前連不到 /health：請確認連結是否正確、服務提供者那邊是否在線")
    return jsonify(ok=True, link_ok=ok, message=msg)


@bp.get("/api/llm/stats")
def llm_stats():
    return jsonify(stats=llm_runtime.source_stats(_cfg()["DATABASE"]))
