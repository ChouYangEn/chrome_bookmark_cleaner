"""/ — the big bookmark table, plus /api/table* JSON endpoints."""
from __future__ import annotations

from urllib.parse import urlencode

from flask import Blueprint, jsonify, render_template, request

from ..db import get_db
from ..schema_store import load_schema
from ..services import history
from ..services import tags as tagsvc

bp = Blueprint("table", __name__)

PAGE_SIZES = [50, 100, 200, 500, 1000]
DEFAULT_PAGE_SIZE = 100
SORT_COLUMNS = {"id": "b.id", "title": "b.title COLLATE NOCASE", "url": "b.url",
                "folder": "b.folder COLLATE NOCASE", "account": "b.account",
                "added_at": "b.added_at"}
UNTAGGED = "__none__"   # per-dimension filter value meaning "(未標記)"
EMPTY_ACCOUNT = "__empty__"  # account filter value meaning "no account label"
SOURCE_FILTERS = {"manual": "含手動標記", "rule": "含規則標記", "ai": "含 AI 標記",
                  "default": "含預設值", "locked": "含鎖定格"}


def _int(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def parse_params(args, schema) -> dict:
    """Normalise query-string args into a filter/sort/page dict."""
    page_size = _int(args.get("page_size"), DEFAULT_PAGE_SIZE)
    if page_size <= 0:
        page_size = DEFAULT_PAGE_SIZE
    page_size = min(page_size, 5000)
    sort = args.get("sort", "id")
    if sort not in SORT_COLUMNS:
        sort = "id"
    direction = "desc" if args.get("dir", "asc").lower() == "desc" else "asc"
    dim_filters = {}
    for d in schema.get("dimensions", []):
        v = args.get(f"f_{d['key']}")
        if v:
            dim_filters[d["key"]] = v
    src = args.get("f_source")
    return {
        "source": src if src in SOURCE_FILTERS else "",
        "q": (args.get("q") or "").strip(),
        # None/"" = all accounts; "__empty__" = bookmarks imported without account
        "account": ("" if args.get("account") == EMPTY_ACCOUNT else (args.get("account") or None)),
        "folder": (args.get("folder") or "").strip(),
        "dim_filters": dim_filters,
        "sort": sort, "dir": direction,
        "page": max(1, _int(args.get("page"), 1)),
        "page_size": page_size,
    }


def query_bookmarks(db, p: dict) -> tuple[list[dict], int]:
    """Run a filtered, sorted, paginated bookmark query.  Returns (rows, total)."""
    where, params = [], []
    if p["q"]:
        like = f"%{p['q']}%"
        where.append("(b.title LIKE ? OR b.url LIKE ? OR b.folder LIKE ?)")
        params += [like, like, like]
    if p["account"] is not None:
        where.append("b.account = ?")
        params.append(p["account"])
    if p["folder"]:
        where.append("(b.folder = ? OR b.folder LIKE ?)")
        params += [p["folder"], p["folder"] + "/%"]
    if p.get("source") == "locked":
        where.append("EXISTS (SELECT 1 FROM tags t WHERE t.bookmark_id=b.id AND t.locked=1)")
    elif p.get("source"):
        where.append("EXISTS (SELECT 1 FROM tags t WHERE t.bookmark_id=b.id AND t.source=?)")
        params.append(p["source"])
    for dim, val in p["dim_filters"].items():
        if val == UNTAGGED:
            where.append("NOT EXISTS (SELECT 1 FROM tags t WHERE t.bookmark_id=b.id AND t.dim_key=?)")
            params.append(dim)
        else:
            where.append(
                "EXISTS (SELECT 1 FROM tags t WHERE t.bookmark_id=b.id AND t.dim_key=? AND "
                "(t.value = ? OR (t.value LIKE '[%' AND json_valid(t.value) AND "
                "EXISTS (SELECT 1 FROM json_each(t.value) j WHERE j.value = ?))))")
            params += [dim, val, val]
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    total = db.execute(f"SELECT COUNT(*) FROM bookmarks b{wsql}", params).fetchone()[0]
    order = SORT_COLUMNS[p["sort"]]
    nulls = "b.added_at IS NULL, " if p["sort"] == "added_at" else ""
    sql = (f"SELECT b.id, b.url, b.title, b.folder, b.account, b.added_at, b.modified_at, "
           f"b.page_summary FROM bookmarks b{wsql} ORDER BY {nulls}{order} {p['dir']}, b.id "
           f"LIMIT ? OFFSET ?")
    rows = db.execute(sql, params + [p["page_size"], (p["page"] - 1) * p["page_size"]]).fetchall()
    return [dict(r) for r in rows], total


def url_with(args, **changes) -> str:
    """Current query string with ``changes`` applied (None removes a key)."""
    d = {k: v for k, v in args.items() if v not in (None, "")}
    for k, v in changes.items():
        if v is None:
            d.pop(k, None)
        else:
            d[k] = v
    return "/?" + urlencode(d) if d else "/"


def _table_data(args):
    db = get_db()
    schema = load_schema()
    p = parse_params(args, schema)
    rows, total = query_bookmarks(db, p)
    tags = tagsvc.get_tags(db, [r["id"] for r in rows])
    for r in rows:
        r["tags"] = tags.get(r["id"], {})
    pages = max(1, (total + p["page_size"] - 1) // p["page_size"])
    return db, schema, p, rows, total, pages


@bp.get("/")
def index():
    db, schema, p, rows, total, pages = _table_data(request.args)
    accounts = [r[0] for r in db.execute(
        "SELECT DISTINCT account FROM bookmarks ORDER BY account").fetchall()]
    folders = [r[0] for r in db.execute(
        "SELECT DISTINCT folder FROM bookmarks WHERE folder <> '' ORDER BY folder").fetchall()]
    has_time = db.execute(
        "SELECT 1 FROM bookmarks WHERE added_at IS NOT NULL LIMIT 1").fetchone() is not None
    grand_total = db.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]
    return render_template("table.html", schema=schema, p=p, rows=rows, total=total,
                           pages=pages, accounts=accounts, folders=folders,
                           has_time=has_time, page_sizes=PAGE_SIZES, SOURCE_FILTERS=SOURCE_FILTERS, UNTAGGED=UNTAGGED, EMPTY_ACCOUNT=EMPTY_ACCOUNT,
                           grand_total=grand_total, args=request.args,
                           url_with=lambda **kw: url_with(request.args, **kw))


@bp.get("/api/table")
def api_table():
    _db, _schema, p, rows, total, pages = _table_data(request.args)
    return jsonify({"rows": rows, "total": total, "page": p["page"],
                    "page_size": p["page_size"], "pages": pages})


@bp.post("/api/table/tag")
def api_set_tag():
    data = request.get_json(silent=True) or {}
    try:
        bid = int(data.get("bookmark_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "bookmark_id 無效"}), 400
    dim_key = data.get("dim_key")
    schema = load_schema()
    dim = next((d for d in schema.get("dimensions", []) if d["key"] == dim_key), None)
    if dim is None:
        return jsonify({"error": f"未知的欄位 {dim_key}"}), 400
    db = get_db()
    if not db.execute("SELECT 1 FROM bookmarks WHERE id=?", (bid,)).fetchone():
        return jsonify({"error": "書籤不存在"}), 404
    value = data.get("value")
    names = {c["name"] for c in dim["categories"]}
    if isinstance(value, list):
        if not dim.get("multi"):
            value = value[0] if value else None
    if value in ("", []):
        value = None
    if value is not None:
        vals = value if isinstance(value, list) else [value]
        bad = [v for v in vals if v not in names]
        if bad:
            return jsonify({"error": f"不是有效的分類：{', '.join(map(str, bad))}"}), 400
        if dim.get("multi") and not isinstance(value, list):
            value = [value]
    with history.batch(db, "manual", "手動修改", group_seconds=history.MANUAL_GROUP_SECONDS):
        tagsvc.set_tag(db, bid, dim_key, value, source="manual", locked=True)
    db.commit()
    return jsonify({"ok": True, "tag": tagsvc.get_tags(db, [bid]).get(bid, {}).get(dim_key)})


@bp.post("/api/table/delete")
def api_delete():
    data = request.get_json(silent=True) or {}
    try:
        ids = [int(i) for i in data.get("ids") or []]
    except (TypeError, ValueError):
        return jsonify({"error": "ids 無效"}), 400
    db = get_db()
    with history.batch(db, "delete", f"刪除 {len(ids)} 筆書籤") as bid:
        n = history.delete_bookmarks(db, ids)
    db.commit()
    return jsonify({"deleted": n, "batch_id": bid if n else None})


@bp.post("/api/table/lock")
def api_lock():
    """Lock / unlock cells: {bookmark_ids: [..] | bookmark_id, dim_key?: str|null (null = all
    columns), locked: bool}.  Only existing cells change.  Returns {changed, batch_id}."""
    data = request.get_json(silent=True) or {}
    try:
        ids = data.get("bookmark_ids")
        ids = [int(i) for i in ids] if ids else [int(data.get("bookmark_id"))]
    except (TypeError, ValueError):
        return jsonify({"error": "bookmark_ids 無效"}), 400
    schema = load_schema()
    keys = [d["key"] for d in schema.get("dimensions", [])]
    dim_key = data.get("dim_key") or None
    if dim_key and dim_key not in keys:
        return jsonify({"error": f"未知的欄位 {dim_key}"}), 400
    dims = [dim_key] if dim_key else keys
    locked = bool(data.get("locked"))
    db = get_db()
    title = ("鎖定" if locked else "解除鎖定") + f" {len(ids)} 筆" + (f"（{dim_key}）" if dim_key else "（全部欄位）")
    with history.batch(db, "lock" if locked else "unlock", title) as bid:
        n = sum(tagsvc.set_locked(db, i, k, locked, commit=False) for i in ids for k in dims)
    db.commit()
    cell = tagsvc.get_tags(db, [ids[0]]).get(ids[0], {}).get(dim_key) if len(ids) == 1 and dim_key else None
    return jsonify({"changed": n, "batch_id": bid if n else None, "tag": cell})
