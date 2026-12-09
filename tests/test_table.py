from pathlib import Path

import pytest

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture
def loaded(client):
    client.post("/import", data={"account": "a@x",
                                 "raw": (FIX / "chrome_export.html").read_text(encoding="utf-8")})
    client.post("/import", data={"account": "b@x",
                                 "raw": (FIX / "Bookmarks.json").read_text(encoding="utf-8")})
    return client


def ids_by_url(client):
    return {r["url"]: r["id"] for r in client.get("/api/table?page_size=1000").get_json()["rows"]}


def test_empty_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "目前沒有書籤" in r.get_data(as_text=True)


def test_index_renders_columns(loaded):
    html = loaded.get("/").get_data(as_text=True)
    for label in ["名稱", "網址", "資料夾", "帳號", "加入時間", "這個書籤的主題領域是什麼？",
                  "重新執行此欄", "補齊空白", "AI 分類全部空白欄位", "對勾選列執行 AI", "table.js"]:
        assert label in html
    assert "Python 3 Docs" in html and "程式開發" in html


def test_api_table_filters_sort_paging(loaded):
    j = loaded.get("/api/table").get_json()
    assert j["total"] == 10 and j["page_size"] == 100 and j["pages"] == 1
    assert loaded.get("/api/table?account=b@x").get_json()["total"] == 3
    assert loaded.get("/api/table?q=python").get_json()["total"] == 2  # folder Dev/Python
    assert loaded.get("/api/table?q=hugging").get_json()["total"] == 1
    assert loaded.get("/api/table?q=Dev").get_json()["total"] == 3     # folder match
    assert loaded.get("/api/table?folder=Bookmarks bar/Dev").get_json()["total"] == 3
    assert loaded.get("/api/table?folder=Bookmarks bar").get_json()["total"] == 4
    j = loaded.get("/api/table?page_size=4&page=3&sort=title").get_json()
    assert j["pages"] == 3 and len(j["rows"]) == 2
    titles = [r["title"] for r in loaded.get("/api/table?sort=title&dir=desc").get_json()["rows"]]
    assert titles == sorted(titles, key=str.lower, reverse=True)
    dated = [r["added_at"] for r in loaded.get("/api/table?sort=added_at&dir=asc").get_json()["rows"]]
    nonnull = [d for d in dated if d]
    assert nonnull == sorted(nonnull) and dated[-1] is None   # NULLs last
    # bogus params do not crash
    assert loaded.get("/api/table?sort=evil;drop&page=-3&page_size=x").status_code == 200
    assert loaded.get("/?sort=title&dir=desc&page=2&page_size=50&q=a").status_code == 200


def test_set_tag_and_dim_filter(loaded):
    ids = ids_by_url(loaded)
    gh = ids["https://github.com/"]
    r = loaded.post("/api/table/tag", json={"bookmark_id": gh, "dim_key": "topic", "value": "程式開發"})
    assert r.status_code == 200 and r.get_json()["tag"]["source"] == "manual"
    row = next(x for x in loaded.get("/api/table?page_size=1000").get_json()["rows"] if x["id"] == gh)
    assert row["tags"]["topic"]["value"] == "程式開發"
    assert loaded.get("/api/table?f_topic=程式開發").get_json()["total"] == 1
    assert loaded.get("/api/table?f_topic=__none__").get_json()["total"] == 9
    html = loaded.get("/?f_topic=程式開發").get_data(as_text=True)
    assert 'class="tag-cell manual locked"' in html
    # invalid category / dim / bookmark
    assert loaded.post("/api/table/tag", json={"bookmark_id": gh, "dim_key": "topic",
                                               "value": "不存在"}).status_code == 400
    assert loaded.post("/api/table/tag", json={"bookmark_id": gh, "dim_key": "nope",
                                               "value": "x"}).status_code == 400
    assert loaded.post("/api/table/tag", json={"bookmark_id": 99999, "dim_key": "topic",
                                               "value": "設計"}).status_code == 404
    # clear
    loaded.post("/api/table/tag", json={"bookmark_id": gh, "dim_key": "topic", "value": None})
    assert loaded.get("/api/table?f_topic=__none__").get_json()["total"] == 10


def test_multi_dimension(app, loaded):
    import json
    from app.schema_store import load_schema, save_schema
    with app.app_context():
        s = load_schema()
        s["dimensions"].append({"key": "labels", "question": "標籤？", "multi": True,
                                "categories": [{"name": "A"}, {"name": "B"}, {"name": "C"}]})
        save_schema(s)
    bid = ids_by_url(loaded)["https://github.com/"]
    r = loaded.post("/api/table/tag", json={"bookmark_id": bid, "dim_key": "labels", "value": ["A", "C"]})
    assert r.status_code == 200
    assert json.loads(r.get_json()["tag"]["value"]) == ["A", "C"]
    assert loaded.get("/api/table?f_labels=C").get_json()["total"] == 1
    assert loaded.get("/api/table?f_labels=B").get_json()["total"] == 0
    html = loaded.get("/").get_data(as_text=True)
    assert "multi-edit" in html and "A、C" in html
    # single string on multi dim becomes a list
    r = loaded.post("/api/table/tag", json={"bookmark_id": bid, "dim_key": "labels", "value": "B"})
    assert json.loads(r.get_json()["tag"]["value"]) == ["B"]


def test_ai_source_class_and_confidence(app, loaded):
    from app.db import connect
    from app.services.tags import set_tag
    bid = ids_by_url(loaded)["https://github.com/"]
    db = connect(app.config["DATABASE"])
    set_tag(db, bid, "topic", "設計", source="ai", confidence=0.73)
    db.close()
    html = loaded.get("/").get_data(as_text=True)
    assert 'class="tag-cell ai"' in html and "信心 0.73" in html


def test_delete(loaded):
    ids = ids_by_url(loaded)
    victims = [ids["https://github.com/"], ids["http://example.com/"]]
    loaded.post("/api/table/tag", json={"bookmark_id": victims[0], "dim_key": "topic", "value": "設計"})
    r = loaded.post("/api/table/delete", json={"ids": victims})
    assert r.get_json()["deleted"] == 2
    assert loaded.get("/api/table").get_json()["total"] == 8
    assert loaded.post("/api/table/delete", json={"ids": ["x"]}).status_code == 400
