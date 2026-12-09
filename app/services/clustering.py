"""PCA + clustering + folder naming for the 分群顯示 view (Agent C).

Public API
----------
cluster(X, k=None, method="agglomerative", max_k=15, random_state=0) -> dict
name_cluster(member_tags, schema, ...) -> (name | None, parts)
summarize_tags(member_tags, schema) -> list
build_view(db, schema, params, client=None) -> dict   (cached)
sort_bookmarks(rows, sort) / paginate(items, page, size)
export_netscape(view, sel=..., inc_unclassified=..., flat=...) / export_json(view)
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
import warnings
from collections import Counter, OrderedDict
from datetime import datetime, timezone

import numpy as np

from .vectorize import build_matrix, parse_values

UNCATEGORIZED_ID = "unc"
UNCATEGORIZED_NAME = "未分類"
AGGLO_MAX_N = 5000          # above this, ward linkage memory is too large -> kmeans
SILHOUETTE_SAMPLE = 3000
SUBCLUSTER_MIN = 40         # folders larger than this get a second level
SUBCLUSTER_MAX_K = 5


# --------------------------------------------------------------------------
# core clustering
# --------------------------------------------------------------------------
def _pca(X, n_components, random_state=0):
    from sklearn.decomposition import PCA
    p = PCA(n_components=n_components, random_state=random_state)
    Z = p.fit_transform(X)
    return Z, p.explained_variance_ratio_


def _silhouette(Z, labels, random_state=0):
    from sklearn.metrics import silhouette_score
    n_lab = len(set(labels.tolist()))
    if n_lab < 2 or n_lab >= len(labels):
        return None
    kw = {}
    if len(labels) > SILHOUETTE_SAMPLE:
        kw = {"sample_size": SILHOUETTE_SAMPLE, "random_state": random_state}
    try:
        return float(silhouette_score(Z, labels, **kw))
    except ValueError:
        return None


def _relabel_by_size(labels):
    """Map labels to 0..k-1 ordered by cluster size desc (ties: first occurrence)."""
    labels = np.asarray(labels)
    counts = Counter(labels.tolist())
    first = {}
    for i, l in enumerate(labels.tolist()):
        first.setdefault(l, i)
    order = sorted(counts, key=lambda l: (-counts[l], first[l]))
    remap = {old: new for new, old in enumerate(order)}
    return np.array([remap[l] for l in labels.tolist()], dtype=int)


def cluster(X, k=None, method="agglomerative", max_k=15, random_state=0):
    """Reduce with PCA and cluster.

    Returns dict: labels (np.ndarray, 0..k-1 ordered by size), k, silhouette
    (None if undefined), coords (n x 2 PCA coords for the scatter),
    explained_variance (sum of explained-variance ratio of the PCA used for
    clustering, None if PCA skipped), method (actually used), note.
    """
    X = np.asarray(X, dtype=float)
    n = X.shape[0]
    res = {"labels": np.zeros(n, dtype=int), "k": 1 if n else 0, "silhouette": None,
           "coords": np.zeros((n, 2)), "explained_variance": None,
           "method": method, "note": None, "auto_k": k is None}
    if n == 0:
        return res
    if X.ndim != 2 or X.shape[1] == 0:
        res["note"] = "沒有可用的特徵"
        return res

    n_unique = len(np.unique(np.round(X, 9), axis=0))
    # 2D coords for the scatter (independent of the clustering PCA)
    if n >= 2 and n_unique >= 2:
        nc2 = min(2, X.shape[1], n - 1)
        C, _ = _pca(X, nc2, random_state)
        res["coords"][:, :C.shape[1]] = C
    if n < 3 or n_unique < 2:
        res["note"] = "資料太少或全部相同，視為單一群組" if n >= 2 else None
        return res

    # dimensionality reduction ("skip if tiny")
    nc = min(10, X.shape[1], n - 1)
    if nc >= 2 and X.shape[1] > 2:
        Z, evr = _pca(X, nc, random_state)
        res["explained_variance"] = float(np.sum(evr))
    else:
        Z = X - X.mean(axis=0)

    if method == "agglomerative" and n > AGGLO_MAX_N:
        method = "kmeans"
        res["note"] = f"資料超過 {AGGLO_MAX_N} 筆，改用 KMeans"
    res["method"] = method

    upper = min(max_k, n - 1, n_unique)
    if upper < 2:
        return res

    if method == "kmeans":
        from sklearn.cluster import KMeans

        def fit(kk):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                return KMeans(n_clusters=kk, n_init=10, random_state=random_state).fit_predict(Z)
    else:
        from scipy.cluster.hierarchy import fcluster, linkage
        L = linkage(Z, method="ward")

        def fit(kk):
            return fcluster(L, t=kk, criterion="maxclust") - 1

    if k is not None:
        kk = max(1, min(int(k), n_unique, n))
        labels = fit(kk) if kk >= 2 else np.zeros(n, dtype=int)
        best = (labels, _silhouette(Z, labels, random_state))
    else:
        best = None
        for kk in range(2, upper + 1):
            labels = fit(kk)
            s = _silhouette(Z, labels, random_state)
            if s is None:
                continue
            # strictly better silhouette wins -> prefers smaller k on ties
            if best is None or s > best[1] + 1e-9:
                best = (labels, s)
        if best is None:
            best = (np.zeros(n, dtype=int), None)

    labels = _relabel_by_size(best[0])
    res["labels"] = labels
    res["k"] = int(len(set(labels.tolist())))
    res["silhouette"] = best[1]
    return res


# --------------------------------------------------------------------------
# naming / summaries
# --------------------------------------------------------------------------
def _dim_counts(member_tags, dim_key):
    c = Counter()
    for t in member_tags:
        raw = (t or {}).get(dim_key)
        if isinstance(raw, dict):
            raw = raw.get("value")
        for v in dict.fromkeys(parse_values(raw)):
            c[v] += 1
    return c


def name_cluster(member_tags, schema, dims=None, exclude=(), min_share=0.5):
    """Name a cluster from its members' tags.

    member_tags: list of {dim_key: {"value": ...} | value} (one per member)
    For each dimension (schema order) take the most frequent value if it
    covers >= min_share of members. Returns (name or None, [(dim, value, share)]).
    """
    m = len(member_tags)
    if not m:
        return None, []
    parts = []
    for d in schema.get("dimensions", []):
        key = d["key"]
        if dims is not None and key not in dims:
            continue
        c = _dim_counts(member_tags, key)
        if not c:
            continue
        ranked = sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))
        value, cnt = ranked[0]
        if len(ranked) > 1 and ranked[1][1] == cnt:
            continue  # tie (e.g. 50/50) -> this dimension doesn't characterise the cluster
        share = cnt / m
        if share >= min_share and (key, value) not in exclude:
            parts.append((key, value, share))
    if not parts:
        return None, []
    return " · ".join(p[1] for p in parts), parts


def summarize_tags(member_tags, schema, dims=None, top=3):
    m = len(member_tags)
    out = []
    for d in schema.get("dimensions", []):
        key = d["key"]
        if dims is not None and key not in dims:
            continue
        c = _dim_counts(member_tags, key)
        if not c:
            continue
        vals = sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[:top]
        out.append({"dim": key, "question": d.get("question", key),
                    "values": [{"value": v, "count": n, "share": round(n / m, 3)}
                               for v, n in vals]})
    return out


def unique_names(names):
    """Make names unique by appending ' #2', ' #3', ..."""
    seen = Counter()
    out = []
    taken = set(names)
    for n in names:
        seen[n] += 1
        if seen[n] == 1:
            out.append(n)
            continue
        i = seen[n]
        cand = f"{n} #{i}"
        while cand in taken:
            i += 1
            cand = f"{n} #{i}"
        taken.add(cand)
        out.append(cand)
    return out


# --------------------------------------------------------------------------
# sorting / paging
# --------------------------------------------------------------------------
def item_time(row):
    return row.get("added_at") or row.get("modified_at") or None


def _alpha_key(row):
    return ((row.get("title") or "").casefold() or (row.get("url") or "").casefold(),
            (row.get("url") or "").casefold(), row.get("id") or 0)


def sort_bookmarks(rows, sort="time_desc"):
    """time_desc / time_asc: items with a time first (by time), then the rest
    alphabetically by title. alpha: title casefold."""
    rows = list(rows)
    if sort == "alpha":
        return sorted(rows, key=_alpha_key)
    timed = [r for r in rows if item_time(r)]
    untimed = [r for r in rows if not item_time(r)]
    # alphabetical tie-break stays ascending in both directions (stable sorts)
    timed.sort(key=_alpha_key)
    timed.sort(key=lambda r: _norm_time(item_time(r)), reverse=(sort != "time_asc"))
    return timed + sorted(untimed, key=_alpha_key)


def _norm_time(t):
    s = str(t).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        return s


def paginate(items, page=1, size=20):
    total = len(items)
    pages = max(1, math.ceil(total / size))
    page = max(1, min(int(page or 1), pages))
    return items[(page - 1) * size: page * size], page, pages


# --------------------------------------------------------------------------
# view building (DB -> folders), with cache
# --------------------------------------------------------------------------
_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_CACHE_MAX = 8
_cache_lock = threading.Lock()


def clear_cache():
    with _cache_lock:
        _CACHE.clear()


def default_params(schema):
    return {"k": None, "method": "agglomerative",
            "dims": [d["key"] for d in schema.get("dimensions", [])],
            "weights": {}, "include_folder": False, "use_embeddings": False,
            "hierarchy": True, "account": None}


def _fingerprint(db, schema):
    t = db.execute("SELECT COUNT(*), MAX(updated_at) FROM tags").fetchone()
    b = db.execute("SELECT COUNT(*), MAX(id), MAX(created_at) FROM bookmarks").fetchone()
    sh = hashlib.sha1(json.dumps(schema, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return (sh, tuple(t), tuple(b))


def _params_key(p):
    return (p.get("k"), p.get("method"), tuple(p.get("dims") or ()),
            tuple(sorted((p.get("weights") or {}).items())),
            bool(p.get("include_folder")), bool(p.get("use_embeddings")),
            bool(p.get("hierarchy")), p.get("account"))


def load_rows_and_tags(db, account=None):
    sql = ("SELECT id, url, title, folder, account, added_at, modified_at FROM bookmarks"
           + (" WHERE account = ?" if account else "") + " ORDER BY id")
    rows = [dict(r) for r in db.execute(sql, (account,) if account else ())]
    tags: dict[int, dict] = {}
    for r in db.execute("SELECT bookmark_id, dim_key, value, source, confidence FROM tags"):
        tags.setdefault(r[0], {})[r[1]] = {"value": r[2], "source": r[3], "confidence": r[4]}
    ids = {r["id"] for r in rows}
    tags = {k: v for k, v in tags.items() if k in ids}
    return rows, tags


def build_view(db, schema, params=None, client=None, use_cache=True):
    p = default_params(schema)
    p.update({k: v for k, v in (params or {}).items() if v is not None or k == "k"})
    key = (_fingerprint(db, schema), _params_key(p))
    if use_cache:
        with _cache_lock:
            if key in _CACHE:
                _CACHE.move_to_end(key)
                return _CACHE[key]
    view = _compute_view(db, schema, p, client)
    if use_cache:
        with _cache_lock:
            _CACHE[key] = view
            while len(_CACHE) > _CACHE_MAX:
                _CACHE.popitem(last=False)
    return view


def _compute_view(db, schema, p, client):
    rows, tags = load_rows_and_tags(db, p.get("account"))
    dims = [d["key"] for d in schema.get("dimensions", []) if d["key"] in (p.get("dims") or [])]
    info: dict = {}
    X, ids, feat = build_matrix(rows, tags, schema, use_embeddings=p.get("use_embeddings"),
                                client=client, dims=dims, weights=p.get("weights"),
                                include_folder=p.get("include_folder"), info=info)
    n_tag = info.get("n_tag_features", 0)

    # untagged (no value in any selected dim) -> 未分類, unless tag features are
    # absent entirely (then other blocks such as folder/embedding drive clustering)
    if n_tag:
        tagged_mask = np.abs(X[:, :n_tag]).sum(axis=1) > 0
    else:
        tagged_mask = np.ones(len(ids), dtype=bool) if X.shape[1] else np.zeros(len(ids), bool)
    idx = np.flatnonzero(tagged_mask)
    unc_ids = [ids[i] for i in np.flatnonzero(~tagged_mask)]

    res = cluster(X[idx], k=p.get("k"), method=p.get("method"))
    labels = res["labels"]
    by_id = {r["id"]: r for r in rows}

    folders = []
    raw_names = []
    for c in range(res["k"] if len(idx) else 0):
        member_pos = idx[labels == c]
        mids = [ids[i] for i in member_pos]
        mtags = [tags.get(b, {}) for b in mids]
        name, parts = name_cluster(mtags, schema, dims=dims)
        raw_names.append(name or f"群組 {c + 1}")
        f = {"id": f"c{c}", "index": c, "name": None, "count": len(mids),
             "member_ids": mids, "parts": [[d, v, round(s, 3)] for d, v, s in parts],
             "summary": summarize_tags(mtags, schema, dims=dims), "children": []}
        if p.get("hierarchy") and len(mids) > SUBCLUSTER_MIN:
            f["children"] = _subfolders(f, X[member_pos], mids, tags, schema, dims, parts)
        folders.append(f)
    for f, n in zip(folders, unique_names(raw_names)):
        f["name"] = n

    if unc_ids:
        folders.append({"id": UNCATEGORIZED_ID, "index": None, "name": UNCATEGORIZED_NAME,
                        "count": len(unc_ids), "member_ids": unc_ids, "parts": [],
                        "summary": [], "children": []})

    points = [{"id": ids[i], "x": float(res["coords"][j, 0]), "y": float(res["coords"][j, 1]),
               "c": int(labels[j]), "title": by_id[ids[i]].get("title") or by_id[ids[i]]["url"]}
              for j, i in enumerate(idx)]

    return {
        "params": p,
        "stats": {"n": len(rows), "n_clustered": int(len(idx)), "n_uncategorized": len(unc_ids),
                  "k": res["k"] if len(idx) else 0, "auto_k": res["auto_k"],
                  "silhouette": res["silhouette"],
                  "explained_variance": res["explained_variance"],
                  "method": res["method"], "n_features": len(feat),
                  "embeddings": info.get("embeddings", False),
                  "notes": [x for x in (res.get("note"), info.get("embed_error")) if x]},
        "folders": folders,
        "points": points,
        "rows": by_id,
        "tags": tags,
    }


def _subfolders(parent, Xm, mids, tags, schema, dims, parent_parts):
    sub = cluster(Xm, k=None, method="agglomerative", max_k=SUBCLUSTER_MAX_K)
    if sub["k"] < 2:
        return []
    exclude = {(d, v) for d, v, _ in parent_parts}
    children, names = [], []
    for c in range(sub["k"]):
        cids = [mids[i] for i in np.flatnonzero(sub["labels"] == c)]
        ctags = [tags.get(b, {}) for b in cids]
        name, parts = name_cluster(ctags, schema, dims=dims, exclude=exclude)
        names.append(name or f"子群 {c + 1}")
        children.append({"id": f"{parent['id']}.{c}", "index": c, "name": None,
                         "count": len(cids), "member_ids": cids,
                         "parts": [[d, v, round(s, 3)] for d, v, s in parts],
                         "summary": summarize_tags(ctags, schema, dims=dims), "children": []})
    for ch, n in zip(children, unique_names(names)):
        ch["name"] = n
    return children


def find_folder(view, folder_id):
    for f in view["folders"]:
        if f["id"] == folder_id:
            return f
        for ch in f["children"]:
            if ch["id"] == folder_id:
                return ch
    return None


# --------------------------------------------------------------------------
# export
# --------------------------------------------------------------------------
def select_folders(view, sel=None, inc_unclassified=None):
    """Return the folder subtree to export as Netscape nodes' source.

    ``sel``: folder ids (top-level ``c0`` or sub-folder ``c0.1``, ``unc``); empty
    -> every folder.  A selected top-level folder brings all its sub-folders; a
    sub-folder selected without its parent is exported alone under a folder
    named after the parent.  ``inc_unclassified``: True/False forces 未分類 in
    or out; None -> included only when nothing is selected (or ``unc`` is).
    Returns a list of ``(folder, children_subset_or_None)``.
    """
    sel = [s for s in (sel or []) if s]
    out = []
    want_unc = (not sel) if inc_unclassified is None else bool(inc_unclassified)
    if UNCATEGORIZED_ID in sel:
        want_unc = True if inc_unclassified is None else bool(inc_unclassified)
    chosen = set(sel)
    for f in view["folders"]:
        if f["id"] == UNCATEGORIZED_ID:
            if want_unc:
                out.append((f, None))
            continue
        if not sel or f["id"] in chosen:
            out.append((f, None))
            continue
        kids = [c for c in f["children"] if c["id"] in chosen]
        if kids:
            out.append((f, kids))
    return out


def export_netscape(view, sort="time_desc", root_name="分群書籤", sel=None,
                    inc_unclassified=None, flat=False):
    """Netscape bookmark HTML (Chrome / Firefox importable); one folder per cluster."""
    from .export_io import netscape_html
    rows = view["rows"]

    def links(ids):
        return sort_bookmarks([rows[i] for i in ids if i in rows], sort)

    def node(f, kids=None):
        children = f["children"] if kids is None else kids
        if children:
            return {"name": f["name"], "children": [node(c) for c in children], "links": []}
        return {"name": f["name"], "children": [], "links": links(f["member_ids"])}

    nodes = [node(f, kids) for f, kids in select_folders(view, sel, inc_unclassified)]
    return netscape_html(nodes, root_name=None if flat else (root_name or "分群書籤"))


def folder_json(f, with_members=True):
    d = {k: f[k] for k in ("id", "name", "count", "parts", "summary")}
    if with_members:
        d["member_ids"] = f["member_ids"]
    d["children"] = [folder_json(c, with_members) for c in f["children"]]
    return d


def export_json(view, with_bookmarks=False, sort="time_desc"):
    data = {"stats": view["stats"],
            "params": {k: v for k, v in view["params"].items()},
            "folders": [folder_json(f) for f in view["folders"]]}
    if with_bookmarks:
        rows = view["rows"]

        def add(fd, f):
            fd["bookmarks"] = [{k: r.get(k) for k in ("id", "url", "title", "folder",
                                                       "account", "added_at", "modified_at")}
                               for r in sort_bookmarks([rows[i] for i in f["member_ids"]], sort)]
            for cd, c in zip(fd["children"], f["children"]):
                add(cd, c)
        for fd, f in zip(data["folders"], view["folders"]):
            add(fd, f)
    return data
