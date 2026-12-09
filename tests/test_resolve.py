import json
import sqlite3
from pathlib import Path

import pytest

from app import create_app
from app import db as dbmod
from app.services import job_runner, resolve, tags

GH_RULE = {"id": "gh", "name": "GitHub", "when": {"field": "host", "op": "domain_is", "value": "github.com"},
           "then": {"set": "程式碼庫"}}


class Boom:
    """An LLM client that must never be called."""
    def complete(self, *a, **k):
        raise AssertionError("LLM must not be called")


def _seed(app):
    conn = dbmod.connect(app.config["DATABASE"])
    rows = [(1, "https://github.com/pallets/flask", "Flask"), (2, "https://gist.github.com/x", "Gist"),
            (3, "https://docs.python.org/3/", "Python docs"), (4, "https://github.com/a/b", "Other repo")]
    for i, u, t in rows:
        conn.execute("INSERT INTO bookmarks(id,url,title,folder,account,created_at) VALUES (?,?,?,?,?,?)",
                     (i, u, t, "Dev", "a", "now"))
    conn.commit()
    return conn


def _set_rules(app, key="content_type", rules=None, **extra):
    p = Path(app.config["SCHEMA_PATH"])
    s = json.loads(p.read_text(encoding="utf-8"))
    for d in s["dimensions"]:
        if d["key"] == key:
            d["rules"] = rules if rules is not None else [GH_RULE]
            d["resolvers"] = ["rules", "ai"]
            d.update(extra)
    p.write_text(json.dumps(s, ensure_ascii=False), encoding="utf-8")


def cell(conn, bid, key="content_type"):
    return tags.get_tags(conn, [bid]).get(bid, {}).get(key)


def run(app, **kw):
    kw.setdefault("dim_key", "content_type")
    kw.setdefault("only_missing", False)
    jid = job_runner.start_classify_job(app, run_sync=True, **kw)
    conn = dbmod.connect(app.config["DATABASE"])
    try:
        return job_runner.get_job(conn, jid)
    finally:
        conn.close()


def test_precedence_rules_over_ai_then_default(app):
    conn = _seed(app)
    _set_rules(app, default="工具 / 服務")
    j = run(app)                      # default flow: rules, then AI (fake: first category)
    assert j["status"] == "done" and j["total"] == 4
    assert cell(conn, 1)["source"] == "rule" and cell(conn, 1)["value"] == "程式碼庫"
    assert cell(conn, 1)["rule_id"] == "gh" and not cell(conn, 1)["locked"]
    assert cell(conn, 3)["source"] == "ai" and cell(conn, 3)["value"] == "文件 / 參考"
    # rules-only run on a dim with a default: an AI cell is kept, empty cells get the default
    tags.clear_tag(conn, 3, "content_type")
    run(app, resolvers=["rules"], client=Boom())
    assert cell(conn, 3)["source"] == "default" and cell(conn, 3)["value"] == "工具 / 服務"


def test_resolve_cell_unit():
    dim = {"key": "k", "multi": False, "categories": [{"name": "A"}, {"name": "B"}], "default": "B",
           "rules": [{"id": "r", "when": {"field": "title", "op": "contains", "value": "x"}, "then": {"set": "A"}}]}
    assert resolve.resolve_cell({"title": "x1", "url": ""}, dim, {}, None) == ("A", "rule", "r", None)
    assert resolve.resolve_cell({"title": "y", "url": ""}, dim, {}, None) == ("B", "default", None, None)
    locked = {"value": "B", "source": "ai", "locked": True}
    assert resolve.decide_write(locked, resolve.Resolution("A", "rule", "r", None)) == ("keep", None)
    assert resolve.decide_write(locked, resolve.Resolution("A", "rule", "r", None), overwrite_locked=True)[0] == "write"
    assert resolve.decide_write({"value": "A", "source": "rule"}, None) == ("clear", None)
    assert resolve.decide_write({"value": "A", "source": "ai"}, None) == ("keep", None)
    assert resolve.decide_write({"value": "A", "source": "ai"}, resolve.Resolution("B", "default", None, None))[0] == "keep"


def test_rules_only_run_uses_no_llm(app, monkeypatch):
    conn = _seed(app)
    _set_rules(app)
    from app.services import llm_runtime

    def nope(*a, **k):
        raise AssertionError("no client may be built")
    monkeypatch.setattr(llm_runtime, "build_client", nope)
    # not run_sync: a rules-only job still runs inline
    jid = job_runner.start_classify_job(app, dim_key="content_type", only_missing=False,
                                        resolvers=["rules"], client=Boom())
    j = job_runner.get_job(conn, jid)
    assert j["status"] == "done" and j["done"] == j["total"] == 4
    assert {b: (cell(conn, b) or {}).get("source") for b in (1, 2, 3, 4)} == \
        {1: "rule", 2: "rule", 3: None, 4: "rule"}


def test_manual_is_locked_and_beats_rules(app, client):
    conn = _seed(app)
    _set_rules(app)
    r = client.post("/api/table/tag", json={"bookmark_id": 1, "dim_key": "content_type", "value": "工具 / 服務"})
    assert r.get_json()["tag"]["locked"] is True
    run(app, resolvers=["rules"])
    assert cell(conn, 1)["value"] == "工具 / 服務" and cell(conn, 1)["source"] == "manual"
    run(app, resolvers=["rules"], overwrite_locked=True)
    assert cell(conn, 1)["source"] == "rule" and not cell(conn, 1)["locked"]
    # the old parameter name still works
    tags.set_tag(conn, 1, "content_type", "工具 / 服務", source="manual")
    run(app, overwrite_manual=True, resolvers=["rules"])
    assert cell(conn, 1)["source"] == "rule"


def test_ai_override_locks_and_survives_rules(app):
    conn = _seed(app)
    _set_rules(app)
    run(app, resolvers=["rules"])
    assert cell(conn, 1)["source"] == "rule"
    run(app, bookmark_ids=[1, 2], resolvers=["ai"], lock=True)
    for b in (1, 2):
        c = cell(conn, b)
        assert c["source"] == "ai" and c["locked"] and c["value"] == "文件 / 參考"
    run(app, resolvers=["rules"])          # later rule apply: locked cells untouched
    assert cell(conn, 1)["source"] == "ai" and cell(conn, 4)["source"] == "rule"
    run(app)                               # full default flow too
    assert cell(conn, 2)["source"] == "ai" and cell(conn, 2)["locked"]


def test_unlock_returns_cell_to_rules(app, client):
    conn = _seed(app)
    _set_rules(app)
    run(app, bookmark_ids=[1], resolvers=["ai"], lock=True)
    r = client.post("/api/table/lock", json={"bookmark_ids": [1], "dim_key": None, "locked": False})
    assert r.get_json()["changed"] == 1
    assert not cell(conn, 1)["locked"]
    run(app, bookmark_ids=[1], resolvers=["rules"])
    assert cell(conn, 1)["source"] == "rule"
    r = client.post("/api/table/lock", json={"bookmark_id": 1, "dim_key": "content_type", "locked": True})
    assert r.get_json()["tag"]["locked"] is True


def test_stale_rule_cell_cleared_and_falls_through(app):
    conn = _seed(app)
    _set_rules(app)
    run(app, resolvers=["rules"])
    assert cell(conn, 2)["source"] == "rule"
    narrower = dict(GH_RULE, when={"field": "host", "op": "equals", "value": "github.com"})
    _set_rules(app, rules=[narrower])
    run(app, resolvers=["rules"])
    assert cell(conn, 2) is None and cell(conn, 1)["source"] == "rule"
    run(app, bookmark_ids=[2], resolvers=["rules"])
    _set_rules(app, rules=[])
    run(app)                               # default flow: no rule -> AI
    assert cell(conn, 1)["source"] == "ai"


def test_col_reference_order(app):
    conn = _seed(app)
    p = Path(app.config["SCHEMA_PATH"])
    s = json.loads(p.read_text(encoding="utf-8"))
    topic = s["dimensions"][0]
    topic["rules"] = [{"id": "t", "when": {"field": "col:content_type", "op": "equals", "value": "程式碼庫"},
                       "then": {"set": "程式開發"}}]
    topic["resolvers"] = ["rules"]
    s["dimensions"][1]["rules"] = [GH_RULE]
    s["dimensions"][1]["resolvers"] = ["rules"]
    p.write_text(json.dumps(s, ensure_ascii=False), encoding="utf-8")
    run(app, dim_key=None, resolvers=["rules"])
    # topic is listed first but depends on content_type: computed after it within one run
    assert cell(conn, 1, "topic")["value"] == "程式開發" and cell(conn, 3, "topic") is None


def test_cycle_rejected_on_save(client):
    s = client.get("/api/schema").get_json()
    s["dimensions"][0]["rules"] = [{"id": "a", "when": {"field": "col:intent", "op": "not_empty"}, "then": {"set": "設計"}}]
    s["dimensions"][2]["rules"] = [{"id": "b", "when": {"field": "col:topic", "op": "not_empty"}, "then": {"set": "常用工具"}}]
    r = client.post("/api/schema/apply", json={"new_schema": s, "actions": []})
    assert r.status_code == 400 and "循環" in r.get_json()["error"] and "topic → intent → topic" in r.get_json()["error"]


def test_v1_schema_behaves_as_before(tmp_path):
    v1 = {"version": 1, "dimensions": [{"key": "topic", "question": "q", "categories": [{"name": "甲"}, {"name": "乙"}]}]}
    sp = tmp_path / "schema.json"
    sp.write_text(json.dumps(v1, ensure_ascii=False), encoding="utf-8")
    app = create_app({"TESTING": True, "DATABASE": str(tmp_path / "t.db"), "SCHEMA_PATH": str(sp),
                      "LLM_BACKEND": "fake", "LLM_RETRY_DELAY": 0})
    conn = _seed(app)
    tags.set_tag(conn, 1, "topic", "乙", source="manual")
    j = run(app, dim_key=None, only_missing=True)
    assert j["status"] == "done" and j["total"] == 3
    assert cell(conn, 1, "topic")["value"] == "乙" and cell(conn, 2, "topic")["source"] == "ai"
    assert json.loads(sp.read_text(encoding="utf-8"))["version"] == 1   # file untouched by a run


def test_manual_rows_migrate_to_locked(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE bookmarks (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL, title TEXT, folder TEXT,
      account TEXT, added_at TEXT, modified_at TEXT, page_summary TEXT, created_at TEXT NOT NULL, UNIQUE(url, account));
    CREATE TABLE tags (bookmark_id INTEGER NOT NULL, dim_key TEXT NOT NULL, value TEXT NOT NULL,
      source TEXT NOT NULL DEFAULT 'manual', confidence REAL, updated_at TEXT NOT NULL, PRIMARY KEY (bookmark_id, dim_key));
    INSERT INTO bookmarks VALUES (1,'https://a','a','','',NULL,NULL,NULL,'now');
    INSERT INTO tags VALUES (1,'topic','設計','manual',NULL,'now'), (1,'intent','常用工具','ai',0.5,'now');
    """)
    conn.commit()
    conn.close()
    dbmod.init_db(path)
    dbmod.init_db(path)   # idempotent
    c = dbmod.connect(path)
    t = tags.get_tags(c)[1]
    assert t["topic"]["locked"] is True and t["intent"]["locked"] is False and t["topic"]["rule_id"] is None


# ------------------------------------------------------------------ endpoints
def test_rules_preview_endpoint(app, client):
    conn = _seed(app)
    tags.set_tag(conn, 4, "content_type", "工具 / 服務", source="manual")   # locked
    r = client.post("/api/rules/preview", json={"dim_key": "content_type", "rules": [GH_RULE]})
    d = r.get_json()
    assert d["matched"] == 3 and d["by_rule"] == {"gh": 3}
    assert d["would_change"] == 2 and d["blocked_by_lock"] == 1
    assert {s["id"] for s in d["samples"]} == {1, 2} and d["samples"][0]["new"] == "程式碼庫"
    assert d["samples"][0]["rule_id"] == "gh"
    assert tags.get_tags(conn, [1]) == {}           # no writes
    r = client.post("/api/rules/preview", json={"dim_key": "content_type", "rules": [GH_RULE], "bookmark_ids": [3]})
    assert r.get_json()["matched"] == 0
    bad = dict(GH_RULE, then={"set": "不存在"})
    r = client.post("/api/rules/preview", json={"dim_key": "content_type", "rules": [bad]})
    assert r.status_code == 400 and "不在此欄位的分類" in r.get_json()["error"]
    assert client.post("/api/rules/preview", json={"dim_key": "nope"}).status_code == 400


def test_classify_endpoint_resolvers_lock(app, client):
    conn = _seed(app)
    _set_rules(app)
    app.config["JOBS_RUN_SYNC"] = True
    r = client.post("/api/jobs/classify", json={"dim_key": "content_type", "only_missing": False,
                                                 "resolvers": ["rules"]})
    jid = r.get_json()["job_id"]
    j = client.get(f"/api/jobs/{jid}").get_json()
    assert j["status"] == "done" and j["params"]["resolvers"] == ["rules"]
    assert j["batch"]["count"] == 3
    r = client.post("/api/jobs/classify", json={"dim_key": "content_type", "bookmark_ids": [1],
                                                 "only_missing": False, "resolvers": ["ai"], "lock": True})
    assert cell(conn, 1)["source"] == "ai" and cell(conn, 1)["locked"]
    r = client.post("/api/jobs/classify", json={"dim_key": "content_type", "only_missing": False,
                                                 "resolvers": ["rules"], "overwrite_locked": True})
    assert cell(conn, 1)["source"] == "rule"
    assert client.post("/api/jobs/classify", json={"resolvers": ["magic"]}).status_code == 400


def test_schema_apply_with_rules_rerun(app, client):
    conn = _seed(app)
    tags.set_tag(conn, 4, "content_type", "工具 / 服務", source="manual")
    s = client.get("/api/schema").get_json()
    s["dimensions"][1]["rules"] = [GH_RULE]
    s["dimensions"][1]["resolvers"] = ["rules", "ai"]
    d = client.post("/api/schema/diff", json={"new_schema": s}).get_json()
    assert d["rules_changed"] == ["content_type"] and d["resolvers_changed"] == ["content_type"]
    r = client.post("/api/schema/apply", json={"new_schema": s, "actions": [
        {"type": "rerun", "dim": "content_type", "resolvers": ["rules"]}]})
    out = r.get_json()
    assert out["ok"] and out["jobs"][0]["status"] == "done" and out["jobs"][0]["resolvers"] == ["rules"]
    assert cell(conn, 1)["source"] == "rule" and cell(conn, 4)["source"] == "manual"
    assert out["schema"]["version"] == 2
    bad = client.post("/api/schema/apply", json={"new_schema": s, "actions": [
        {"type": "rerun", "dim": "content_type", "resolvers": ["x"]}]})
    assert bad.status_code == 400


def test_source_filter(app, client):
    conn = _seed(app)
    _set_rules(app)
    run(app, resolvers=["rules"])
    tags.set_tag(conn, 3, "topic", "設計", source="manual")
    html = client.get("/?f_source=rule").get_data(as_text=True)
    assert "Flask" in html and "Python docs" not in html
    html = client.get("/?f_source=locked").get_data(as_text=True)
    assert "Python docs" in html and "Flask" not in html


@pytest.mark.parametrize("only_missing", [True])
def test_only_missing_unchanged(app, only_missing):
    conn = _seed(app)
    _set_rules(app)
    tags.set_tag(conn, 1, "content_type", "工具 / 服務", source="ai")
    j = run(app, only_missing=only_missing, resolvers=["rules"])
    assert j["total"] == 3 and cell(conn, 1)["source"] == "ai"
