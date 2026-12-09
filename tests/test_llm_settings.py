"""LLM settings store, /settings page + API, connection test, llm_calls logging."""
import json

import pytest
import requests

from app import db as dbmod
from app.llm.sources import blank_source
from app.services import llm_runtime, llm_settings


def _cfg(app):
    return app.config


def _save(app, sources, primary=None, **kw):
    data = {"sources": sources, "primary": primary or sources[0]["id"], **kw}
    return llm_settings.save(_cfg(app), data)


# ---------------------------------------------------------------- store
def test_seed_from_env_config_without_writing(app):
    path = llm_settings.settings_path(app.config)
    assert path.parent == __import__("pathlib").Path(app.config["DATABASE"]).parent
    data = llm_settings.load(app.config)
    assert data["seeded"] and data["sources"][0]["type"] == "fake"
    assert not path.exists()   # seeding never writes; saving does


def test_seed_local_lmstudio_drops_placeholder(tmp_path):
    cfg = {"DATABASE": str(tmp_path / "x.db"), "LLM_BACKEND": "openai_compat", "LLM_PROVIDER": "lmstudio"}
    s = llm_settings.load(cfg)["sources"][0]
    assert s["type"] == "local_openai" and s["name"] == "LM Studio"
    assert s["model"] == "" and s["timeout"] == 600 and s["max_tokens"] == 8192


def test_save_and_reload_roundtrip(app):
    a = blank_source("local_openai", "LM Studio Q6")
    a.update(base_url="http://127.0.0.1:41343/v1", model_q6="qwen-q6", model_q8="qwen-q8", active_slot="q8")
    b = blank_source("llmop_http", "Gateway")
    b.update(api_key="sk-test-secretvalue1234", allow_as_fallback=True)
    saved = _save(app, [a, b], primary=a["id"])
    assert saved["revision"] == 1
    data = llm_settings.load(app.config)
    assert "seeded" not in data and data["primary"] == a["id"]
    assert [s["name"] for s in data["sources"]] == ["LM Studio Q6", "Gateway"]
    assert data["sources"][1]["api_key"] == "sk-test-secretvalue1234"
    assert llm_settings.find_source(data)["name"] == "LM Studio Q6"
    assert llm_settings.find_source(data, "Gateway")["id"] == b["id"]
    assert [s["name"] for s in llm_settings.fallback_candidates(data, ["LM Studio Q6"])] == ["Gateway"]
    # public view never contains the key
    pub = json.dumps(llm_settings.public(data), ensure_ascii=False)
    assert "secretvalue" not in pub and "sk-test-…1234" in pub
    assert _save(app, data["sources"], primary=a["id"])["revision"] == 2


@pytest.mark.parametrize("mutate,needle", [
    (lambda s: s.update(base_url="localhost:1234"), "網址格式"),
    (lambda s: s.update(name=""), "請填名稱"),
    (lambda s: s.update(timeout=2), "逾時"),
    (lambda s: s.update(max_tokens=0), "max_tokens"),
    (lambda s: s.update(api_key_env="BAD-NAME"), "環境變數"),
])
def test_validation(app, mutate, needle):
    s = blank_source("local_openai")
    mutate(s)
    with pytest.raises(llm_settings.SettingsError) as ei:
        _save(app, [s])
    assert any(needle in e for e in ei.value.errors)


def test_plain_tunnel_timeout_capped_at_100(app):
    s = blank_source("llmop_http", "Tunnel")
    s.update(base_url="https://api.example.test/secret/v1", timeout=300)
    with pytest.raises(llm_settings.SettingsError) as ei:
        _save(app, [s])
    assert "5～100" in ei.value.errors[0] and "Cloudflare" in ei.value.errors[0]
    s["timeout"] = 95
    _save(app, [s])


def test_duplicate_names_and_disabled_primary(app):
    a, b = blank_source("local_openai", "X"), blank_source("local_openai", "X")
    with pytest.raises(llm_settings.SettingsError, match="重複"):
        _save(app, [a, b])
    b["name"] = "Y"
    a["enabled"] = False
    with pytest.raises(llm_settings.SettingsError, match="停用"):
        _save(app, [a, b], primary=a["id"])


def test_merge_keeps_secret_unless_changed(app):
    s = blank_source("llmop_http", "G")
    s["api_key"] = "sk-test-keepme000000"
    stored = _save(app, [s])
    pub = llm_settings.public(stored)["sources"][0]
    merged = llm_settings.merge_incoming(stored, {"primary": s["id"], "sources": [dict(pub, api_key=None)]})
    assert merged["sources"][0]["api_key"] == "sk-test-keepme000000"
    merged = llm_settings.merge_incoming(stored, {"sources": [dict(pub, api_key="sk-test-new")]})
    assert merged["sources"][0]["api_key"] == "sk-test-new"
    merged = llm_settings.merge_incoming(stored, {"sources": [dict(pub, api_key="", api_key_clear=True)]})
    assert merged["sources"][0]["api_key"] == ""
    dup = dict(pub, id="newid123", name="G2", copy_key_from=s["id"])
    merged = llm_settings.merge_incoming(stored, {"sources": [pub, dup]})
    assert merged["sources"][1]["api_key"] == "sk-test-keepme000000"


def test_settings_changes_apply_without_restart(app):
    a = blank_source("fake", "F1")
    _save(app, [a])
    _, src = llm_runtime.build_client(app.config)
    assert src["name"] == "F1"
    b = blank_source("fake", "F2")
    _save(app, [a, b], primary=b["id"])
    _, src = llm_runtime.build_client(app.config)
    assert src["name"] == "F2"


# ---------------------------------------------------------------- page + API
def test_settings_page_renders(client):
    html = client.get("/settings").get_data(as_text=True)
    assert "LLM 設定" in html and "settings.js" in html and 'href="/settings"' in html
    assert "唯讀" not in html


def test_api_get_and_save(client, app):
    r = client.get("/api/llm/settings").get_json()
    assert r["settings"]["seeded"] and "sdk" in r and r["defaults"]["max_tokens"] == 8192
    src = blank_source("local_openai", "LM Studio")
    src.update(base_url="http://127.0.0.1:41343/v1", api_key="sk-local-abcdefgh1234")
    r = client.post("/api/llm/settings", json={"primary": src["id"], "auto_fallback": True, "sources": [src]})
    body = r.get_json()
    assert r.status_code == 200 and body["ok"]
    assert body["settings"]["auto_fallback"] is True
    assert "abcdefgh" not in json.dumps(body)
    stored = json.loads(llm_settings.settings_path(app.config).read_text(encoding="utf-8"))
    assert stored["sources"][0]["api_key"] == "sk-local-abcdefgh1234"
    bad = dict(src, base_url="nope")
    r = client.post("/api/llm/settings", json={"primary": src["id"], "sources": [bad]})
    assert r.status_code == 400 and any("網址" in e for e in r.get_json()["errors"])
    # quick Q6/Q8 toggle
    src2 = dict(src, model_q6="m6", model_q8="m8")
    client.post("/api/llm/settings", json={"primary": src["id"], "sources": [src2]})
    r = client.post("/api/llm/slot", json={"source": "LM Studio", "slot": "q8"}).get_json()
    assert r["settings"]["sources"][0]["effective_model"] == "m8"


def test_schema_page_links_to_settings(client):
    html = client.get("/schema").get_data(as_text=True)
    assert 'href="/settings"' in html and "前往 LLM 設定" in html and "唯讀，請以環境變數修改" not in html


# ---------------------------------------------------------------- connection test
class R:
    def __init__(self, status, data=None, text=None, headers=None):
        self.status_code, self._d, self.headers = status, data, headers or {}
        self.text = text if text is not None else json.dumps(data)

    def json(self):
        if self._d is None:
            raise ValueError
        return self._d


def _local(**kw):
    s = blank_source("local_openai", "LM")
    s.update(base_url="http://127.0.0.1:41343/v1", **kw)
    return s


def test_connection_test_refused_stops_at_step2(app, monkeypatch):
    def boom(*a, **k):
        raise requests.exceptions.ConnectionError("refused")
    monkeypatch.setattr(requests, "get", boom)
    r = llm_runtime.connection_test(app.config, _local(), send=True)
    assert not r["ok"]
    assert [(s["n"], s["status"]) for s in r["steps"]] == [(1, "skip"), (2, "fail")]
    assert "連不到 http://127.0.0.1:41343/v1" in r["steps"][1]["message"]
    assert "LM Studio／Ollama 已啟動並開啟 Server" in r["steps"][1]["message"]


def test_connection_test_all_steps_local(app, monkeypatch):
    monkeypatch.setattr(requests, "get", lambda url, **k: R(200, {"data": [{"id": "qwen"}]}))
    monkeypatch.setattr(requests, "post", lambda url, **k: R(200, {"choices": [
        {"message": {"content": ""}, "finish_reason": "length"}], "usage": {"completion_tokens": 1}}))
    r = llm_runtime.connection_test(app.config, _local(model="other"), send=True)
    assert r["ok"]
    st = {s["n"]: s for s in r["steps"]}
    assert st[3]["status"] == "skip" and st[4]["status"] == "warn" and "other" in st[4]["message"]
    assert st[5]["status"] == "pass" and "空白也算通過" in st[5]["message"]
    r = llm_runtime.connection_test(app.config, _local(model="qwen"), send=False)
    assert r["ok"] and r["steps"][-1]["status"] == "skip"


def test_connection_test_no_models(app, monkeypatch):
    monkeypatch.setattr(requests, "get", lambda url, **k: R(200, {"data": []}))
    r = llm_runtime.connection_test(app.config, _local(), send=True)
    assert not r["ok"] and r["steps"][-1]["n"] == 4 and r["steps"][-1]["status"] == "fail"


def test_connection_test_gateway_link_changed_and_key(app, monkeypatch):
    gw = blank_source("llmop_http", "GW")
    gw.update(base_url="https://api.example.test/secret/v1", api_key="sk-test-x", timeout=95)
    monkeypatch.setattr(requests, "get", lambda url, **k: R(404, None, text="<html>404</html>"))
    r = llm_runtime.connection_test(app.config, gw)
    assert r["steps"][-1]["n"] == 2 and "連結換了" in r["steps"][-1]["message"]

    def get(url, **k):
        if url.endswith("/models"):
            return R(200, {"data": [{"id": "m"}]})
        return R(403, {"error": {"code": "encryption_required", "message": "e2e only"}})
    monkeypatch.setattr(requests, "get", get)
    r = llm_runtime.connection_test(app.config, gw)
    last = r["steps"][-1]
    assert last["n"] == 3 and last["status"] == "fail" and "有效" in last["message"]


def test_connection_test_profile_not_found(app, tmp_path):
    pytest.importorskip("llmop.sdk")
    s = blank_source("llmop_profile", "P")
    s.update(profile="nosuch", llmop_home=str(tmp_path / "home"))
    r = llm_runtime.connection_test(app.config, s)
    assert r["steps"] == [r["steps"][0]] and r["steps"][0]["status"] == "fail"
    assert "找不到設定檔「nosuch」" in r["steps"][0]["message"]


def test_api_llm_test_with_unsaved_source(client, monkeypatch):
    def boom(*a, **k):
        raise requests.exceptions.ConnectionError("refused")
    monkeypatch.setattr(requests, "get", boom)
    r = client.post("/api/llm/test", json={"source": _local()}).get_json()
    assert r["ok"] is False and r["error"].startswith("第 2 步")


# ---------------------------------------------------------------- logging + stats
def test_llm_calls_logging_has_no_content(app, monkeypatch):
    s = _local(model="qwen")
    _save(app, [s])
    monkeypatch.setattr(requests, "post", lambda url, **k: R(200, {"choices": [
        {"message": {"content": "TOP-SECRET-REPLY"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 40}}))
    client, _ = llm_runtime.build_client(app.config)
    client.complete("TOP-SECRET-PROMPT")
    conn = dbmod.connect(app.config["DATABASE"])
    rows = [dict(r) for r in conn.execute("SELECT * FROM llm_calls")]
    cols = {r[1] for r in conn.execute("PRAGMA table_info(llm_calls)")}
    assert cols == {"id", "ts", "source", "seconds", "prompt_tokens", "completion_tokens", "finish_reason",
                    "kind_hint", "code", "ok"}
    assert len(rows) == 1 and rows[0]["ok"] == 1 and rows[0]["completion_tokens"] == 40
    assert "SECRET" not in json.dumps(rows)
    st = llm_runtime.source_stats(app.config["DATABASE"])["LM"]
    assert st["calls"] == 1 and st["ok_rate"] == 1.0 and st["last_error"] is None
