"""/clusters — 分群顯示 (Agent C)."""
from datetime import datetime
from urllib.parse import urlencode

from flask import Blueprint, Response, current_app, jsonify, render_template, request

from ..db import get_db
from ..schema_store import load_schema
from ..services import clustering
from ..services.vectorize import parse_values

bp = Blueprint("clusters", __name__)

SORTS = {"time_desc": "時間（新→舊）", "time_asc": "時間（舊→新）", "alpha": "名稱（A→Z）"}
METHODS = {"agglomerative": "階層式 (Ward)", "kmeans": "KMeans"}
# categorical palette (fixed order, never cycled); clusters beyond it are grey
PALETTE = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
OTHER_COLOR = "#9c9c9c"


def color_for(index):
    if index is None:
        return OTHER_COLOR
    return PALETTE[index] if index < len(PALETTE) else OTHER_COLOR


def parse_params(args, schema):
    """GET args -> (cluster params, view options). `go=1` marks a submitted form;
    without it every checkbox takes its default (all dims on, hierarchy on)."""
    submitted = args.get("go") == "1"
    all_dims = [d["key"] for d in schema.get("dimensions", [])]
    k = args.get("k", "").strip()
    try:
        k = max(1, min(int(k), 50)) if k else None
    except ValueError:
        k = None
    method = args.get("method") if args.get("method") in METHODS else "agglomerative"
    dims = [d for d in args.getlist("dim") if d in all_dims] if submitted else all_dims
    weights = {}
    for d in schema.get("dimensions", []):
        raw = args.get(f"w_{d['key']}", "").strip()
        if raw:
            try:
                w = float(raw)
                if w >= 0 and abs(w - float(d.get("weight", 1.0))) > 1e-9:
                    weights[d["key"]] = w
            except ValueError:
                pass
    params = {
        "k": k, "method": method, "dims": dims, "weights": weights,
        "include_folder": args.get("folder") == "1",
        "use_embeddings": args.get("emb") == "1",
        "hierarchy": (args.get("hier") == "1") if submitted else True,
        "account": args.get("account") or None,
    }
    sort = args.get("sort") if args.get("sort") in SORTS else "time_desc"
    try:
        page = int(args.get("page", 1))
    except ValueError:
        page = 1
    return params, {"sort": sort, "page": page, "f": args.get("f") or None}


def _client(params):
    if not params.get("use_embeddings"):
        return None
    try:
        from ..services import llm_runtime
        return llm_runtime.build_client(current_app.config)[0]
    except Exception:  # backend not available -> embeddings skipped
        return None


def _view(params):
    db = get_db()
    schema = load_schema()
    return schema, clustering.build_view(db, schema, params, client=_client(params))


def _query_string(args, **override):
    """Rebuild the current query string with overrides (None removes a key)."""
    items = []
    keys = set(args.keys()) | set(override)
    for key in sorted(keys):
        if key in override:
            v = override[key]
            if v is None:
                continue
            items.extend((key, x) for x in (v if isinstance(v, list) else [v]))
        else:
            items.extend((key, x) for x in args.getlist(key))
    return urlencode(items)


def _scatter(view, selected_id, args, width=520, height=300, pad=14, max_points=3000):
    pts = view["points"]
    if len(pts) > max_points:  # deterministic thinning
        step = len(pts) / max_points
        pts = [pts[int(i * step)] for i in range(max_points)]
    if not pts:
        return None
    xs = [p["x"] for p in pts]
    ys = [p["y"] for p in pts]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    sx = (width - 2 * pad) / ((x1 - x0) or 1)
    sy = (height - 2 * pad) / ((y1 - y0) or 1)
    sel_index = None
    if selected_id and selected_id.startswith("c"):
        try:
            sel_index = int(selected_id[1:].split(".")[0])
        except ValueError:
            sel_index = None
    out = []
    for p in pts:
        out.append({
            "cx": round(pad + (p["x"] - x0) * sx if x1 > x0 else width / 2, 1),
            "cy": round(height - pad - (p["y"] - y0) * sy if y1 > y0 else height / 2, 1),
            "color": color_for(p["c"]), "title": p["title"],
            "dim": sel_index is not None and p["c"] != sel_index,
        })
    legend = [{"name": f["name"], "color": color_for(f["index"]), "count": f["count"],
               "href": "?" + _query_string(args, f=f["id"], page=None)}
              for f in view["folders"] if f["id"] != clustering.UNCATEGORIZED_ID]
    return {"w": width, "h": height, "points": out, "legend": legend}


def _items(view, folder, sort, page):
    rows = view["rows"]
    members = [rows[i] for i in folder["member_ids"] if i in rows]
    ordered = clustering.sort_bookmarks(members, sort)
    size = current_app.config.get("PAGE_SIZE", 20)
    page_items, page, pages = clustering.paginate(ordered, page, size)
    out = []
    for r in page_items:
        t = view["tags"].get(r["id"], {})
        chips = []
        for dim, tag in t.items():
            for v in parse_values(tag.get("value")):
                chips.append({"dim": dim, "value": v, "source": tag.get("source")})
        out.append({**r, "time": clustering.item_time(r), "chips": chips})
    return out, page, pages


@bp.route("/clusters")
def clusters_page():
    schema = load_schema()
    params, opts = parse_params(request.args, schema)
    schema, view = _view(params)
    folders = view["folders"]
    selected = clustering.find_folder(view, opts["f"]) if opts["f"] else None
    if selected is None and folders:
        selected = folders[0]
    items, page, pages = ([], 1, 1)
    if selected:
        items, page, pages = _items(view, selected, opts["sort"], opts["page"])
    accounts = [r[0] for r in get_db().execute(
        "SELECT DISTINCT account FROM bookmarks WHERE account IS NOT NULL AND account != '' "
        "ORDER BY account")]
    args = request.args
    return render_template(
        "clusters.html", schema=schema, params=params, opts=opts, view=view,
        stats=view["stats"], folders=folders, selected=selected, items=items,
        page=page, pages=pages, accounts=accounts, sorts=SORTS, methods=METHODS,
        scatter=_scatter(view, selected["id"] if selected else None, args),
        color_for=color_for,
        folder_href=lambda fid: "?" + _query_string(args, f=fid, page=None),
        page_href=lambda p: "?" + _query_string(args, page=str(p)),
        export_qs=_query_string(args, f=None, page=None),
    )


@bp.route("/api/clusters")
def clusters_api():
    schema = load_schema()
    params, opts = parse_params(request.args, schema)
    schema, view = _view(params)
    data = clustering.export_json(view)
    if opts["f"]:
        folder = clustering.find_folder(view, opts["f"])
        if folder is None:
            return jsonify({"error": "找不到此群組"}), 404
        items, page, pages = _items(view, folder, opts["sort"], opts["page"])
        data["selected"] = {"id": folder["id"], "page": page, "pages": pages, "items": items}
    return jsonify(data)


@bp.route("/clusters/export.html")
def clusters_export_html():
    """Netscape bookmark file of all or selected clusters (Chrome / Firefox).

    Extra params on top of the /clusters ones: ``sel`` (repeatable folder ids),
    ``inc_unclassified`` (1/0), ``root`` (root folder name), ``flat=1``.
    """
    schema = load_schema()
    params, opts = parse_params(request.args, schema)
    _, view = _view(params)
    today = datetime.now()
    inc = request.args.get("inc_unclassified")
    inc = None if inc in (None, "") else inc == "1"
    root = (request.args.get("root") or "").strip() or f"分群書籤 {today:%Y-%m-%d}"
    body = clustering.export_netscape(view, sort=opts["sort"], root_name=root,
                                      sel=request.args.getlist("sel"), inc_unclassified=inc,
                                      flat=request.args.get("flat") == "1")
    fname = f"bookmarks_clusters_{today:%Y%m%d}.html"
    return Response(body, mimetype="text/html",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@bp.route("/clusters/export.json")
def clusters_export_json():
    schema = load_schema()
    params, opts = parse_params(request.args, schema)
    _, view = _view(params)
    resp = jsonify(clustering.export_json(view, with_bookmarks=True, sort=opts["sort"]))
    resp.headers["Content-Disposition"] = 'attachment; filename="clustered_bookmarks.json"'
    return resp
