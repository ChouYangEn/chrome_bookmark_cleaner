"""/api/jobs* and /api/llm/test (Agent B)."""
from flask import Blueprint, current_app, jsonify, request

from ..db import get_db
from ..llm import get_llm_client
from ..llm.base import LLMError
from ..services import job_runner

bp = Blueprint("jobs", __name__)


@bp.record_once
def _on_register(state):
    # jobs from a previous process can never complete
    try:
        job_runner.mark_stale_jobs(state.app.config["DATABASE"])
    except Exception:  # noqa: BLE001
        pass


def _bool(v, default):
    if v is None:
        return default
    if isinstance(v, str):
        return v.lower() in ("1", "true", "yes", "on")
    return bool(v)


@bp.post("/api/jobs/classify")
def classify():
    data = request.get_json(silent=True) or {}
    ids = data.get("bookmark_ids")
    if ids is not None and not isinstance(ids, list):
        return jsonify(error="bookmark_ids 必須是陣列"), 400
    try:
        ids = [int(i) for i in ids] if ids else None
    except (TypeError, ValueError):
        return jsonify(error="bookmark_ids 必須是整數陣列"), 400
    job_id = job_runner.start_classify_job(
        current_app._get_current_object(),
        dim_key=data.get("dim_key") or None,
        bookmark_ids=ids,
        only_missing=_bool(data.get("only_missing"), True),
        fetch_pages=_bool(data.get("fetch_pages"), False),
        overwrite_manual=_bool(data.get("overwrite_manual"), False),
        run_sync=bool(current_app.config.get("JOBS_RUN_SYNC")),
    )
    return jsonify(job_id=job_id)


@bp.get("/api/jobs")
def list_jobs():
    limit = request.args.get("limit", 20, type=int)
    return jsonify(jobs=job_runner.list_jobs(get_db(), max(1, min(limit, 200))))


@bp.get("/api/jobs/<job_id>")
def get_job(job_id):
    job = job_runner.get_job(get_db(), job_id)
    if not job:
        return jsonify(error="找不到工作"), 404
    return jsonify(job)


@bp.post("/api/jobs/<job_id>/cancel")
def cancel(job_id):
    if not job_runner.cancel_job(current_app.config["DATABASE"], job_id):
        return jsonify(error="找不到工作"), 404
    return jsonify(job_runner.get_job(get_db(), job_id))


@bp.get("/api/llm/test")
def llm_test():
    cfg = current_app.config
    info = {"backend": cfg.get("LLM_BACKEND"), "base_url": cfg.get("LLM_BASE_URL"),
            "model": cfg.get("LLM_MODEL")}
    try:
        client = get_llm_client(cfg)
        text = client.complete('請只回覆 JSON：{"ok": true}', temperature=0.0, max_tokens=32)
    except LLMError as e:
        return jsonify(ok=False, error=str(e), **info)
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, error=f"{type(e).__name__}: {e}", **info)
    return jsonify(ok=True, reply=(text or "")[:500], **info)
