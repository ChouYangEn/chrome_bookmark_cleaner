import time

from app import db as dbmod
from app.llm.base import LLMConnectionError, LLMError
from app.services import job_runner, tags


def _seed(app, n=3):
    conn = dbmod.connect(app.config["DATABASE"])
    for i in range(1, n + 1):
        conn.execute("INSERT INTO bookmarks(id,url,title,folder,account,created_at) VALUES (?,?,?,?,?,?)",
                     (i, f"https://e/{i}", f"t{i}", "Dev", "a", "now"))
    conn.commit()
    return conn


def _job(conn, jid):
    return job_runner.get_job(conn, jid)


def test_sync_job_all_dims(app):
    conn = _seed(app)
    tags.set_tag(conn, 1, "topic", "設計", source="manual")
    jid = job_runner.start_classify_job(app, run_sync=True)
    j = _job(conn, jid)
    assert j["status"] == "done" and j["total"] == 3 * 3 - 1 and j["done"] == j["total"]
    t = tags.get_tags(conn)
    assert t[1]["topic"] == {**t[1]["topic"], "value": "設計", "source": "manual"}
    assert t[2]["topic"]["value"] == "程式開發" and t[2]["topic"]["source"] == "ai"
    assert t[2]["topic"]["confidence"] == 0.5
    assert t[3]["content_type"]["value"] == "文件 / 參考"


def test_only_missing_and_overwrite(app):
    conn = _seed(app, 2)
    tags.set_tag(conn, 1, "topic", "設計", source="manual")
    tags.set_tag(conn, 2, "topic", "其他", source="ai")
    jid = job_runner.start_classify_job(app, dim_key="topic", run_sync=True)
    assert _job(conn, jid)["total"] == 0
    jid = job_runner.start_classify_job(app, dim_key="topic", only_missing=False, run_sync=True)
    assert _job(conn, jid)["total"] == 1
    t = tags.get_tags(conn)
    assert t[1]["topic"]["value"] == "設計" and t[2]["topic"]["value"] == "程式開發"
    jid = job_runner.start_classify_job(app, dim_key="topic", bookmark_ids=[1], only_missing=False,
                                        overwrite_manual=True, run_sync=True)
    assert _job(conn, jid)["total"] == 1
    assert tags.get_tags(conn)[1]["topic"] == {**tags.get_tags(conn)[1]["topic"],
                                               "value": "程式開發", "source": "ai"}


def test_connection_failure_retries_then_stops(app):
    conn = _seed(app, 5)
    calls = {"n": 0}

    class Down:
        def complete(self, *a, **k):
            calls["n"] += 1
            raise LLMConnectionError("refused")

    jid = job_runner.start_classify_job(app, dim_key="topic", run_sync=True, client=Down())
    j = _job(conn, jid)
    # offline: 1 call + TRANSIENT_RETRIES retries on the first item, then stop; items stay unfinished
    assert calls["n"] == 1 + job_runner.TRANSIENT_RETRIES
    assert j["status"] == "failed" and "refused" in j["error"] and j["done"] == 0
    assert j["failure"]["kind_hint"] == "offline"


def test_per_item_errors_keep_going(app):
    conn = _seed(app, 4)
    calls = {"n": 0}

    class Flaky:
        def complete(self, prompt, **k):
            calls["n"] += 1
            if calls["n"] == 2:
                raise LLMError("bad item")
            if calls["n"] == 3:
                return "garbage"
            return '{"value": "其他", "confidence": 0.8}'

    jid = job_runner.start_classify_job(app, dim_key="topic", run_sync=True, client=Flaky())
    j = _job(conn, jid)
    assert j["status"] == "done" and j["done"] == 4
    assert "1 筆 LLM 錯誤" in j["error"] and "1 筆無法解析" in j["error"]
    assert len(tags.get_tags(conn)) == 2


def test_cancel_queued_job(app):
    conn = _seed(app, 1)
    jid = job_runner.start_classify_job(app, run_sync=False)
    job_runner.cancel_job(app.config["DATABASE"], jid)
    deadline = time.time() + 10
    while _job(conn, jid)["status"] not in ("done", "cancelled", "failed") and time.time() < deadline:
        time.sleep(0.05)
    assert _job(conn, jid)["status"] in ("cancelled", "done")


def test_cancel_running_job(app):
    conn = _seed(app, 50)
    import threading
    started = threading.Event()

    class Slow:
        def complete(self, *a, **k):
            started.set()
            time.sleep(0.02)
            return '{"value": "其他"}'

    jid = job_runner.start_classify_job(app, dim_key="topic", client=Slow())
    assert started.wait(10)
    job_runner.cancel_job(app.config["DATABASE"], jid)
    deadline = time.time() + 10
    while _job(conn, jid)["status"] == "running" and time.time() < deadline:
        time.sleep(0.05)
    j = _job(conn, jid)
    assert j["status"] == "cancelled" and j["done"] < 50


def test_api_endpoints(app, client):
    conn = _seed(app, 2)
    r = client.post("/api/jobs/classify", json={"dim_key": "intent"})
    jid = r.get_json()["job_id"]
    deadline = time.time() + 10
    while time.time() < deadline:
        j = client.get(f"/api/jobs/{jid}").get_json()
        if j["status"] in ("done", "failed", "cancelled"):
            break
        time.sleep(0.05)
    assert j["status"] == "done" and j["total"] == 2 and j["params"]["dim_key"] == "intent"
    assert tags.get_tags(conn)[1]["intent"]["value"] == "常用工具"
    jobs = client.get("/api/jobs").get_json()["jobs"]
    assert jobs[0]["id"] == jid
    assert client.get("/api/jobs/nope").status_code == 404
    assert client.post("/api/jobs/nope/cancel").status_code == 404
    assert client.post("/api/jobs/classify", json={"bookmark_ids": "x"}).status_code == 400


def test_apply_starts_rerun_job(app, client):
    app.config["JOBS_RUN_SYNC"] = True
    conn = _seed(app, 2)
    schema = client.get("/api/schema").get_json()
    schema["dimensions"].append({"key": "new_dim", "question": "新問題？",
                                 "categories": [{"name": "甲", "criteria": "a"}, {"name": "乙"}]})
    d = client.post("/api/schema/diff", json={"new_schema": schema}).get_json()
    assert d["dimensions_added"] == ["new_dim"]
    r = client.post("/api/schema/apply", json={"new_schema": schema,
                                               "actions": [{"type": "rerun", "dim": "new_dim"}]}).get_json()
    assert len(r["jobs"]) == 1
    j = client.get(f"/api/jobs/{r['jobs'][0]['job_id']}").get_json()
    assert j["status"] == "done" and j["total"] == 2
    assert tags.get_tags(conn)[2]["new_dim"]["value"] == "甲"


def test_llm_test_endpoint(client, app):
    r = client.get("/api/llm/test").get_json()
    assert r["ok"] is True and r["type"] == "fake"
    bad = {"name": "LM", "type": "local_openai", "base_url": "http://127.0.0.1:9/v1", "timeout": 5}
    r = client.post("/api/llm/test", json={"source": bad, "send": True}).get_json()
    assert r["ok"] is False and "連不到 http://127.0.0.1:9/v1" in r["error"] and "埠號" in r["error"]
    assert [s["status"] for s in r["steps"]] == ["skip", "fail"]


def test_stale_jobs_marked_failed(app):
    conn = dbmod.connect(app.config["DATABASE"])
    conn.execute("INSERT INTO jobs(id,kind,status,created_at) VALUES ('old','classify','running','x')")
    conn.commit()
    job_runner.mark_stale_jobs(app.config["DATABASE"])
    assert _job(conn, "old")["status"] == "failed"
