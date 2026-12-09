import copy
import json

from app import db as dbmod
from app.services import tags
from app.services.schema_diff import apply_actions, diff_schema, strip_renames

OLD = {"version": 1, "dimensions": [
    {"key": "cat", "question": "Q1", "description": "D1", "multi": False, "categories": [
        {"name": "好貓咪圖片", "criteria": "c1"},
        {"name": "狗", "criteria": "c2"},
        {"name": "鳥", "criteria": "c3"},
    ]},
    {"key": "gone", "question": "Q2", "categories": [{"name": "x", "criteria": ""}]},
]}


def test_no_change():
    d = diff_schema(OLD, copy.deepcopy(OLD))
    assert d == {"dimensions_added": [], "dimensions_removed": [], "categories": {}, "question_changed": []}


def test_positional_rename_and_dims():
    new = copy.deepcopy(OLD)
    new["dimensions"][0]["categories"][0]["name"] = "小貓咪圖片"
    new["dimensions"].pop(1)
    new["dimensions"].append({"key": "fresh", "question": "Q3", "categories": [{"name": "y"}]})
    d = diff_schema(OLD, new)
    assert d["dimensions_added"] == ["fresh"]
    assert d["dimensions_removed"] == ["gone"]
    assert d["categories"]["cat"] == {"added": [], "removed": [], "renamed": [["好貓咪圖片", "小貓咪圖片"]],
                                      "criteria_changed": []}
    assert d["question_changed"] == []


def test_explicit_rename_wins_over_position():
    new = copy.deepcopy(OLD)
    cats = new["dimensions"][0]["categories"]
    # remove 好貓咪圖片 at 0, rename 鳥 → 鳥類 explicitly, add 魚 at index 0
    new["dimensions"][0]["categories"] = [
        {"name": "魚", "criteria": "c0"}, cats[1], {"name": "鳥類", "criteria": "c3", "renamed_from": "鳥"}]
    d = diff_schema(OLD, new)["categories"]["cat"]
    assert ["鳥", "鳥類"] in d["renamed"]
    assert ["好貓咪圖片", "魚"] in d["renamed"]  # positional guess for the rest
    assert d["added"] == [] and d["removed"] == []


def test_added_removed_criteria_question():
    new = copy.deepcopy(OLD)
    dim = new["dimensions"][0]
    dim["question"] = "Q1 changed"
    dim["categories"][1]["criteria"] = "c2 new"
    dim["categories"].pop(2)  # remove 鳥 (last; no positional partner)
    dim["categories"].append({"name": "魚", "criteria": ""})
    dim["categories"].append({"name": "蛇", "criteria": ""})
    d = diff_schema(OLD, new)
    c = d["categories"]["cat"]
    # 魚 sits at index 2 where 鳥 was → rename; 蛇 is added
    assert c["renamed"] == [["鳥", "魚"]]
    assert c["added"] == ["蛇"]
    assert c["removed"] == []
    assert "狗" in c["criteria_changed"] and "魚" in c["criteria_changed"]
    assert d["question_changed"] == ["cat"]

    new2 = copy.deepcopy(OLD)
    new2["dimensions"][0]["categories"].pop(1)  # remove 狗; 鳥 shifts to index 1 (not added)
    c2 = diff_schema(OLD, new2)["categories"]["cat"]
    assert c2["removed"] == ["狗"] and c2["renamed"] == [] and c2["added"] == []

    new3 = copy.deepcopy(OLD)
    new3["dimensions"][0]["description"] = "D1 changed"
    assert diff_schema(OLD, new3)["question_changed"] == ["cat"]


def test_strip_renames():
    s = {"dimensions": [{"key": "a", "categories": [{"name": "n", "renamed_from": "o"}]}]}
    out = strip_renames(s)
    assert "renamed_from" not in out["dimensions"][0]["categories"][0]
    assert "renamed_from" in s["dimensions"][0]["categories"][0]


def _seed(conn):
    for i in range(1, 5):
        conn.execute("INSERT INTO bookmarks(id,url,title,account,created_at) VALUES (?,?,?,?,?)",
                     (i, f"https://e/{i}", f"t{i}", "a", "now"))
    tags.set_tag(conn, 1, "cat", "好貓咪圖片")
    tags.set_tag(conn, 2, "cat", "狗", source="ai")
    tags.set_tag(conn, 3, "cat", ["好貓咪圖片", "鳥"])
    tags.set_tag(conn, 4, "gone", "x")


def test_apply_actions(app):
    conn = dbmod.connect(app.config["DATABASE"])
    _seed(conn)
    res = apply_actions(conn, [
        {"type": "rename", "dim": "cat", "old": "好貓咪圖片", "new": "小貓咪圖片"},
        {"type": "clear_value", "dim": "cat", "value": "狗"},
        {"type": "drop_dim", "dim": "gone"},
        {"type": "rerun", "dim": "cat"},
    ])
    assert res == {"renamed": 2, "cleared": 1, "dropped": 1, "rerun": ["cat"]}
    t = tags.get_tags(conn)
    assert t[1]["cat"]["value"] == "小貓咪圖片"
    assert 2 not in t
    assert t[3]["cat"]["values"] == ["小貓咪圖片", "鳥"]
    assert 4 not in t


def test_apply_actions_rollback(app):
    conn = dbmod.connect(app.config["DATABASE"])
    _seed(conn)
    import pytest
    with pytest.raises(ValueError):
        apply_actions(conn, [{"type": "drop_dim", "dim": "gone"}, {"type": "bogus", "dim": "cat"}])
    assert tags.get_tags(conn)[4]["gone"]["value"] == "x"


def test_api_diff_and_apply(app, client):
    conn = dbmod.connect(app.config["DATABASE"])
    for i in (1, 2):
        conn.execute("INSERT INTO bookmarks(id,url,title,account,created_at) VALUES (?,?,?,?,?)",
                     (i, f"https://e/{i}", f"t{i}", "a", "now"))
    tags.set_tag(conn, 1, "topic", "程式開發")
    tags.set_tag(conn, 2, "intent", "常用工具")

    schema = client.get("/api/schema").get_json()
    new = copy.deepcopy(schema)
    new["dimensions"][0]["categories"][0] = {"name": "軟體開發", "criteria": "x", "renamed_from": "程式開發"}
    new["dimensions"] = [d for d in new["dimensions"] if d["key"] != "intent"]
    r = client.post("/api/schema/diff", json={"new_schema": new})
    assert r.status_code == 200
    d = r.get_json()
    assert d["categories"]["topic"]["renamed"] == [["程式開發", "軟體開發"]]
    assert d["dimensions_removed"] == ["intent"]

    r = client.post("/api/schema/diff", json={"new_schema": {"dimensions": [{"key": "BAD"}]}})
    assert r.status_code == 400

    r = client.post("/api/schema/apply", json={"new_schema": new, "actions": [
        {"type": "rename", "dim": "topic", "old": "程式開發", "new": "軟體開發"},
        {"type": "drop_dim", "dim": "intent"}]})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["result"]["renamed"] == 1 and body["result"]["dropped"] == 1 and body["jobs"] == []
    saved = json.loads(open(app.config["SCHEMA_PATH"], encoding="utf-8").read())
    assert saved["dimensions"][0]["categories"][0] == {"name": "軟體開發", "criteria": "x"}
    assert [x["key"] for x in saved["dimensions"]] == ["topic", "content_type"]
    t = tags.get_tags(conn)
    assert t[1]["topic"]["value"] == "軟體開發" and 2 not in t

    stats = client.get("/api/schema/stats").get_json()
    assert stats["counts"]["topic"] == {"軟體開發": 1} and stats["total_bookmarks"] == 2


def test_schema_page_and_download(client):
    r = client.get("/schema")
    assert r.status_code == 200 and "標籤定義" in r.get_data(as_text=True)
    html = r.get_data(as_text=True)
    assert "前往 LLM 設定" in html and "唯讀" not in html
    r = client.get("/api/schema/download")
    assert r.status_code == 200 and "attachment" in r.headers["Content-Disposition"]
    assert json.loads(r.get_data(as_text=True))["dimensions"]
    r = client.post("/api/schema/validate", json={"new_schema": "{bad json"})
    assert r.status_code == 400
