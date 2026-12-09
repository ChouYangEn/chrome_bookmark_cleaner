"""Background classification jobs, persisted in the ``jobs`` table.

One worker thread processes queued jobs one at a time. Each job opens its own
sqlite connection via ``db.connect(path)``. Cancellation is a flag checked
before every item.
"""
import json
import queue
import threading
import uuid

from .. import db as dbmod
from ..llm import get_llm_client
from ..llm.base import LLMConnectionError, LLMError
from ..schema_store import load_schema
from . import classifier, page_fetch, tags

ABORT_AFTER = 3          # abort when the first N calls fail, or N consecutive connection errors
MAX_ERRORS_KEPT = 5

_queue: "queue.Queue[tuple]" = queue.Queue()
_worker = None
_worker_lock = threading.Lock()
_cancelled: set[str] = set()


# ------------------------------------------------------------------ public API
def start_classify_job(app, dim_key=None, bookmark_ids=None, only_missing=True,
                       fetch_pages=False, overwrite_manual=False, *, run_sync=False,
                       client=None) -> str:
    """Create a classify job and queue it (or run it inline with run_sync=True).

    ``app`` may be a Flask app or a config mapping. ``client`` overrides the
    LLM client (tests)."""
    config = dict(app.config) if hasattr(app, "config") else dict(app)
    params = {
        "dim_key": dim_key or None,
        "bookmark_ids": [int(i) for i in bookmark_ids] if bookmark_ids else None,
        "only_missing": bool(only_missing),
        "fetch_pages": bool(fetch_pages),
        "overwrite_manual": bool(overwrite_manual),
    }
    job_id = uuid.uuid4().hex[:12]
    conn = dbmod.connect(config["DATABASE"])
    try:
        conn.execute(
            "INSERT INTO jobs(id, kind, params, status, total, done, created_at) "
            "VALUES (?, 'classify', ?, 'queued', 0, 0, ?)",
            (job_id, json.dumps(params, ensure_ascii=False), dbmod.now_iso()))
        conn.commit()
    finally:
        conn.close()
    if run_sync:
        _run_job(job_id, config, params, client)
    else:
        _ensure_worker()
        _queue.put((job_id, config, params, client))
    return job_id


def cancel_job(db_path: str, job_id: str) -> bool:
    """Request cancellation. Queued jobs are cancelled at once; running jobs
    stop before their next item."""
    conn = dbmod.connect(db_path)
    try:
        row = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            return False
        if row["status"] in ("queued", "running"):
            _cancelled.add(job_id)
            if row["status"] == "queued":
                conn.execute("UPDATE jobs SET status='cancelled', finished_at=? WHERE id=?",
                             (dbmod.now_iso(), job_id))
                conn.commit()
        return True
    finally:
        conn.close()


def get_job(conn, job_id: str):
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return job_to_dict(row) if row else None


def list_jobs(conn, limit=20):
    rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC, rowid DESC LIMIT ?",
                        (limit,)).fetchall()
    return [job_to_dict(r) for r in rows]


def job_to_dict(row) -> dict:
    d = dict(row)
    try:
        d["params"] = json.loads(d.get("params") or "{}")
    except ValueError:
        pass
    return d


def mark_stale_jobs(db_path: str):
    """Jobs left queued/running by a previous process can never finish."""
    conn = dbmod.connect(db_path)
    try:
        conn.execute("UPDATE jobs SET status='failed', error=COALESCE(error, '') || "
                     "'伺服器重新啟動，工作已中斷', finished_at=? "
                     "WHERE status IN ('queued', 'running')", (dbmod.now_iso(),))
        conn.commit()
    finally:
        conn.close()


# ------------------------------------------------------------------ internals
def _ensure_worker():
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_worker_loop, name="classify-worker", daemon=True)
            _worker.start()


def _worker_loop():
    while True:
        job_id, config, params, client = _queue.get()
        try:
            _run_job(job_id, config, params, client)
        except Exception:  # never let the worker die
            pass
        finally:
            _queue.task_done()


def _is_cancelled(conn, job_id):
    if job_id in _cancelled:
        return True
    row = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
    return bool(row and row["status"] == "cancelled")


def _build_items(conn, schema, params):
    dims = schema.get("dimensions", [])
    if params.get("dim_key"):
        dims = [d for d in dims if d["key"] == params["dim_key"]]
    if params.get("bookmark_ids"):
        ids = params["bookmark_ids"]
        rows = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows += conn.execute(
                f"SELECT * FROM bookmarks WHERE id IN ({','.join('?' * len(chunk))}) ORDER BY id",
                chunk).fetchall()
        bms = rows
        existing = tags.get_tags(conn, [b["id"] for b in bms])
    else:
        bms = conn.execute("SELECT * FROM bookmarks ORDER BY id").fetchall()
        existing = tags.get_tags(conn)
    items = []
    for b in bms:
        cur = existing.get(b["id"], {})
        for d in dims:
            t = cur.get(d["key"])
            if t:
                if t["source"] == "manual" and not params.get("overwrite_manual"):
                    continue
                if params.get("only_missing"):
                    continue
            items.append((b, d))
    return items


def _run_job(job_id, config, params, client=None):
    conn = dbmod.connect(config["DATABASE"])
    errors: list[str] = []
    n_err = n_unparsed = n_ok = 0
    try:
        if _is_cancelled(conn, job_id):
            return
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (job_id,))
        conn.commit()
        try:
            schema = load_schema(config["SCHEMA_PATH"])
            items = _build_items(conn, schema, params)
            client = client or get_llm_client(config)
        except Exception as e:  # noqa: BLE001
            _finish(conn, job_id, "failed", f"無法開始工作: {e}")
            return
        conn.execute("UPDATE jobs SET total=? WHERE id=?", (len(items), job_id))
        conn.commit()

        calls = 0
        consecutive_conn = 0
        summaries: dict[int, str | None] = {}
        for done, (b, d) in enumerate(items, start=1):
            if _is_cancelled(conn, job_id):
                _finish(conn, job_id, "cancelled", _err_text(errors, n_err, n_unparsed))
                return
            summary = b["page_summary"]
            if params.get("fetch_pages") and not summary:
                if b["id"] not in summaries:
                    summaries[b["id"]] = page_fetch.fetch_and_cache(conn, b["id"], b["url"])
                summary = summaries[b["id"]]
            calls += 1
            try:
                value, conf = classifier.classify(client, d, b, summary, raise_errors=True)
                consecutive_conn = 0
                if value is None:
                    n_unparsed += 1
                else:
                    # re-check manual right before writing (user may have edited meanwhile)
                    if not params.get("overwrite_manual"):
                        row = conn.execute("SELECT source FROM tags WHERE bookmark_id=? AND dim_key=?",
                                           (b["id"], d["key"])).fetchone()
                        if row and row["source"] == "manual":
                            value = None
                    if value is not None:
                        tags.set_tag(conn, b["id"], d["key"], value, source="ai", confidence=conf)
                        n_ok += 1
            except LLMError as e:
                n_err += 1
                msg = f"#{b['id']} {d['key']}: {e}"
                errors.append(msg)
                del errors[:-MAX_ERRORS_KEPT]
                consecutive_conn = consecutive_conn + 1 if isinstance(e, LLMConnectionError) else 0
                if (n_ok + n_unparsed == 0 and calls >= ABORT_AFTER) or consecutive_conn >= ABORT_AFTER:
                    conn.execute("UPDATE jobs SET done=? WHERE id=?", (done, job_id))
                    _finish(conn, job_id, "failed",
                            f"連續 {ABORT_AFTER} 次呼叫 LLM 失敗，已停止: {e}")
                    return
            except Exception as e:  # noqa: BLE001 - unexpected per-item problem; keep going
                n_err += 1
                errors.append(f"#{b['id']} {d['key']}: {type(e).__name__}: {e}")
                del errors[:-MAX_ERRORS_KEPT]
            conn.execute("UPDATE jobs SET done=? WHERE id=?", (done, job_id))
            conn.commit()
        _finish(conn, job_id, "done", _err_text(errors, n_err, n_unparsed))
    finally:
        _cancelled.discard(job_id)
        conn.close()


def _err_text(errors, n_err, n_unparsed):
    parts = []
    if n_err:
        parts.append(f"{n_err} 筆 LLM 錯誤")
    if n_unparsed:
        parts.append(f"{n_unparsed} 筆無法解析回答")
    if not parts:
        return None
    text = "；".join(parts)
    if errors:
        text += "。最近錯誤：\n" + "\n".join(errors)
    return text


def _finish(conn, job_id, status, error=None):
    conn.execute("UPDATE jobs SET status=?, error=?, finished_at=? WHERE id=?",
                 (status, error, dbmod.now_iso(), job_id))
    conn.commit()
