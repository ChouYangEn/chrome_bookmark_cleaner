"""Background classification jobs, persisted in the ``jobs`` table.

One worker thread processes queued jobs one at a time. Each job opens its own
sqlite connection via ``db.connect(path)``. Cancellation is a flag checked
before every item.

LLM failure policy (LLMOP INTEGRATION_GUIDE 2.5 / 2.6), by ``LLMError.kind_hint``:

* auth, link_changed, trust, bad_request -> stop at once with the real cause
  (``context_length_exceeded`` only skips that item);
* rate / quota -> wait ``retry_after`` when it is <= MAX_WAIT seconds and retry the item,
  otherwise stop ("額度暫時用完，約 N 分鐘後恢復");
* offline / server -> retry the item TRANSIENT_RETRIES times, LLM_RETRY_DELAY seconds apart,
  then stop;
* timeout / unknown -> count as an item error and go on; stop after ABORT_AFTER in a row.

A stopped job keeps ``failure`` (JSON) and its unfinished items: the UI offers "重試" and
"改用<備援來源>重跑" (POST /api/jobs/<id>/retry), which resume. The job never switches
source silently; with ``auto_fallback`` on it switches to the next ``allow_as_fallback``
source automatically, except for ``trust`` errors, and says so in ``note``.
"""
import json
import queue
import threading
import time
import uuid

from .. import db as dbmod
from ..llm.base import LLMError
from ..schema_store import load_schema
from . import classifier, llm_runtime, llm_settings, page_fetch, tags

ABORT_AFTER = 3          # stop when the first N calls fail, or N item errors in a row
MAX_ERRORS_KEPT = 5
MAX_WAIT = 60            # seconds we are willing to wait for a rate / quota window
MAX_WAITS_PER_ITEM = 3
TRANSIENT_RETRIES = 2    # offline / server
STOP_KINDS = {"auth", "link_changed", "trust", "bad_request"}
WAIT_KINDS = {"rate", "quota"}
RETRY_KINDS = {"offline", "server"}

_queue: "queue.Queue[tuple]" = queue.Queue()
_worker = None
_worker_lock = threading.Lock()
_cancelled: set[str] = set()


# ------------------------------------------------------------------ public API
def start_classify_job(app, dim_key=None, bookmark_ids=None, only_missing=True,
                       fetch_pages=False, overwrite_manual=False, *, run_sync=False,
                       client=None, source=None, skip_items=0, retry_of=None) -> str:
    """Create a classify job and queue it (or run it inline with run_sync=True).

    ``app`` may be a Flask app or a config mapping. ``client`` overrides the
    LLM client (tests). ``source`` is an LLM source name/id (None = primary source).
    ``skip_items`` skips the first N items (resume of a stopped job that re-ran
    everything, see retry_job)."""
    config = dict(app.config) if hasattr(app, "config") else dict(app)
    params = {
        "dim_key": dim_key or None,
        "bookmark_ids": [int(i) for i in bookmark_ids] if bookmark_ids else None,
        "only_missing": bool(only_missing),
        "fetch_pages": bool(fetch_pages),
        "overwrite_manual": bool(overwrite_manual),
        "source": source or None,
        "skip_items": max(0, int(skip_items or 0)),
    }
    if retry_of:
        params["retry_of"] = retry_of
    job_id = uuid.uuid4().hex[:12]
    conn = dbmod.connect(config["DATABASE"])
    try:
        conn.execute(
            "INSERT INTO jobs(id, kind, params, status, total, done, created_at, source) "
            "VALUES (?, 'classify', ?, 'queued', 0, 0, ?, ?)",
            (job_id, json.dumps(params, ensure_ascii=False), dbmod.now_iso(), source or None))
        conn.commit()
    finally:
        conn.close()
    if run_sync:
        _run_job(job_id, config, params, client)
    else:
        _ensure_worker()
        _queue.put((job_id, config, params, client))
    return job_id


def retry_job(app, job_id: str, source=None, *, run_sync=False) -> str:
    """Re-run a stopped job on the same (or another, explicitly chosen) source.

    The unfinished items remain: only_missing jobs simply resume; jobs that re-ran every
    item skip the items the stopped job already finished."""
    config = dict(app.config) if hasattr(app, "config") else dict(app)
    conn = dbmod.connect(config["DATABASE"])
    try:
        old = get_job(conn, job_id)
    finally:
        conn.close()
    if not old:
        raise KeyError(job_id)
    p = old.get("params") if isinstance(old.get("params"), dict) else {}
    skip = int(p.get("skip_items") or 0)
    if not p.get("only_missing"):
        skip += int(old.get("done") or 0)
    return start_classify_job(
        app, dim_key=p.get("dim_key"), bookmark_ids=p.get("bookmark_ids"),
        only_missing=p.get("only_missing", True), fetch_pages=p.get("fetch_pages", False),
        overwrite_manual=p.get("overwrite_manual", False), run_sync=run_sync,
        source=source or old.get("source") or p.get("source"), skip_items=skip, retry_of=job_id)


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
    for k, default in (("params", "{}"), ("failure", None)):
        try:
            d[k] = json.loads(d[k]) if d.get(k) else (json.loads(default) if default else None)
        except (ValueError, TypeError):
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


class _Stop(Exception):
    """Internal: the job must stop on this LLM error (after fallback was considered)."""

    def __init__(self, err):
        super().__init__(str(err))
        self.err = err


def _sleep(conn, job_id, seconds) -> bool:
    """Sleep in small steps; False when the job was cancelled meanwhile."""
    end = time.monotonic() + max(0.0, float(seconds))
    while True:
        if _is_cancelled(conn, job_id):
            return False
        left = end - time.monotonic()
        if left <= 0:
            return True
        time.sleep(min(0.5, left))


def _note(conn, job_id, text):
    conn.execute("UPDATE jobs SET note=? WHERE id=?", (text, job_id))
    conn.commit()


def _run_job(job_id, config, params, client=None):
    conn = dbmod.connect(config["DATABASE"])
    errors: list[str] = []
    n_err = n_unparsed = n_ok = 0
    own_client = client is None
    try:
        if _is_cancelled(conn, job_id):
            return
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (job_id,))
        conn.commit()
        settings = llm_settings.load(config)
        src_name = params.get("source") or None
        try:
            schema = load_schema(config["SCHEMA_PATH"])
            items = _build_items(conn, schema, params)
            skip = int(params.get("skip_items") or 0)
            if skip:
                items = items[skip:]
            if own_client:
                client, src = llm_runtime.build_client(config, src_name)
                src_name = src["name"]
        except LLMError as e:
            _fail(conn, job_id, e, src_name or "", "無法開始工作：", errors, n_err, n_unparsed)
            return
        except Exception as e:  # noqa: BLE001
            _finish(conn, job_id, "failed", f"無法開始工作: {e}")
            return
        tried = [src_name] if src_name else []
        conn.execute("UPDATE jobs SET total=?, source=? WHERE id=?", (len(items), src_name, job_id))
        conn.commit()

        def on_retry(attempt, tokens):
            _note(conn, job_id, f"模型沒回出字，正在用更大的上限重試（第 {attempt} 次，max_tokens={tokens}）")
        if hasattr(client, "on_retry"):
            client.on_retry = on_retry

        retry_delay = float(config.get("LLM_RETRY_DELAY", 3) or 0)
        calls = 0
        consecutive = 0
        waits = transient = 0
        summaries: dict[int, str | None] = {}
        i = 0
        while i < len(items):
            b, d = items[i]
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
                try:
                    value, conf = classifier.classify(client, d, b, summary, raise_errors=True)
                except LLMError as e:
                    kind = e.kind_hint
                    if e.code == "context_length_exceeded" or kind not in STOP_KINDS | WAIT_KINDS | RETRY_KINDS:
                        # item-level problem (timeout / unknown / too long input): note it, go on
                        n_err += 1
                        errors.append(f"#{b['id']} {d['key']}: {e}")
                        del errors[:-MAX_ERRORS_KEPT]
                        consecutive += 1
                        if (n_ok + n_unparsed == 0 and calls >= ABORT_AFTER) or consecutive >= ABORT_AFTER:
                            raise _Stop(LLMError(f"連續 {ABORT_AFTER} 次呼叫 LLM 失敗，已停止：{e.message or e}",
                                                 kind_hint=kind, code=e.code, status=e.status,
                                                 timeout_cause=e.timeout_cause)) from e
                        i += 1
                        waits = transient = 0
                        conn.execute("UPDATE jobs SET done=? WHERE id=?", (i, job_id))
                        conn.commit()
                        continue
                    if kind in WAIT_KINDS and e.retry_after is not None and e.retry_after <= MAX_WAIT \
                            and waits < MAX_WAITS_PER_ITEM:
                        waits += 1
                        _note(conn, job_id, f"額度暫時用完，等 {e.retry_after:.0f} 秒後自動重試")
                        if not _sleep(conn, job_id, e.retry_after):
                            continue  # cancelled: handled at the top of the loop
                        _note(conn, job_id, None)
                        continue
                    if kind in RETRY_KINDS and transient < TRANSIENT_RETRIES:
                        transient += 1
                        _note(conn, job_id, f"{e.message or e}；{retry_delay:.0f} 秒後重試（第 {transient} 次）")
                        _sleep(conn, job_id, retry_delay)
                        continue
                    raise _Stop(e) from e
            except _Stop as stop:
                e = stop.err
                nxt = None
                if own_client and settings.get("auto_fallback") and e.kind_hint != "trust":
                    for cand in llm_settings.fallback_candidates(settings, exclude=tried):
                        tried.append(cand["name"])
                        try:
                            new_client, new_src = llm_runtime.build_client(config, cand["id"])
                        except LLMError:
                            continue
                        nxt = (new_client, new_src)
                        break
                if nxt is None:
                    conn.execute("UPDATE jobs SET done=? WHERE id=?", (i, job_id))
                    _fail(conn, job_id, e, src_name or "", "", errors, n_err, n_unparsed)
                    return
                llm_runtime.close_client(client)
                prev, (client, new_src) = src_name, nxt
                src_name = new_src["name"]
                if hasattr(client, "on_retry"):
                    client.on_retry = on_retry
                consecutive = waits = transient = 0
                conn.execute("UPDATE jobs SET source=?, note=? WHERE id=?",
                             (src_name, f"「{prev}」失敗（{e.message or e}），已依設定自動改用「{src_name}」", job_id))
                conn.commit()
                continue
            # success (value may be None = could not parse the answer)
            consecutive = waits = transient = 0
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
            i += 1
            conn.execute("UPDATE jobs SET done=?, note=CASE WHEN note LIKE '模型沒回出字%' THEN NULL ELSE note END "
                         "WHERE id=?", (i, job_id))
            conn.commit()
        _finish(conn, job_id, "done", _err_text(errors, n_err, n_unparsed))
    finally:
        _cancelled.discard(job_id)
        if own_client:
            llm_runtime.close_client(client)
        conn.close()


def _fail(conn, job_id, err: LLMError, source_name, prefix, errors, n_err, n_unparsed):
    """Stop the job on an LLM error, keeping the real cause for the UI."""
    who = f"「{source_name}」" if source_name else "LLM "
    text = f"{prefix}{who}失敗：{err.message or err}"
    extra = _err_text(errors, n_err, n_unparsed)
    if extra:
        text += "\n" + extra
    failure = err.to_dict() if hasattr(err, "to_dict") else {"kind_hint": "unknown", "message": str(err)}
    failure["source"] = source_name
    conn.execute("UPDATE jobs SET status='failed', error=?, failure=?, note=NULL, finished_at=? WHERE id=?",
                 (text, json.dumps(failure, ensure_ascii=False), dbmod.now_iso(), job_id))
    conn.commit()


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
