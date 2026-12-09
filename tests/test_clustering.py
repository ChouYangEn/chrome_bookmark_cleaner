import json
from html.parser import HTMLParser

import numpy as np
import pytest

from app.db import connect, now_iso
from app.schema_store import load_schema
from app.services import clustering
from app.services.vectorize import build_matrix

SCHEMA = {
    "version": 1,
    "dimensions": [
        {"key": "topic", "question": "主題", "multi": False, "weight": 1.0,
         "categories": [{"name": "程式開發"}, {"name": "設計"}, {"name": "其他"}]},
        {"key": "kind", "question": "類型", "multi": True, "weight": 0.5,
         "categories": [{"name": "文件"}, {"name": "工具"}, {"name": "文章"}, {"name": "影片"}]},
    ],
}


@pytest.fixture(autouse=True)
def _fresh_cache():
    clustering.clear_cache()
    yield
    clustering.clear_cache()


def insert(app, items):
    """items: list of (title, url, folder, added_at, {dim: value}) -> ids"""
    conn = connect(app.config["DATABASE"])
    ids = []
    for i, (title, url, folder, added, tags) in enumerate(items):
        cur = conn.execute(
            "INSERT INTO bookmarks(url, title, folder, account, added_at, created_at) "
            "VALUES (?,?,?,?,?,?)", (url, title, folder, "me", added, now_iso()))
        bid = cur.lastrowid
        ids.append(bid)
        for dim, val in (tags or {}).items():
            if isinstance(val, list):
                val = json.dumps(val, ensure_ascii=False)
            conn.execute("INSERT INTO tags(bookmark_id, dim_key, value, source, updated_at) "
                         "VALUES (?,?,?,?,?)", (bid, dim, val, "ai", now_iso()))
    conn.commit()
    conn.close()
    return ids


def two_groups(n=12):
    items = []
    for i in range(n):
        items.append((f"Dev {i:02d}", f"https://dev{i}.example.com", "Bar/Dev",
                      f"2024-01-{i + 1:02d}T00:00:00+00:00",
                      {"topic": "程式開發", "content_type": "文件 / 參考"}))
    for i in range(n):
        items.append((f"Design {i:02d}", f"https://design{i}.example.com", "Bar/Design",
                      None, {"topic": "設計", "content_type": "工具 / 服務"}))
    return items


# --------------------------------------------------------------- vectorize
def test_build_matrix_multi_hot_and_weights():
    rows = [{"id": 1, "url": "u1", "title": "a", "folder": "A/B"},
            {"id": 2, "url": "u2", "title": "b", "folder": "A"},
            {"id": 3, "url": "u3", "title": "c", "folder": ""}]
    tags = {1: {"topic": {"value": "程式開發"}, "kind": {"value": '["文件", "工具"]'}},
            2: {"topic": {"value": "設計"}}}
    X, ids, names = build_matrix(rows, tags, SCHEMA)
    assert ids == [1, 2, 3]
    assert X.shape == (3, 7)
    assert names[0] == "topic=程式開發"
    assert X[0, 0] == pytest.approx(1 / np.sqrt(3))
    # multi: two bits, each 0.5/sqrt(4)/sqrt(2)
    assert X[0, 3] == pytest.approx(0.5 / 2 / np.sqrt(2))
    assert X[0, 4] == pytest.approx(0.5 / 2 / np.sqrt(2))
    assert not X[2].any()  # untagged -> zeros
    X2, _, names2 = build_matrix(rows, tags, SCHEMA, include_folder=True, dims=["topic"],
                                 weights={"topic": 2.0})
    assert "folder=A/B" in names2 and X2.shape[1] == 3 + 2
    assert X2[0, 0] == pytest.approx(2 / np.sqrt(3))


def test_build_matrix_embeddings_none_and_present():
    rows = [{"id": 1, "url": "u1", "title": "a", "folder": ""},
            {"id": 2, "url": "u2", "title": "b", "folder": ""}]

    class NoEmb:
        def embed(self, texts):
            return None

    class Emb:
        def embed(self, texts):
            return [[3.0, 4.0] for _ in texts]

    info = {}
    X, _, _ = build_matrix(rows, {}, SCHEMA, use_embeddings=True, client=NoEmb(), info=info)
    assert X.shape[1] == 7 and info["embeddings"] is False
    info = {}
    X, _, names = build_matrix(rows, {}, SCHEMA, use_embeddings=True, client=Emb(),
                               info=info, embed_weight=1.0)
    assert info["embeddings"] and X.shape[1] == 9
    assert np.linalg.norm(X[0, 7:]) == pytest.approx(1.0)


# --------------------------------------------------------------- clustering core
def test_two_obvious_groups_separated():
    rng = np.random.default_rng(0)
    X = np.vstack([rng.normal(0, 0.05, (15, 6)), rng.normal(3, 0.05, (15, 6))])
    for method in ("agglomerative", "kmeans"):
        r = clustering.cluster(X, method=method)
        assert r["k"] == 2
        assert len(set(r["labels"][:15])) == 1 and len(set(r["labels"][15:])) == 1
        assert r["labels"][0] != r["labels"][-1]
        assert r["silhouette"] > 0.9
        assert r["coords"].shape == (30, 2)
        assert r["explained_variance"] is not None


def test_cluster_fixed_k_and_edge_cases():
    rng = np.random.default_rng(1)
    X = rng.normal(size=(20, 4))
    assert clustering.cluster(X, k=3)["k"] == 3
    # empty / tiny / identical / no features
    assert clustering.cluster(np.zeros((0, 3)))["k"] == 0
    assert clustering.cluster(np.ones((1, 3)))["k"] == 1
    assert clustering.cluster(np.array([[0, 1.0], [1.0, 0]]))["k"] == 1
    r = clustering.cluster(np.ones((10, 3)))
    assert r["k"] == 1 and (r["labels"] == 0).all()
    assert clustering.cluster(np.zeros((5, 0)))["k"] == 1
    # duplicate rows: only 2 distinct points -> k capped at 2 even if asked for 5
    D = np.array([[0, 0]] * 6 + [[1, 1]] * 6, dtype=float)
    r = clustering.cluster(D, k=5)
    assert r["k"] == 2
    r = clustering.cluster(D)
    assert r["k"] == 2


def test_name_cluster_and_unique():
    members = [{"topic": {"value": "程式開發"}, "kind": {"value": '["文件"]'}}] * 3 + \
              [{"topic": {"value": "設計"}, "kind": {"value": '["文件","工具"]'}}]
    name, parts = clustering.name_cluster(members, SCHEMA)
    assert name == "程式開發 · 文件"
    assert parts[0][0] == "topic" and parts[0][2] == 0.75
    mixed = [{"topic": {"value": v}} for v in ("程式開發", "設計", "其他")]
    assert clustering.name_cluster(mixed, SCHEMA)[0] is None
    assert clustering.unique_names(["A", "A", "B", "A"]) == ["A", "A #2", "B", "A #3"]
    summ = clustering.summarize_tags(members, SCHEMA)
    assert summ[0]["values"][0] == {"value": "程式開發", "count": 3, "share": 0.75}


# --------------------------------------------------------------- sorting / paging
def test_sorting_rules():
    rows = [
        {"id": 1, "title": "beta", "url": "b", "added_at": None, "modified_at": None},
        {"id": 2, "title": "Alpha", "url": "a", "added_at": None, "modified_at": None},
        {"id": 3, "title": "zeta", "url": "z", "added_at": "2024-01-01T00:00:00+00:00"},
        {"id": 4, "title": "eta", "url": "e", "added_at": None,
         "modified_at": "2024-06-01T00:00:00+00:00"},
        {"id": 5, "title": "gamma", "url": "g", "added_at": "2023-01-01T00:00:00Z"},
    ]
    ids = lambda rs: [r["id"] for r in rs]  # noqa: E731
    assert ids(clustering.sort_bookmarks(rows, "time_desc")) == [4, 3, 5, 2, 1]
    assert ids(clustering.sort_bookmarks(rows, "time_asc")) == [5, 3, 4, 2, 1]
    assert ids(clustering.sort_bookmarks(rows, "alpha")) == [2, 1, 4, 5, 3]


def test_paginate():
    items = list(range(45))
    p, page, pages = clustering.paginate(items, 1, 20)
    assert p == list(range(20)) and pages == 3
    p, page, _ = clustering.paginate(items, 3, 20)
    assert p == list(range(40, 45))
    _, page, _ = clustering.paginate(items, 99, 20)
    assert page == 3
    assert clustering.paginate([], 1, 20) == ([], 1, 1)


# --------------------------------------------------------------- view / DB
def test_build_view_from_db(app):
    ids = insert(app, two_groups() + [("Loose", "https://loose", "", None, {})])
    with app.app_context():
        conn = connect(app.config["DATABASE"])
        schema = load_schema()
        view = clustering.build_view(conn, schema)
        assert view["stats"]["k"] == 2
        names = [f["name"] for f in view["folders"]]
        assert "程式開發 · 文件 / 參考" in names
        assert "設計 · 工具 / 服務" in names
        unc = view["folders"][-1]
        assert unc["name"] == "未分類" and unc["member_ids"] == [ids[-1]]
        # cache hit returns the same object; a tag change invalidates it
        assert clustering.build_view(conn, schema) is view
        conn.execute("UPDATE tags SET value='其他', updated_at='2099-01-01' WHERE bookmark_id=?",
                     (ids[0],))
        conn.commit()
        assert clustering.build_view(conn, schema) is not view
        conn.close()


@pytest.mark.parametrize("n", [0, 1, 2])
def test_tiny_datasets(app, client, n):
    insert(app, two_groups(n)[:n])
    r = client.get("/clusters")
    assert r.status_code == 200
    data = client.get("/api/clusters").get_json()
    assert sum(f["count"] for f in data["folders"]) == n
    assert client.get("/clusters/export.html").status_code == 200


def test_no_tags_all_uncategorized(app, client):
    insert(app, [(f"t{i}", f"https://x{i}", "", None, {}) for i in range(5)])
    data = client.get("/api/clusters").get_json()
    assert [f["name"] for f in data["folders"]] == ["未分類"]
    assert data["stats"]["k"] == 0
    assert client.get("/clusters").status_code == 200


def test_page_and_folder_paging(app, client):
    insert(app, two_groups(25))
    r = client.get("/clusters")
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "分群顯示" in html and "<svg" in html and "<circle" in html
    data = client.get("/api/clusters").get_json()
    dev = next(f for f in data["folders"] if f["name"].startswith("程式開發"))
    p1 = client.get(f"/api/clusters?f={dev['id']}").get_json()["selected"]
    assert p1["pages"] == 2 and len(p1["items"]) == 20
    # time_desc -> newest first
    assert p1["items"][0]["title"] == "Dev 24"
    p2 = client.get(f"/api/clusters?f={dev['id']}&page=2").get_json()["selected"]
    assert len(p2["items"]) == 5
    des = next(f for f in data["folders"] if f["name"].startswith("設計"))
    s = client.get(f"/api/clusters?f={des['id']}").get_json()["selected"]
    assert s["items"][0]["title"] == "Design 00"  # no times -> alphabetical
    r = client.get(f"/clusters?f={dev['id']}&page=2&sort=alpha")
    assert "Dev 20" in r.get_data(as_text=True)
    assert client.get("/api/clusters?f=nope").status_code == 404


def test_controls_params(app, client):
    insert(app, two_groups(10))
    # only content_type, fixed k=3, kmeans, include folder, no hierarchy
    data = client.get("/api/clusters?go=1&dim=content_type&k=3&method=kmeans&folder=1"
                      "&w_content_type=2").get_json()
    assert data["params"]["dims"] == ["content_type"]
    assert data["params"]["weights"] == {"content_type": 2.0}
    assert data["stats"]["method"] == "kmeans"
    assert data["stats"]["k"] <= 3
    # embeddings with fake backend (returns None) -> silently skipped
    data = client.get("/api/clusters?emb=1").get_json()
    assert data["stats"]["embeddings"] is False
    assert data["stats"]["k"] == 2


def test_hierarchy_subfolders(app, client):
    items = []
    for i in range(30):
        items.append((f"A{i}", f"https://a{i}", "", None,
                      {"topic": "程式開發", "content_type": "文件 / 參考"}))
        items.append((f"B{i}", f"https://b{i}", "", None,
                      {"topic": "程式開發", "content_type": "程式碼庫"}))
    for i in range(50):
        items.append((f"C{i}", f"https://c{i}", "", None,
                      {"topic": "娛樂 / 生活", "content_type": "影片 / 課程", "intent": "稍後閱讀"}))
    insert(app, items)
    data = client.get("/api/clusters?k=2").get_json()
    dev = next(f for f in data["folders"] if f["name"] == "程式開發")
    assert dev["count"] == 60
    assert sorted(c["name"] for c in dev["children"]) == ["文件 / 參考", "程式碼庫"]
    flat = client.get("/api/clusters?k=2&go=1&dim=topic&dim=content_type").get_json()
    assert all(not f["children"] for f in flat["folders"])  # hier unchecked


class _BM(HTMLParser):
    def __init__(self):
        super().__init__()
        self.folders, self.links, self._h3, self.depth, self.max_depth = [], [], False, 0, 0

    def handle_starttag(self, tag, attrs):
        if tag == "h3":
            self._h3 = True
        elif tag == "a":
            self.links.append(dict(attrs)["href"])
        elif tag == "dl":
            self.depth += 1
            self.max_depth = max(self.max_depth, self.depth)

    def handle_endtag(self, tag):
        if tag == "h3":
            self._h3 = False
        elif tag == "dl":
            self.depth -= 1

    def handle_data(self, data):
        if self._h3:
            self.folders.append(data)


def test_export_html_and_json(app, client):
    insert(app, two_groups(6) + [("X & <y>", "https://x.example/?a=1&b=2", "", None, {})])
    r = client.get("/clusters/export.html")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert body.startswith("<!DOCTYPE NETSCAPE-Bookmark-file-1>")
    p = _BM()
    p.feed(body)
    assert p.folders[0].startswith("分群書籤")
    assert "程式開發 · 文件 / 參考" in p.folders and "未分類" in p.folders
    assert len(p.links) == 13 and "https://x.example/?a=1&b=2" in p.links
    assert p.depth == 0
    j = client.get("/clusters/export.json").get_json()
    assert sum(len(f["bookmarks"]) for f in j["folders"]) == 13
