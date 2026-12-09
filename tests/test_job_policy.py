"""Job runner failure policy (INTEGRATION_GUIDE 2.5 / 2.6)."""
import pytest

from app import db as dbmod
from app.llm.base import LLMConnectionError, LLMError
from app.llm.sources import blank_source
from app.services import job_runner, llm_runtime, llm_settings, tags

OK = '{"value": "其他", "confidence": 0.9}'


def _seed(app, n=3):
    conn = dbmod.connect(app.config["DATABASE"])
    for i in range(1, n + 1):
        conn.execute("INSERT INTO bookmarks(id,url,title,folder,account,created_at) VALUES (?,?,?,?,?,?)",
                     (i, f"https://e/{i}", f"t{i}", "Dev", "a", "now"))
    conn.commit()
    return conn


class Scripted:
    """complete() pops the next item of `script` (an exception or a reply); default OK."""

    def __init__(self, name, script=None):
        self.name, self.script, self.calls = name, list(script or []), 0

    def complete(self, prompt, **k):
        self.calls += 1
        item = self.script.pop(0) if self.script else OK
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def sources(app, monkeypatch):
    """Primary 'Home' + fallback 'Backup'; build_client returns the Scripted client per name."""
    home = blank_source("fake", "Home")
    backup = blank_source("fake", "Backup")
    backup["allow_as_fallback"] = True
    other = blank_source("fake", "NoFallback")
    clients = {"Home": Scripted("Home"), "Backup": Scripted("Backup"), "NoFallback": Scripted("NoFallback")}

    def save(auto=False):
        llm_settings.save(app.config, {"sources": [home, backup, other], "primary": home["id"],
                                       "auto_fallback": auto})
    save()

    def fake_build(config, source=None, **kw):
        src = llm_runtime.resolve_source(config, source)
        return clients[src["name"]], src
    monkeypatch.setattr(llm_runtime, "build_client", fake_build)
    clients["save"] = save
    return clients


def _run(app, **kw):
    conn = dbmod.connect(app.config["DATABASE"])
    jid = job_runner.start_classify_job(app, dim_key="topic", run_sync=True, **kw)
    return job_runner.get_job(conn, jid), conn


def test_auth_stops_immediately(app, sources):
    _seed(app, 3)
    sources["Home"].script = [LLMError("key 過期", kind_hint="auth", code="key_expired")]
    j, conn = _run(app)
    assert j["status"] == "failed" and j["done"] == 0 and sources["Home"].calls == 1
    assert j["failure"]["kind_hint"] == "auth" and j["failure"]["source"] == "Home"
    assert "「Home」失敗：key 過期" in j["error"]
    assert sources["Backup"].calls == 0          # never silently switched


def test_link_changed_message(app, sources):
    _seed(app, 1)
    sources["Home"].script = [LLMError("API 連結已更換，請到 LLM 設定更換連結", kind_hint="link_changed")]
    j, _ = _run(app)
    assert j["failure"]["kind_hint"] == "link_changed" and "更換連結" in j["error"]


def test_rate_short_wait_then_retry(app, sources, monkeypatch):
    _seed(app, 2)
    slept = []
    monkeypatch.setattr(job_runner, "_sleep", lambda conn, jid, s: slept.append(s) or True)
    sources["Home"].script = [LLMError("額度", kind_hint="rate", retry_after=30)]
    j, conn = _run(app)
    assert j["status"] == "done" and j["done"] == 2 and slept == [30]
    assert len(tags.get_tags(conn)) == 2


def test_rate_long_wait_pauses_job(app, sources, monkeypatch):
    _seed(app, 2)
    monkeypatch.setattr(job_runner, "_sleep", lambda *a: pytest.fail("must not wait 30 minutes"))
    sources["Home"].script = [LLMError("額度暫時用完，約 30 分鐘後恢復", kind_hint="quota", retry_after=1800)]
    j, _ = _run(app)
    assert j["status"] == "failed" and j["failure"]["kind_hint"] == "quota"
    assert j["failure"]["retry_after"] == 1800 and "30 分鐘" in j["error"]


def test_offline_retries_then_succeeds(app, sources):
    _seed(app, 2)
    sources["Home"].script = [LLMConnectionError("down"), LLMError("502", kind_hint="server")]
    j, _ = _run(app)
    assert j["status"] == "done" and j["done"] == 2 and sources["Home"].calls == 4


def test_offline_gives_up_and_offers_fallback(app, sources, client):
    _seed(app, 3)
    sources["Home"].script = [LLMConnectionError("down")] * 3
    j, conn = _run(app)
    assert j["status"] == "failed" and j["done"] == 0 and sources["Backup"].calls == 0
    api = client.get(f"/api/jobs/{j['id']}").get_json()
    assert api["fallback_options"] == ["Backup"] and api["can_retry"]
    # user explicitly picks the fallback: the job resumes there
    r = client.post(f"/api/jobs/{j['id']}/retry", json={"source": "Backup"}).get_json()
    deadline = __import__("time").time() + 10
    while True:
        j2 = client.get(f"/api/jobs/{r['job_id']}").get_json()
        if j2["status"] in ("done", "failed", "cancelled") or __import__("time").time() > deadline:
            break
        __import__("time").sleep(0.05)
    assert j2["status"] == "done" and j2["source"] == "Backup" and j2["params"]["retry_of"] == j["id"]
    assert sources["Backup"].calls == 3


def test_auto_fallback_switches_but_not_for_trust(app, sources):
    _seed(app, 2)
    sources["save"](auto=True)
    sources["Home"].script = [LLMError("key", kind_hint="auth")]
    j, _ = _run(app)
    assert j["status"] == "done" and j["source"] == "Backup" and "自動改用「Backup」" in j["note"]
    assert sources["NoFallback"].calls == 0       # not marked allow_as_fallback

    sources["Home"].script = [LLMError("簽章公鑰對不上", kind_hint="trust", code="bad_signature")]
    sources["Backup"].calls = 0
    j, _ = _run(app, only_missing=False)
    assert j["status"] == "failed" and j["failure"]["kind_hint"] == "trust" and sources["Backup"].calls == 0


def test_retry_resumes_rerun_all_job(app, sources):
    _seed(app, 4)
    sources["Home"].script = [OK, OK, LLMError("x", kind_hint="bad_request", code="model_not_found")]
    j, conn = _run(app, only_missing=False)
    assert j["status"] == "failed" and j["done"] == 2
    sources["Home"].calls = 0
    jid = job_runner.retry_job(app, j["id"], run_sync=True)
    j2 = job_runner.get_job(conn, jid)
    assert j2["status"] == "done" and j2["params"]["skip_items"] == 2 and j2["total"] == 2
    assert sources["Home"].calls == 2


def test_item_level_errors_continue(app, sources):
    _seed(app, 3)
    sources["Home"].script = [OK, LLMError("524", kind_hint="timeout", timeout_cause="relay_cut")]
    j, _ = _run(app)
    assert j["status"] == "done" and j["done"] == 3 and "1 筆 LLM 錯誤" in j["error"]


def test_api_classify_accepts_source(app, sources, client):
    app.config["JOBS_RUN_SYNC"] = True
    _seed(app, 1)
    r = client.post("/api/jobs/classify", json={"dim_key": "topic", "source": "Backup"}).get_json()
    j = client.get(f"/api/jobs/{r['job_id']}").get_json()
    assert j["status"] == "done" and j["source"] == "Backup" and sources["Backup"].calls == 1
    r = client.post(f"/api/jobs/{r['job_id']}/retry", json={"source": "nope"})
    assert r.status_code == 400
