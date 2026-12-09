"""/history 「變更紀錄」 and /api/history/* — see docs/HISTORY.md."""
from flask import Blueprint, jsonify, render_template, request

from ..db import get_db
from ..schema_store import load_schema
from ..services import history

bp = Blueprint("history", __name__)


def _int(v, default=None):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


@bp.get("/history")
def history_page():
    return render_template("history.html", schema=load_schema(), actors=history.ACTOR_LABELS)


@bp.get("/api/history/batches")
def batches():
    a = request.args
    limit = max(1, min(_int(a.get("limit"), 50), 500))
    page = max(1, _int(a.get("page"), 1))
    data = history.list_batches(
        get_db(), dim=a.get("dim") or None, bookmark=a.get("bookmark") or None,
        actor=a.get("actor") or None, date_from=a.get("from") or None, date_to=a.get("to") or None,
        show_reverted=a.get("show_reverted", "1") not in ("0", "false", ""),
        limit=limit, offset=(page - 1) * limit)
    data.update(page=page, limit=limit)
    return jsonify(data)


@bp.get("/api/history/batches/<int:batch_id>")
def batch(batch_id):
    b = history.get_batch(get_db(), batch_id, bookmark_id=_int(request.args.get("bookmark")),
                          dim=request.args.get("dim") or None)
    if b is None:
        return jsonify(error="找不到這批變更"), 404
    return jsonify(b)


@bp.get("/api/history/schema/<int:entry_id>")
def schema_snapshot(entry_id):
    s = history.get_schema_snapshot(get_db(), entry_id)
    if s is None:
        return jsonify(error="找不到這個標籤定義版本"), 404
    return jsonify(s)


def _target(data):
    ids = data.get("entry_ids")
    bid = data.get("batch_id")
    if ids:
        if not isinstance(ids, list):
            raise ValueError("entry_ids 必須是陣列")
        return [int(i) for i in ids], None
    if bid is not None:
        return None, int(bid)
    raise ValueError("請指定 entry_ids 或 batch_id")


@bp.post("/api/history/restore/preview")
def restore_preview():
    data = request.get_json(silent=True) or {}
    try:
        ids, bid = _target(data)
    except (TypeError, ValueError) as e:
        return jsonify(error=str(e)), 400
    plan = history.plan_restore(get_db(), ids, bid)
    plan.pop("_items", None)
    return jsonify(plan)


@bp.post("/api/history/restore")
def restore():
    data = request.get_json(silent=True) or {}
    try:
        ids, bid = _target(data)
        res = history.restore(get_db(), ids, bid, force_conflicts=bool(data.get("force_conflicts")))
    except (TypeError, ValueError) as e:
        return jsonify(error=str(e)), 400
    return jsonify(res)


@bp.post("/api/history/purge")
def purge():
    data = request.get_json(silent=True) or {}
    days = max(1, _int(data.get("days"), 90))
    return jsonify(deleted_batches=history.purge_older_than(get_db(), days))
