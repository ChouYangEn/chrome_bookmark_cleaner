"""/schema page and /api/schema* (Agent B)."""
import copy
import json

from flask import Blueprint, Response, current_app, jsonify, render_template, request

from ..db import get_db
from ..llm import sources as llm_sources
from ..schema_store import SchemaError, load_schema, save_schema, validate_schema
from ..services import job_runner, llm_settings, tags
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
    data = llm_settings.load(current_app.config)
    src = llm_settings.find_source(data)
    llm = None
    if src:
        llm = {"name": src["name"], "type_label": llm_sources.TYPE_LABELS.get(src["type"], src["type"]),
               "model": llm_sources.effective_model(src),
               "where": (f"設定檔 {src['profile']}" if src["type"] == "llmop_profile" else src["base_url"]),
               "seeded": bool(data.get("seeded"))}
    return render_template("schema.html", llm=llm)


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
