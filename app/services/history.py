"""Change history: every tag / bookmark / schema mutation, grouped in batches,
with selective, conflict-aware restore (docs/HISTORY.md).

Recording is central: the write helpers in ``services/tags.py`` call
:func:`log_tag` for every real change (no-ops are skipped).  Callers open a
batch with ``with history.batch(db, actor, title): ...``; the active batch id
rides on the connection (``db.history_batch``).  A write outside any batch
gets an implicit one-entry batch (actor ``system``) so nothing is lost.

Restore never runs blindly: :func:`plan_restore` compares each entry's
``new_*`` state with the cell as it is now.  A cell changed again later is a
*conflict* and is only overwritten when the caller passes
``force_conflicts=True``.  A restore is itself a batch (actor ``restore``), so
it can be restored too.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from ..db import now_iso

ACTOR_LABELS = {
    "manual": "手動",
    "ai_job": "AI 工作",
    "rules": "規則",
    "schema_apply": "標籤定義",
    "reimport": "回匯",
    "restore": "還原",
    "delete": "刪除",
    "import": "匯入",
    "unlock": "解除鎖定",
    "lock": "鎖定",
    "system": "其他",
}
MANUAL_GROUP_SECONDS = 60
CELL_FIELDS = ("value", "source", "locked", "rule_id", "confidence")


# --------------------------------------------------------------- batches
def _active(db):
    return getattr(db, "history_batch", None)


def _set_active(db, bid):
    try:
        db.history_batch = bid
    except AttributeError:   # plain sqlite3.Connection (not created by db.connect)
        pass


def create_batch(db, actor: str, title: str, job_id=None, note=None) -> int:
    cur = db.execute("INSERT INTO change_batches(ts, actor, title, job_id, count, note) "
                     "VALUES (?,?,?,?,0,?)", (now_iso(), actor, title, job_id, note))
    return cur.lastrowid


def _recent_manual_batch(db, seconds):
    row = db.execute("SELECT id, actor FROM change_batches ORDER BY id DESC LIMIT 1").fetchone()
    if not row or row["actor"] != "manual":
        return None
    last = db.execute("SELECT MAX(ts) AS ts, COUNT(reverted_by) AS rv FROM change_log "
                      "WHERE batch_id=?", (row["id"],)).fetchone()
    if not last or not last["ts"] or last["rv"]:
        return None
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(last["ts"])
    except ValueError:
        return None
    return row["id"] if age.total_seconds() <= seconds else None


def finalize_batch(db, bid) -> int:
    n = db.execute("SELECT COUNT(*) FROM change_log WHERE batch_id=?", (bid,)).fetchone()[0]
    if n == 0:
        db.execute("DELETE FROM change_batches WHERE id=?", (bid,))
    else:
        db.execute("UPDATE change_batches SET count=? WHERE id=?", (n, bid))
    return n


@contextmanager
def batch(db, actor: str, title: str, job_id=None, note=None, *, group_seconds=None,
          commit=False):
    """Group the mutations made inside the block into one batch.

    Nested use joins the outer batch.  An empty batch is deleted at the end.
    ``group_seconds`` (manual edits): reuse the newest batch when it is a
    ``manual`` batch whose last change is that recent.
    """
    outer = _active(db)
    if outer is not None:
        yield outer
        return
    bid = _recent_manual_batch(db, group_seconds) if group_seconds else None
    if bid is None:
        bid = create_batch(db, actor, title, job_id, note)
    _set_active(db, bid)
    try:
        yield bid
    finally:
        _set_active(db, None)
        try:
            finalize_batch(db, bid)
            if commit:
                db.commit()
        except Exception:  # noqa: BLE001 - never mask the caller's error
            pass


def _batch_for_write(db) -> int:
    bid = _active(db)
    if bid is None:
        bid = create_batch(db, "system", "其他變更")
        db.execute("UPDATE change_batches SET count=count+1 WHERE id=?", (bid,))
    return bid


# --------------------------------------------------------------- logging
def same_cell(a: dict | None, b: dict | None) -> bool:
    """True when two cell states are equal for history purposes
    (value, source, lock, rule id; confidence alone does not count)."""
    if not a or not b:
        return not a and not b
    return (a.get("value") == b.get("value") and a.get("source") == b.get("source")
            and int(bool(a.get("locked"))) == int(bool(b.get("locked")))
            and (a.get("rule_id") or None) == (b.get("rule_id") or None))


def log_tag(db, bookmark_id, dim_key, old: dict | None, new: dict | None) -> bool:
    if same_cell(old, new):
        return False
    o, n = old or {}, new or {}
    db.execute(
        "INSERT INTO change_log(batch_id, ts, kind, bookmark_id, dim_key, "
        "old_value, old_source, old_locked, old_rule_id, old_confidence, "
        "new_value, new_source, new_locked, new_rule_id, new_confidence) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (_batch_for_write(db), now_iso(), "tag", int(bookmark_id), dim_key,
         o.get("value"), o.get("source"), _lk(old), o.get("rule_id"), o.get("confidence"),
         n.get("value"), n.get("source"), _lk(new), n.get("rule_id"), n.get("confidence")))
    return True


def _lk(cell):
    return None if not cell else int(bool(cell.get("locked")))


def bookmark_snapshot(db, bookmark_id) -> dict | None:
    row = db.execute("SELECT * FROM bookmarks WHERE id=?", (int(bookmark_id),)).fetchone()
    if not row:
        return None
    tags = {r["dim_key"]: {"value": r["value"], "source": r["source"],
                           "confidence": r["confidence"], "updated_at": r["updated_at"],
                           "rule_id": r["rule_id"], "locked": r["locked"]}
            for r in db.execute("SELECT * FROM tags WHERE bookmark_id=?", (int(bookmark_id),))}
    return {"bookmark": dict(row), "tags": tags}


def _log_bookmark(db, bookmark_id, old_snap, new_snap):
    db.execute("INSERT INTO change_log(batch_id, ts, kind, bookmark_id, old_value, new_value) "
               "VALUES (?,?,?,?,?,?)",
               (_batch_for_write(db), now_iso(), "bookmark", int(bookmark_id),
                json.dumps(old_snap, ensure_ascii=False) if old_snap else None,
                json.dumps(new_snap, ensure_ascii=False) if new_snap else None))


def delete_bookmarks(db, ids) -> int:
    """Delete bookmarks (and their tags), logging a restorable snapshot of each."""
    n = 0
    for bid in ids:
        snap = bookmark_snapshot(db, bid)
        if not snap:
            continue
        _log_bookmark(db, bid, snap, None)
        db.execute("DELETE FROM tags WHERE bookmark_id=?", (int(bid),))
        n += db.execute("DELETE FROM bookmarks WHERE id=?", (int(bid),)).rowcount
    return n


def delete_all_bookmarks(db) -> int:
    ids = [r[0] for r in db.execute("SELECT id FROM bookmarks ORDER BY id")]
    return delete_bookmarks(db, ids)


def log_schema(db, old_schema: dict | None, new_schema: dict | None) -> bool:
    o = json.dumps(old_schema, ensure_ascii=False, sort_keys=True) if old_schema else None
    n = json.dumps(new_schema, ensure_ascii=False, sort_keys=True) if new_schema else None
    if o == n:
        return False
    db.execute("INSERT INTO change_log(batch_id, ts, kind, old_value, new_value) VALUES (?,?,?,?,?)",
               (_batch_for_write(db), now_iso(), "schema",
                json.dumps(old_schema, ensure_ascii=False) if old_schema else None,
                json.dumps(new_schema, ensure_ascii=False) if new_schema else None))
    return True


# --------------------------------------------------------------- reading
def _cell_from(row, prefix):
    if row[f"{prefix}value"] is None:
        return None
    return {"value": row[f"{prefix}value"], "source": row[f"{prefix}source"],
            "locked": bool(row[f"{prefix}locked"]), "rule_id": row[f"{prefix}rule_id"],
            "confidence": row[f"{prefix}confidence"]}


def _current_cell(db, bid, dim):
    r = db.execute("SELECT value, source, locked, rule_id, confidence FROM tags "
                   "WHERE bookmark_id=? AND dim_key=?", (bid, dim)).fetchone()
    return None if not r else {"value": r["value"], "source": r["source"], "locked": bool(r["locked"]),
                               "rule_id": r["rule_id"], "confidence": r["confidence"]}


def _bm_exists(db, bid):
    return db.execute("SELECT 1 FROM bookmarks WHERE id=?", (bid,)).fetchone() is not None


def list_batches(db, *, dim=None, bookmark=None, actor=None, date_from=None, date_to=None,
                 show_reverted=True, limit=50, offset=0) -> dict:
    where, params = [], []
    if actor:
        where.append("b.actor=?")
        params.append(actor)
    if date_from:
        where.append("b.ts >= ?")
        params.append(date_from)
    if date_to:
        where.append("b.ts < ?")
        params.append(_next_day(date_to))
    if dim:
        where.append("EXISTS (SELECT 1 FROM change_log c WHERE c.batch_id=b.id AND c.dim_key=?)")
        params.append(dim)
    if bookmark not in (None, ""):
        bm = str(bookmark).strip()
        if bm.isdigit():
            where.append("EXISTS (SELECT 1 FROM change_log c WHERE c.batch_id=b.id AND c.bookmark_id=?)")
            params.append(int(bm))
        else:
            like = f"%{bm}%"
            where.append("EXISTS (SELECT 1 FROM change_log c LEFT JOIN bookmarks k ON k.id=c.bookmark_id "
                         "WHERE c.batch_id=b.id AND (k.title LIKE ? OR k.url LIKE ? OR "
                         "(c.kind='bookmark' AND (c.old_value LIKE ? OR c.new_value LIKE ?))))")
            params += [like, like, like, like]
    stats = ("(SELECT COUNT(*) FROM change_log c WHERE c.batch_id=b.id) AS n, "
             "(SELECT COUNT(*) FROM change_log c WHERE c.batch_id=b.id AND c.reverted_by IS NOT NULL) AS n_reverted")
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    sql = f"SELECT * FROM (SELECT b.*, {stats} FROM change_batches b{wsql}) x"
    if not show_reverted:
        sql += " WHERE x.n_reverted < x.n"
    total = db.execute(f"SELECT COUNT(*) FROM ({sql})", params).fetchone()[0]
    rows = db.execute(sql + " ORDER BY x.id DESC LIMIT ? OFFSET ?",
                      params + [int(limit), int(offset)]).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["count"] = d.pop("n")
        d["actor_label"] = ACTOR_LABELS.get(d["actor"], d["actor"])
        d["status"] = ("reverted" if d["count"] and d["n_reverted"] == d["count"]
                       else "partial" if d["n_reverted"] else "")
        kinds = db.execute("SELECT kind, COUNT(*) FROM change_log WHERE batch_id=? GROUP BY kind",
                           (d["id"],)).fetchall()
        d["kinds"] = {k[0]: k[1] for k in kinds}
        out.append(d)
    return {"batches": out, "total": total}


def _next_day(d: str) -> str:
    try:
        return (datetime.fromisoformat(d[:10]) + timedelta(days=1)).date().isoformat()
    except ValueError:
        return d


def _bookmark_titles(db, ids):
    ids = [i for i in ids if i is not None]
    out = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for r in db.execute(f"SELECT id, title, url FROM bookmarks WHERE id IN ({','.join('?' * len(chunk))})",
                            chunk):
            out[r["id"]] = {"title": r["title"] or r["url"], "url": r["url"]}
    return out


def entry_to_dict(db, row, titles=None) -> dict:
    d = {"id": row["id"], "batch_id": row["batch_id"], "ts": row["ts"], "kind": row["kind"],
         "bookmark_id": row["bookmark_id"], "dim_key": row["dim_key"],
         "reverted_by": row["reverted_by"]}
    t = (titles or {}).get(row["bookmark_id"])
    if row["kind"] == "tag":
        d["old"] = _cell_from(row, "old_")
        d["new"] = _cell_from(row, "new_")
        cur = _current_cell(db, row["bookmark_id"], row["dim_key"])
        d["current"] = cur
        d["conflict"] = not same_cell(cur, d["new"])
        d["bookmark_exists"] = t is not None
    elif row["kind"] == "bookmark":
        old = json.loads(row["old_value"]) if row["old_value"] else None
        new = json.loads(row["new_value"]) if row["new_value"] else None
        snap = old or new or {}
        bm = snap.get("bookmark") or {}
        if t is None:
            t = {"title": bm.get("title") or bm.get("url"), "url": bm.get("url")}
        d["action"] = "deleted" if old else "restored"
        d["n_tags"] = len(snap.get("tags") or {})
        exists = _bm_exists(db, row["bookmark_id"])
        d["conflict"] = exists if old else not exists
    else:  # schema
        d["action"] = "schema"
        d["has_old"] = row["old_value"] is not None
        d["conflict"] = False
    d["title"] = (t or {}).get("title")
    d["url"] = (t or {}).get("url")
    return d


def get_batch(db, batch_id, *, bookmark_id=None, dim=None) -> dict | None:
    b = db.execute("SELECT * FROM change_batches WHERE id=?", (int(batch_id),)).fetchone()
    if not b:
        return None
    sql, params = "SELECT * FROM change_log WHERE batch_id=?", [int(batch_id)]
    if bookmark_id:
        sql += " AND bookmark_id=?"
        params.append(int(bookmark_id))
    if dim:
        sql += " AND dim_key=?"
        params.append(dim)
    rows = db.execute(sql + " ORDER BY id", params).fetchall()
    titles = _bookmark_titles(db, list({r["bookmark_id"] for r in rows}))
    d = dict(b)
    d["actor_label"] = ACTOR_LABELS.get(d["actor"], d["actor"])
    d["entries"] = [entry_to_dict(db, r, titles) for r in rows]
    return d


def get_schema_snapshot(db, entry_id) -> dict | None:
    r = db.execute("SELECT * FROM change_log WHERE id=? AND kind='schema'", (int(entry_id),)).fetchone()
    if not r:
        return None
    return {"id": r["id"], "batch_id": r["batch_id"], "ts": r["ts"],
            "old": json.loads(r["old_value"]) if r["old_value"] else None,
            "new": json.loads(r["new_value"]) if r["new_value"] else None}


# --------------------------------------------------------------- restore
def _load_entries(db, entry_ids=None, batch_id=None):
    if batch_id is not None:
        return db.execute("SELECT * FROM change_log WHERE batch_id=? ORDER BY id DESC",
                          (int(batch_id),)).fetchall()
    ids = [int(i) for i in entry_ids or []]
    rows = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        rows += db.execute(f"SELECT * FROM change_log WHERE id IN ({','.join('?' * len(chunk))})",
                           chunk).fetchall()
    rows.sort(key=lambda r: r["id"], reverse=True)
    return rows


def plan_restore(db, entry_ids=None, batch_id=None) -> dict:
    """Dry run.  Each entry gets a status:
    ``ok`` (will be restored), ``conflict`` (changed again later; needs force),
    ``reverted`` (already undone), ``missing`` (bookmark gone / id taken),
    ``schema`` (restore through the 標籤定義 page)."""
    rows = _load_entries(db, entry_ids, batch_id)
    cells: dict = {}
    exists: dict = {}
    items = []
    titles = _bookmark_titles(db, list({r["bookmark_id"] for r in rows}))
    for r in rows:
        it = {"entry": r, "id": r["id"]}
        if r["reverted_by"] is not None:
            it["status"] = "reverted"
        elif r["kind"] == "schema":
            it["status"] = "schema"
        elif r["kind"] == "tag":
            bid, dim = r["bookmark_id"], r["dim_key"]
            if bid not in exists:
                exists[bid] = _bm_exists(db, bid)
            key = (bid, dim)
            if key not in cells:
                cells[key] = _current_cell(db, bid, dim)
            new, old = _cell_from(r, "new_"), _cell_from(r, "old_")
            if not exists[bid]:
                it["status"] = "missing"
            else:
                it["status"] = "ok" if same_cell(cells[key], new) else "conflict"
                it["current"] = cells[key]
                cells[key] = old
        else:  # bookmark
            bid = r["bookmark_id"]
            if bid not in exists:
                exists[bid] = _bm_exists(db, bid)
            if r["old_value"]:       # a deletion: restoring re-inserts it
                it["status"] = "missing" if exists[bid] else "ok"
                exists[bid] = True
            else:                    # a re-insert: restoring deletes it again
                it["status"] = "ok" if exists[bid] else "missing"
                exists[bid] = False
        items.append(it)
    counts: dict = {}
    for it in items:
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    out = []
    for it in items:
        d = entry_to_dict(db, it["entry"], titles)
        d["status"] = it["status"]
        out.append(d)
    return {"counts": counts, "entries": out, "_items": items}


def restore(db, entry_ids=None, batch_id=None, *, force_conflicts=False) -> dict:
    from . import tags as tagsvc   # lazy: tags imports this module
    plan = plan_restore(db, entry_ids, batch_id)
    todo = [it for it in plan["_items"]
            if it["status"] == "ok" or (it["status"] == "conflict" and force_conflicts)]
    skipped = {k: v for k, v in plan["counts"].items() if k != "ok"}
    if force_conflicts:
        skipped.pop("conflict", None)
    if not todo:
        return {"restored": 0, "skipped": skipped, "batch_id": None}
    src_batches = sorted({it["entry"]["batch_id"] for it in todo})
    titles = [r["title"] for r in db.execute(
        f"SELECT title FROM change_batches WHERE id IN ({','.join('?' * len(src_batches))}) ORDER BY id",
        src_batches)]
    title = "還原：" + (titles[0] if len(titles) == 1 else f"{titles[0]} 等 {len(titles)} 批")
    if batch_id is None:
        title += f"（{len(todo)} 項）"
    try:
        with batch(db, "restore", title) as rb:
            for it in todo:   # newest first
                r = it["entry"]
                if r["kind"] == "tag":
                    tagsvc.write_cell(db, r["bookmark_id"], r["dim_key"], _cell_from(r, "old_"),
                                      commit=False)
                elif r["old_value"]:
                    _reinsert_bookmark(db, json.loads(r["old_value"]))
                else:
                    delete_bookmarks(db, [r["bookmark_id"]])
                db.execute("UPDATE change_log SET reverted_by=? WHERE id=?", (rb, r["id"]))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"restored": len(todo), "skipped": skipped, "batch_id": rb}


def _reinsert_bookmark(db, snap):
    b = snap["bookmark"]
    cols = [c for c in ("id", "url", "title", "folder", "account", "added_at", "modified_at",
                        "page_summary", "created_at") if c in b]
    cur = db.execute(f"INSERT OR IGNORE INTO bookmarks({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                     [b[c] for c in cols])
    if not cur.rowcount:
        raise ValueError(f"無法還原書籤 #{b.get('id')}：網址與帳號已存在於另一筆書籤")
    for dim, t in (snap.get("tags") or {}).items():
        db.execute("INSERT INTO tags(bookmark_id, dim_key, value, source, confidence, updated_at, "
                   "rule_id, locked) VALUES (?,?,?,?,?,?,?,?)",
                   (b["id"], dim, t["value"], t.get("source") or "manual", t.get("confidence"),
                    t.get("updated_at") or now_iso(), t.get("rule_id"), int(t.get("locked") or 0)))
    _log_bookmark(db, b["id"], None, snap)


def purge_older_than(db, days=90) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=int(days))).replace(microsecond=0).isoformat()
    ids = [r[0] for r in db.execute("SELECT id FROM change_batches WHERE ts < ?", (cutoff,))]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ",".join("?" * len(chunk))
        db.execute(f"DELETE FROM change_log WHERE batch_id IN ({ph})", chunk)
        db.execute(f"DELETE FROM change_batches WHERE id IN ({ph})", chunk)
    db.commit()
    return len(ids)


def batch_for_job(db, job_id):
    r = db.execute("SELECT id, title, count FROM change_batches WHERE job_id=? ORDER BY id DESC LIMIT 1",
                   (job_id,)).fetchone()
    return dict(r) if r else None
