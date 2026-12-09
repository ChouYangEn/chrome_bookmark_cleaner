"""/api/jobs* (Agent B). LLM endpoints live in blueprints/settings.py."""
from flask import Blueprint, current_app, jsonify, request

from ..db import get_db
from ..services import history, job_runner, llm_settings, rules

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
    resolvers = data.get("resolvers")
    if resolvers is not None:
        if isinstance(resolvers, str):
            resolvers = [resolvers]
        if not isinstance(resolvers, list) or not resolvers or \
                any(r not in rules.RESOLVERS for r in resolvers):
            return jsonify(error=f"resolvers 必須是 {list(rules.RESOLVERS)} 的子集合"), 400
    job_id = job_runner.start_classify_job(
        current_app._get_current_object(),
        dim_key=data.get("dim_key") or None,
        bookmark_ids=ids,
        only_missing=_bool(data.get("only_missing"), True),
        fetch_pages=_bool(data.get("fetch_pages"), False),
        overwrite_manual=_bool(data.get("overwrite_manual"), False),
        overwrite_locked=_bool(data.get("overwrite_locked"), False),
        resolvers=resolvers,
        lock=_bool(data.get("lock"), False),
        title=data.get("title") or None,
        run_sync=bool(current_app.config.get("JOBS_RUN_SYNC")),
        source=(data.get("source") or None),
    )
    return jsonify(job_id=job_id)


def _with_options(job):
    """Add what the UI needs to offer after a failure: retry + explicit fallback sources."""
    if job and job.get("status") == "failed" and job.get("failure"):
        settings = llm_settings.load(current_app.config)
        used = job.get("source") or (job.get("failure") or {}).get("source") or ""
        job["fallback_options"] = [s["name"] for s in llm_settings.fallback_candidates(settings, [used])]
        job["can_retry"] = True
    return job


@bp.get("/api/jobs")
def list_jobs():
    limit = request.args.get("limit", 20, type=int)
    return jsonify(jobs=job_runner.list_jobs(get_db(), max(1, min(limit, 200))))


@bp.get("/api/jobs/<job_id>")
def get_job(job_id):
    job = job_runner.get_job(get_db(), job_id)
    if not job:
        return jsonify(error="找不到工作"), 404
    job["batch"] = history.batch_for_job(get_db(), job_id)
    return jsonify(_with_options(job))


@bp.post("/api/jobs/<job_id>/retry")
def retry(job_id):
    """重試 (same source) or 改用<備援>重跑 (body {"source": name}); unfinished items remain."""
    data = request.get_json(silent=True) or {}
    source = data.get("source") or None
    if source and llm_settings.find_source(llm_settings.load(current_app.config), source) is None:
        return jsonify(error=f"找不到來源「{source}」"), 400
    try:
        new_id = job_runner.retry_job(current_app._get_current_object(), job_id, source,
                                      run_sync=bool(current_app.config.get("JOBS_RUN_SYNC")))
    except KeyError:
        return jsonify(error="找不到工作"), 404
    return jsonify(job_id=new_id)


@bp.post("/api/jobs/<job_id>/cancel")
def cancel(job_id):
    if not job_runner.cancel_job(current_app.config["DATABASE"], job_id):
        return jsonify(error="找不到工作"), 404
    return jsonify(job_runner.get_job(get_db(), job_id))
