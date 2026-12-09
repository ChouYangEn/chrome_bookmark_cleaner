"""/schema page and /api/schema* (Agent B)."""
import copy
import json

from flask import Blueprint, Response, current_app, jsonify, render_template, request

from ..db import get_db
from ..llm import LLMError, get_llm_client, presets
from ..schema_store import SchemaError, load_schema, save_schema, validate_schema
from ..services import job_runner, tags
from ..services.schema_diff import apply_actions, diff_schema, strip_renames

bp = Blueprint("schema", __name__)


def _validated_copy(schema):
    """Validate a deep copy (validate_schema fills defaults in place)."""
    return validate_schema(copy.deepcopy(schema))


def _get_new_schema(data):
    s = data.get("new_schema", data.get("schema"))
    if isinstance(s, str):
        try:
            s = json.loads(s)
        except ValueError as e:
            raise SchemaError(f"JSON 格式錯誤: {e}") from e
    if s is None:
        raise SchemaError("缺少 new_schema")
    return _validated_copy(s)


def tag_counts(db) -> dict:
    """{dim_key: {category: count}} (multi values counted per category)."""
    out: dict[str, dict[str, int]] = {}
    for r in db.execute("SELECT dim_key, value, COUNT(*) AS n FROM tags GROUP BY dim_key, value"):
        bucket = out.setdefault(r["dim_key"], {})
        for v in tags.decode_value(r["value"]):
            bucket[v] = bucket.get(v, 0) + r["n"]
    return out


@bp.get("/schema")
def schema_page():
    cfg = current_app.config
    r = presets.resolve(cfg)
    llm = {"backend": cfg.get("LLM_BACKEND"), "base_url": r["base_url"],
           "model": r["model"], "timeout": cfg.get("LLM_TIMEOUT"),
           "has_key": bool(cfg.get("LLM_API_KEY")),
           "provider": r["provider"], "quant": r["quant"], "model_source": r["model_source"]}
    if (cfg.get("LLM_BACKEND") or "").lower() == "llmop":
        llm["base_url"] = (f"profile:{cfg.get('LLMOP_PROFILE')}" if cfg.get("LLMOP_PROFILE")
                           else cfg.get("LLMOP_BASE_URL"))
    return render_template("schema.html", llm=llm)


@bp.get("/api/llm/models")
def llm_models():
    """List the model ids the configured LLM server exposes (GET {base}/models)."""
    cfg = current_app.config
    r = presets.resolve(cfg)
    backend = (cfg.get("LLM_BACKEND") or "openai_compat").lower()
    info = {"backend": backend, "provider": r["provider"], "quant": r["quant"],
            "base_url": r["base_url"], "model": r["model"], "model_source": r["model_source"],
            "llmop_init": presets.llmop_init_command(cfg)}
    if backend == "llmop":
        info["base_url"] = (f"profile:{cfg.get('LLMOP_PROFILE')}" if cfg.get("LLMOP_PROFILE")
                            else cfg.get("LLMOP_BASE_URL"))
        info["model"] = cfg.get("LLMOP_MODEL") or r["model"]
    try:
        client = get_llm_client(cfg)
        lister = getattr(client, "list_models", None)
        models = lister() if lister else []
    except LLMError as e:
        return jsonify(ok=False, error=str(e), models=[], **info), 502
    ids = [m["id"] for m in models]
    return jsonify(ok=True, models=models, ids=ids,
                   configured_model_found=(info["model"] in ids) if ids else None, **info)


@bp.get("/api/schema")
def get_schema():
    return jsonify(load_schema())


@bp.get("/api/schema/stats")
def stats():
    db = get_db()
    total = db.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]
    return jsonify(total_bookmarks=total, counts=tag_counts(db))


@bp.post("/api/schema/validate")
def validate():
    try:
        s = _get_new_schema(request.get_json(silent=True) or {})
    except SchemaError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, schema=s)


@bp.post("/api/schema/diff")
def diff():
    try:
        new = _get_new_schema(request.get_json(silent=True) or {})
    except SchemaError as e:
        return jsonify(error=str(e)), 400
    return jsonify(diff_schema(load_schema(), new))


@bp.post("/api/schema/apply")
def apply():
    data = request.get_json(silent=True) or {}
    try:
        new = _get_new_schema(data)
    except SchemaError as e:
        return jsonify(error=str(e)), 400
    actions = data.get("actions") or []
    if not isinstance(actions, list):
        return jsonify(error="actions 必須是陣列"), 400
    db = get_db()
    try:
        result = apply_actions(db, actions, commit=False)
        saved = save_schema(strip_renames(new))
        db.commit()
    except (ValueError, SchemaError) as e:
        db.rollback()
        return jsonify(error=str(e)), 400
    except Exception:
        db.rollback()
        raise
    keys = {d["key"] for d in saved["dimensions"]}
    jobs = []
    for dim in result["rerun"]:
        if dim in keys:
            jid = job_runner.start_classify_job(
                current_app._get_current_object(), dim_key=dim, only_missing=False,
                run_sync=bool(current_app.config.get("JOBS_RUN_SYNC")))
            jobs.append({"dim": dim, "job_id": jid})
    return jsonify(ok=True, schema=saved, result=result, jobs=jobs)


@bp.get("/api/schema/download")
def download():
    body = json.dumps(load_schema(), ensure_ascii=False, indent=2)
    return Response(body, mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=schema.json"})
