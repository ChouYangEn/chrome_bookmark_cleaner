import io
import json

from app import db as dbmod
from app.services import history, job_runner, tags


def _seed(app, n=3):
    conn = dbmod.connect(app.config["DATABASE"])
    for i in range(1, n + 1):
        conn.execute("INSERT INTO bookmarks(id,url,title,folder,account,created_at) VALUES (?,?,?,?,?,?)",
                     (i, f"https://github.com/r{i}", f"t{i}", "Dev", "a", "now"))
    conn.commit()
    return conn


def batches(client, **q):
    return client.get("/api/history/batches", query_string=q).get_json()["batches"]


def entries(client, bid):
    return client.get(f"/api/history/batches/{bid}").get_json()["entries"]


def cell(conn, bid, key="topic"):
    return tags.get_tags(conn, [bid]).get(bid, {}).get(key)


def test_manual_edit_logged_grouped_and_noop_skipped(app, client):
    conn = _seed(app)
    for v in ("設計", "設計", "其他"):
        client.post("/api/table/tag", json={"bookmark_id": 1, "dim_key": "topic", "value": v})
    client.post("/api/table/tag", json={"bookmark_id": 2, "dim_key": "topic", "value": "設計"})
    b = batches(client)
    assert len(b) == 1 and b[0]["actor"] == "manual" and b[0]["title"] == "手動修改" and b[0]["count"] == 3
    es = entries(client, b[0]["id"])
    assert [(e["bookmark_id"], e["old"] and e["old"]["value"], e["new"]["value"]) for e in es] == \
        [(1, None, "設計"), (1, "設計", "其他"), (2, None, "設計")]
    assert es[0]["new"]["locked"] is True and es[0]["new"]["source"] == "manual"
    assert es[0]["conflict"] is True and es[1]["conflict"] is False


def test_ai_job_and_rules_run_logged(app, client):
    conn = _seed(app)
    jid = job_runner.start_classify_job(app, dim_key="topic", run_sync=True)
    jid2 = job_runner.start_classify_job(app, dim_key="topic", run_sync=True)   # nothing to do
    b = batches(client)
    assert len(b) == 1 and b[0]["actor"] == "ai_job" and b[0]["job_id"] == jid and b[0]["count"] == 3
    assert "AI 分類 topic" in b[0]["title"] and jid2
    s = client.get("/api/schema").get_json()
    s["dimensions"][0]["rules"] = [{"id": "gh", "when": {"field": "host", "op": "domain_is", "value": "github.com"},
                                    "then": {"set": "程式開發"}}]
    s["dimensions"][0]["resolvers"] = ["rules", "ai"]
    client.post("/api/schema/apply", json={"new_schema": s, "actions": [
        {"type": "rerun", "dim": "topic", "resolvers": ["rules"]}]})
    b = batches(client)
    assert [x["actor"] for x in b[:2]] == ["rules", "schema_apply"]
    assert b[0]["count"] == 3 and b[1]["kinds"] == {"schema": 1}
    e = entries(client, b[0]["id"])[0]
    assert e["old"]["source"] == "ai" and e["new"]["source"] == "rule" and e["new"]["rule_id"] == "gh"


def test_rename_migration_logged(app, client):
    conn = _seed(app)
    tags.set_tag(conn, 1, "topic", "設計", source="ai")
    s = client.get("/api/schema").get_json()
    s["dimensions"][0]["categories"][2]["name"] = "視覺設計"
    client.post("/api/schema/apply", json={"new_schema": s, "actions": [
        {"type": "rename", "dim": "topic", "old": "設計", "new": "視覺設計"}]})
    b = batches(client)[0]
    assert b["actor"] == "schema_apply" and "標籤改名：設計 → 視覺設計" in b["title"]
    assert b["kinds"] == {"tag": 1, "schema": 1}


def test_reimport_logged(app, client):
    conn = _seed(app)
    csv = "id,url,topic\n1,https://github.com/r1,設計\n".encode("utf-8")
    from tests.test_export import token_of  # reuse helper
    r = client.post("/export/reimport", data={"file": (io.BytesIO(csv), "t.csv"), "source": "manual"},
                    content_type="multipart/form-data")
    tok = token_of(r.get_data(as_text=True))
    client.post("/export/reimport/confirm", data={"token": tok})
    b = batches(client)[0]
    assert b["actor"] == "reimport" and b["title"] == "回匯：t.csv" and b["count"] == 1
    assert cell(conn, 1)["value"] == "設計" and cell(conn, 1)["locked"]


def test_selective_and_whole_batch_restore_and_restore_of_restore(app, client):
    conn = _seed(app)
    job_runner.start_classify_job(app, dim_key="topic", run_sync=True)
    bid = batches(client)[0]["id"]
    es = entries(client, bid)
    p = client.post("/api/history/restore/preview", json={"entry_ids": [es[0]["id"]]}).get_json()
    assert p["counts"] == {"ok": 1}
    r = client.post("/api/history/restore", json={"entry_ids": [es[0]["id"]]}).get_json()
    assert r["restored"] == 1 and cell(conn, 1) is None and cell(conn, 2) is not None
    rb = batches(client)[0]
    assert rb["actor"] == "restore" and rb["title"].startswith("還原：AI 分類 topic")
    assert batches(client)[1]["status"] == "partial"
    # whole batch: the already-reverted entry is skipped
    r = client.post("/api/history/restore", json={"batch_id": bid}).get_json()
    assert r["restored"] == 2 and r["skipped"] == {"reverted": 1}
    assert tags.get_tags(conn) == {}
    assert batches(client, show_reverted=0)[0]["actor"] == "restore"
    # restore of the first restore brings cell 1 back exactly
    r = client.post("/api/history/restore", json={"batch_id": rb["id"]}).get_json()
    assert r["restored"] == 1
    c = cell(conn, 1)
    assert c["value"] == "程式開發" and c["source"] == "ai" and c["confidence"] == 0.5


def test_conflict_skipped_unless_forced_and_lock_state_kept(app, client):
    conn = _seed(app)
    with history.batch(conn, "manual", "手動修改"):
        tags.set_tag(conn, 1, "topic", "設計", source="manual")
    conn.commit()
    first = batches(client)[0]["id"]
    with history.batch(conn, "lock", "解除鎖定"):
        tags.set_locked(conn, 1, "topic", False)
    conn.commit()
    job_runner.start_classify_job(app, dim_key="topic", bookmark_ids=[1], only_missing=False, run_sync=True)
    assert cell(conn, 1)["value"] == "程式開發"
    p = client.post("/api/history/restore/preview", json={"batch_id": first}).get_json()
    assert p["counts"] == {"conflict": 1} and p["entries"][0]["current"]["value"] == "程式開發"
    r = client.post("/api/history/restore", json={"batch_id": first}).get_json()
    assert r["restored"] == 0 and cell(conn, 1)["value"] == "程式開發"
    # restoring the AI job batch (no conflict) puts back the unlocked manual cell exactly
    ai = batches(client)[0]["id"]
    client.post("/api/history/restore", json={"batch_id": ai})
    c = cell(conn, 1)
    assert c["value"] == "設計" and c["source"] == "manual" and c["locked"] is False
    tags.set_tag(conn, 1, "topic", "其他", source="ai")
    r = client.post("/api/history/restore", json={"batch_id": first, "force_conflicts": True}).get_json()
    assert r["restored"] == 1 and cell(conn, 1) is None


def test_bookmark_delete_restore_with_tags(app, client):
    conn = _seed(app)
    tags.set_tag(conn, 2, "topic", "設計", source="manual")
    tags.set_tag(conn, 2, "intent", "常用工具", source="ai", confidence=0.7)
    d = client.post("/api/table/delete", json={"ids": [2, 3]}).get_json()
    assert d["deleted"] == 2 and d["batch_id"]
    b = batches(client)[0]
    assert b["actor"] == "delete" and b["kinds"] == {"bookmark": 2}
    es = entries(client, b["id"])
    e2 = next(e for e in es if e["bookmark_id"] == 2)
    assert e2["title"] == "t2" and e2["n_tags"] == 2 and e2["action"] == "deleted"
    assert client.get("/api/history/batches", query_string={"bookmark": "t2"}).get_json()["total"] == 1
    r = client.post("/api/history/restore", json={"entry_ids": [e2["id"]]}).get_json()
    assert r["restored"] == 1
    t = tags.get_tags(conn, [2])[2]
    assert t["topic"]["locked"] and t["intent"]["confidence"] == 0.7
    assert conn.execute("SELECT title FROM bookmarks WHERE id=2").fetchone()[0] == "t2"
    # restoring again is impossible (already reverted); restoring the restore deletes it again
    assert client.post("/api/history/restore/preview", json={"entry_ids": [e2["id"]]}).get_json()["counts"] == {"reverted": 1}
    client.post("/api/history/restore", json={"batch_id": batches(client)[0]["id"]})
    assert conn.execute("SELECT COUNT(*) FROM bookmarks WHERE id=2").fetchone()[0] == 0


def test_import_clear_logged(app, client):
    _seed(app)
    client.post("/import/clear")
    b = batches(client)[0]
    assert b["actor"] == "delete" and b["count"] == 3 and b["title"] == "清空所有資料"


def test_schema_snapshot_restore_through_diff_flow(app, client):
    _seed(app)
    original = client.get("/api/schema").get_json()
    s = json.loads(json.dumps(original))
    s["dimensions"] = s["dimensions"][:2]
    client.post("/api/schema/apply", json={"new_schema": s, "actions": []})
    b = batches(client)[0]
    e = entries(client, b["id"])[0]
    assert e["kind"] == "schema" and e["has_old"]
    snap = client.get(f"/api/history/schema/{e['id']}").get_json()
    assert len(snap["old"]["dimensions"]) == 3 and len(snap["new"]["dimensions"]) == 2
    # the snapshot is restored with the normal diff / confirm / apply flow
    d = client.post("/api/schema/diff", json={"new_schema": snap["old"]}).get_json()
    assert d["dimensions_added"] == ["intent"]
    client.post("/api/schema/apply", json={"new_schema": snap["old"], "actions": []})
    assert client.get("/api/schema").get_json() == original
    assert client.post("/api/history/restore/preview", json={"entry_ids": [e["id"]]}).get_json()["counts"] == {"schema": 1}


def test_filters_purge_and_page(app, client):
    conn = _seed(app)
    tags.set_tag(conn, 1, "topic", "設計", source="ai")      # implicit batch
    with history.batch(conn, "manual", "x"):
        tags.set_tag(conn, 2, "intent", "常用工具")
    conn.commit()
    assert {b["actor"] for b in batches(client)} == {"system", "manual"}
    assert [b["title"] for b in batches(client, dim="intent")] == ["x"]
    assert [b["title"] for b in batches(client, actor="system")] == ["其他變更"]
    assert batches(client, bookmark="2")[0]["title"] == "x"
    assert batches(client, **{"from": "2999-01-01"}) == []
    conn.execute("UPDATE change_batches SET ts='2000-01-01T00:00:00+00:00' WHERE title='x'")
    conn.commit()
    assert client.post("/api/history/purge", json={"days": 90}).get_json()["deleted_batches"] == 1
    assert conn.execute("SELECT COUNT(*) FROM change_log").fetchone()[0] == 1
    html = client.get("/history").get_data(as_text=True)
    assert "變更紀錄" in html
