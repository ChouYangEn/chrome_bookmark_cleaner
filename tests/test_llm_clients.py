"""LLM client layer: factory per source type, error classification (guide 2.5),
thinking-model empty-reply ladder (guide 2.2), LLMOP SDK profile client (guide 2.7)."""
import json
import sys
import types

import pytest
import requests

from app.llm import FakeSourceClient, get_llm_client
from app.llm import errors as E
from app.llm.base import LLMConnectionError, LLMError, visible_text
from app.llm.llmop_adapter import LLMOPProfileClient
from app.llm.openai_compat import OpenAICompatClient
from app.llm.sources import blank_source, from_legacy_config


class FakeResp:
    def __init__(self, status=200, data=None, headers=None, text=None):
        self.status_code = status
        self._data = data
        self.headers = headers or {}
        self.text = text if text is not None else json.dumps(data) if data is not None else ""

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


def chat_reply(content, finish="stop", completion_tokens=None, prompt_tokens=10):
    d = {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}]}
    if completion_tokens is not None:
        d["usage"] = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}
    return d


@pytest.fixture
def http(monkeypatch):
    """Patch requests.post/get; tests push responses into `queue`, calls land in `calls`."""
    state = {"queue": [], "calls": []}

    def fake(method):
        def f(url, json=None, headers=None, timeout=None):
            state["calls"].append({"method": method, "url": url, "json": json, "headers": headers,
                                   "timeout": timeout})
            item = state["queue"].pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return f

    monkeypatch.setattr(requests, "post", fake("POST"))
    monkeypatch.setattr(requests, "get", fake("GET"))
    return state


def src(type_="local_openai", **kw):
    s = blank_source(type_)
    s["timeout"] = None   # default for the kind (like a freshly added source)
    s.update(kw)
    return s


# ---------------------------------------------------------------- factory
def test_factory_per_type(fake_sdk):
    assert isinstance(get_llm_client(src("local_openai")), OpenAICompatClient)
    assert isinstance(get_llm_client(src("llmop_http")), OpenAICompatClient)
    assert isinstance(get_llm_client(src("llmop_profile", profile="home")), LLMOPProfileClient)
    assert isinstance(get_llm_client(src("fake")), FakeSourceClient)
    # legacy env-style config keeps working
    assert isinstance(get_llm_client({"LLM_BACKEND": "fake"}), FakeSourceClient)
    c = get_llm_client({"LLM_BACKEND": "llmop", "LLM_MODEL_Q6": "m6", "LLMOP_API_KEY": "sk-test-abc"})
    assert isinstance(c, OpenAICompatClient) and c.source_type == "llmop_http"
    assert c.base_url == "http://127.0.0.1:8781/v1" and c.model == "m6" and c.api_key == "sk-test-abc"


def test_local_request_shape(http):
    c = get_llm_client(src("local_openai", base_url="http://127.0.0.1:5555/v1/", model=""))
    http["queue"].append(FakeResp(data=chat_reply('{"value": "x"}', completion_tokens=5)))
    assert c.complete("hi", system="sys") == '{"value": "x"}'
    call = http["calls"][0]
    assert call["url"] == "http://127.0.0.1:5555/v1/chat/completions"
    assert "model" not in call["json"]                  # empty model -> server's loaded model
    assert call["json"]["max_tokens"] == 8192           # explicit, never 1024
    assert call["json"]["messages"][0] == {"role": "system", "content": "sys"}
    assert call["json"]["stream"] is False and "Authorization" not in call["headers"]
    assert call["timeout"] == 600


def test_quant_slots_pick_model(http):
    s = src("local_openai", model="base", model_q6="qwen-q6", model_q8="qwen-q8", active_slot="q8")
    c = get_llm_client(s)
    assert c.model == "qwen-q8"
    s["active_slot"] = "q6"
    assert get_llm_client(s).model == "qwen-q6"
    s["active_slot"] = ""
    assert get_llm_client(s).model == "base"


def test_llmop_http_key_from_env(http, monkeypatch):
    monkeypatch.setenv("MY_LLMOP_KEY", "sk-test-fromenv")
    c = get_llm_client(src("llmop_http", base_url="https://h.example/secret/v1", api_key_env="MY_LLMOP_KEY",
                           model="m"))
    http["queue"].append(FakeResp(data=chat_reply("ok")))
    assert c.complete("p", max_tokens=10) == "ok"
    call = http["calls"][0]
    assert call["headers"]["Authorization"] == "Bearer sk-test-fromenv"
    assert call["timeout"] == 95                        # plain through the tunnel


# ---------------------------------------------------------------- error classification
@pytest.mark.parametrize("resp,kind,code", [
    (FakeResp(401, {"error": {"code": "key_expired", "message": "x"}}), "auth", "key_expired"),
    (FakeResp(403, {"error": {"code": "key_disabled", "message": "x"}}), "auth", "key_disabled"),
    (FakeResp(403, {"error": {"code": "encryption_required", "message": "x"}}), "bad_request", "encryption_required"),
    (FakeResp(404, {"error": {"code": "model_not_found", "message": "x"}}), "bad_request", "model_not_found"),
    (FakeResp(404, None, text="<html>not found</html>"), "link_changed", ""),
    (FakeResp(400, {"error": {"code": "context_length_exceeded", "message": "x"}}), "bad_request",
     "context_length_exceeded"),
    (FakeResp(429, {"error": {"code": "tokens_limit_exceeded", "message": "x"}}, {"Retry-After": "30"}),
     "rate", "tokens_limit_exceeded"),
    (FakeResp(429, {"error": {"code": "quota_exceeded", "message": "x"}}, {"Retry-After": "600"}),
     "quota", "quota_exceeded"),
    (FakeResp(502, {"error": {"code": "backend_error", "message": "x"}}), "server", "backend_error"),
    (FakeResp(502, None, text="Bad gateway"), "offline", ""),
    (FakeResp(530, None, text="cf"), "offline", ""),
    (FakeResp(504, {"error": {"code": "backend_timeout", "message": "x"}}), "timeout", "backend_timeout"),
    (FakeResp(524, None, text="cf timeout"), "timeout", ""),
    (FakeResp(500, {"error": {"code": "internal_error", "message": "x"}}), "server", "internal_error"),
    (FakeResp(418, {"error": {"message": "teapot"}}), "bad_request", ""),
])
def test_http_error_table(resp, kind, code):
    e = E.from_http(resp, source_type="llmop_http")
    assert e.kind_hint == kind and e.code == code
    assert isinstance(e, LLMError)
    assert isinstance(e, LLMConnectionError) == (kind == "offline")


def test_http_error_details():
    e = E.from_http(FakeResp(403, {"error": {"code": "encryption_required", "message": "x"}}))
    assert "有效" in e.message and "設定檔" in e.message     # the key is VALID, not "invalid"
    e = E.from_http(FakeResp(429, {"error": {"code": "rate_limit_exceeded"}}, {"Retry-After": "600"}))
    assert e.retry_after == 600 and "10 分鐘" in e.message
    relay = E.from_http(FakeResp(524, None, text="x"))
    backend = E.from_http(FakeResp(504, {"error": {"code": "backend_timeout"}}))
    assert relay.timeout_cause == "relay_cut" and "Cloudflare" in relay.message and "調長逾時沒有用" in relay.message
    assert backend.timeout_cause == "backend_timeout" and "通知" in backend.message
    # a local server's non-JSON 404 is a wrong path, not a changed link
    e = E.from_http(FakeResp(404, None, text="nope"), source_type="local_openai", url="http://x:1/")
    assert e.kind_hint == "bad_request" and "/v1" in e.message


def test_requests_exceptions(http):
    c = get_llm_client(src("local_openai", base_url="http://127.0.0.1:1235/v1", timeout=7))
    http["queue"].append(requests.exceptions.ConnectionError("refused"))
    with pytest.raises(LLMConnectionError) as ei:
        c.complete("p")
    assert ei.value.kind_hint == "offline"
    assert "連不到 http://127.0.0.1:1235/v1" in ei.value.message and "埠號" in ei.value.message
    http["queue"].append(requests.exceptions.ReadTimeout("slow"))
    with pytest.raises(LLMError) as ei:
        c.complete("p")
    assert ei.value.kind_hint == "timeout" and ei.value.timeout_cause == "our_timeout"
    assert "7 秒" in ei.value.message and "設定" in ei.value.message


def test_sdk_error_mapping():
    class SdkErr(Exception):
        def __init__(self, code, kind, status=None, retry_after=None):
            self.code, self.kind_hint, self.status, self.retry_after = code, kind, status, retry_after
            self.message = "m"
    assert E.from_sdk(SdkErr("timeout", "timeout", 524)).timeout_cause == "relay_cut"
    assert E.from_sdk(SdkErr("backend_timeout", "timeout", 504)).timeout_cause == "backend_timeout"
    assert E.from_sdk(SdkErr("timeout", "timeout")).timeout_cause == "our_timeout"
    e = E.from_sdk(SdkErr("link_changed", "link_changed", 404), profile="home")
    assert e.kind_hint == "link_changed" and "set-link --profile home" in e.message
    e = E.from_sdk(SdkErr("model_unavailable", "bad_request"))
    assert e.kind_hint == "bad_request"              # SDK kind_hint is used as-is
    e = E.from_sdk(SdkErr("quota_exceeded", "quota", 429, 120))
    assert e.kind_hint == "quota" and e.retry_after == 120 and "2 分鐘" in e.message


# ---------------------------------------------------------------- thinking models
def test_visible_text_strips_think():
    assert visible_text("<think>long reasoning</think>\n  ") == ""
    assert visible_text("<think>never closed") == ""
    assert visible_text("<think>x</think>{\"value\": 1}") == '{"value": 1}'


def test_empty_reply_ladder_local(http):
    c = get_llm_client(src("local_openai"))
    http["queue"] += [FakeResp(data=chat_reply("<think>…</think>", "length", completion_tokens=8192)),
                      FakeResp(data=chat_reply("", "length", completion_tokens=16384)),
                      FakeResp(data=chat_reply('{"value": "a"}', "stop", completion_tokens=900))]
    retries = []
    c.on_retry = lambda attempt, tokens: retries.append((attempt, tokens))
    assert c.complete("p") == '{"value": "a"}'
    assert [x["json"]["max_tokens"] for x in http["calls"]] == [8192, 16384, 32768]
    assert retries == [(1, 16384), (2, 32768)]


def test_empty_reply_gives_up_after_two_retries(http):
    c = get_llm_client(src("local_openai"))
    http["queue"] += [FakeResp(data=chat_reply("", "length")) for _ in range(3)]
    with pytest.raises(LLMError) as ei:
        c.complete("p")
    assert ei.value.code == "empty_reply" and len(http["calls"]) == 3


def test_output_capped_stops_retrying(http):
    c = get_llm_client(src("local_openai"))
    http["queue"] += [FakeResp(data=chat_reply("", "length", completion_tokens=2048)),
                      FakeResp(data=chat_reply("", "length", completion_tokens=2048))]
    with pytest.raises(LLMError) as ei:
        c.complete("p")
    assert ei.value.code == "output_capped" and "服務提供者限制了單次輸出" in ei.value.message
    assert len(http["calls"]) == 2


def test_plain_tunnel_does_not_retry_when_too_slow(http):
    c = get_llm_client(src("llmop_http", base_url="https://api.example.test/secret/v1"),
                       tokens_per_second=35)
    http["queue"].append(FakeResp(data=chat_reply("", "length", completion_tokens=8192)))
    with pytest.raises(LLMError) as ei:
        c.complete("p")
    assert ei.value.code == "too_long_for_plain" and "改用加密" in ei.value.message
    assert len(http["calls"]) == 1               # 16384 / 35 tok/s > 95 s -> no retry


def test_plain_tunnel_retries_when_fast_enough(http):
    c = get_llm_client(src("llmop_http", base_url="https://api.example.test/secret/v1"),
                       tokens_per_second=500)
    http["queue"] += [FakeResp(data=chat_reply("", "length")), FakeResp(data=chat_reply("ok"))]
    assert c.complete("p") == "ok"


def test_call_logger_has_no_content(http):
    recs = []
    c = get_llm_client(src("local_openai", name="LM"), call_logger=recs.append)
    http["queue"].append(FakeResp(data=chat_reply("SECRET ANSWER", completion_tokens=3)))
    c.complete("SECRET PROMPT")
    http["queue"].append(FakeResp(401, {"error": {"code": "invalid_api_key"}}))
    with pytest.raises(LLMError):
        c.complete("SECRET PROMPT")
    assert recs[0]["ok"] and recs[0]["completion_tokens"] == 3 and recs[0]["source"] == "LM"
    assert not recs[1]["ok"] and recs[1]["kind_hint"] == "auth" and recs[1]["code"] == "invalid_api_key"
    assert "SECRET" not in json.dumps(recs)


def test_embed(http):
    c = get_llm_client(src("local_openai", model="m"))
    http["queue"].append(FakeResp(data={"data": [{"index": 1, "embedding": [0.0, 1.0]},
                                                  {"index": 0, "embedding": [1.0, 0.0]}]}))
    assert c.embed(["a", "b"]) == [[1.0, 0.0], [0.0, 1.0]]
    http["queue"].append(FakeResp(501, {"error": {"code": "not_supported"}}))
    c2 = get_llm_client(src("local_openai"))
    assert c2.embed(["a"]) is None and c2.embed(["a"]) is None
    assert len(http["calls"]) == 2


def test_list_models_context_length(http):
    c = get_llm_client(src("local_openai"))
    http["queue"].append(FakeResp(data={"data": [{"id": "qwen", "context_length": 32768}, {"id": "e"}]}))
    assert c.list_models() == [{"id": "qwen", "owned_by": "", "context_length": 32768},
                               {"id": "e", "owned_by": "", "context_length": None}]


def test_legacy_seed_does_not_copy_env_keys(monkeypatch):
    monkeypatch.setenv("LLMOP_API_KEY", "sk-test-envkey")
    s = from_legacy_config({"LLM_BACKEND": "llmop", "LLMOP_API_KEY": "sk-test-envkey",
                            "LLMOP_BASE_URL": "https://api.example.test/s/v1"})
    assert s["api_key"] == "" and s["api_key_env"] == "LLMOP_API_KEY" and s["timeout"] == 95
    s = from_legacy_config({"LLM_BACKEND": "llmop", "LLMOP_PROFILE": "home"})
    assert s["type"] == "llmop_profile" and s["profile"] == "home"


# ---------------------------------------------------------------- llmop_profile (fake SDK)
class FakeSdkError(Exception):
    def __init__(self, code, message="", *, status=None, retry_after=None, kind_hint="unknown"):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status
        self.retry_after, self.kind_hint = retry_after, kind_hint


@pytest.fixture
def fake_sdk(monkeypatch):
    calls = []

    class FakeClient:
        transport = "e2e"
        profile = types.SimpleNamespace(api_link="https://h.example/s", api_key="sk-test-k")
        script = []   # exceptions / replies for successive chat() calls

        @classmethod
        def from_profile(cls, name, home=None):
            calls.append(("from_profile", name, home))
            if name == "missing":
                raise FakeSdkError("profile_not_found", "no", kind_hint="bad_request")
            return cls()

        def chat(self, body, *, model=None, max_tokens=None, deadline=None):
            calls.append(("chat", body, model, max_tokens, deadline))
            item = self.script.pop(0) if self.script else chat_reply("sdk-ok", completion_tokens=4)
            if isinstance(item, Exception):
                raise item
            return item

        def models(self):
            return [types.SimpleNamespace(id="m1", owned_by="", context_length=None)]

        def close(self):
            calls.append(("close",))

    llmop = types.ModuleType("llmop")
    sdk = types.ModuleType("llmop.sdk")
    sdk.Client, sdk.SdkError = FakeClient, FakeSdkError
    sdk.list_profiles = lambda home=None: ["home"]
    llmop.sdk = sdk
    monkeypatch.setitem(sys.modules, "llmop", llmop)
    monkeypatch.setitem(sys.modules, "llmop.sdk", sdk)
    FakeClient.script = []
    return types.SimpleNamespace(calls=calls, Client=FakeClient)


def test_profile_complete(fake_sdk):
    c = get_llm_client(src("llmop_profile", profile="home", llmop_home="/x", timeout=700))
    assert c.complete("p", temperature=0.2) == "sdk-ok"
    assert fake_sdk.calls[0] == ("from_profile", "home", "/x")
    _, body, model, tokens, deadline = [x for x in fake_sdk.calls if x[0] == "chat"][0]
    assert body["messages"] == [{"role": "user", "content": "p"}] and body["temperature"] == 0.2
    assert tokens == 8192 and deadline == 700 and model is None


def test_profile_link_changed_recreates_client_once(fake_sdk):
    fake_sdk.Client.script = [FakeSdkError("link_changed", "x", status=404, kind_hint="link_changed")]
    c = get_llm_client(src("llmop_profile", profile="home"))
    assert c.complete("p") == "sdk-ok"
    assert [x[0] for x in fake_sdk.calls].count("from_profile") == 2
    # still link_changed after re-reading the profile -> tell the user
    fake_sdk.Client.script = [FakeSdkError("link_changed", "x", kind_hint="link_changed")] * 2
    c = get_llm_client(src("llmop_profile", profile="home"))
    with pytest.raises(LLMError) as ei:
        c.complete("p")
    assert ei.value.kind_hint == "link_changed" and "更換 API 連結" in ei.value.message


def test_profile_errors(fake_sdk):
    fake_sdk.Client.script = [FakeSdkError("worker_disconnected", "x", kind_hint="offline")]
    with pytest.raises(LLMConnectionError):
        get_llm_client(src("llmop_profile", profile="home")).complete("p")
    with pytest.raises(LLMError) as ei:
        get_llm_client(src("llmop_profile", profile="missing")).complete("p")
    assert ei.value.code == "profile_not_found" and "同一個使用者" in ei.value.message


def test_profile_e2e_has_no_embeddings(fake_sdk, http):
    assert get_llm_client(src("llmop_profile", profile="home")).embed(["a"]) is None
    assert http["calls"] == []


def test_profile_plain_embeds_via_http(fake_sdk, http):
    fake_sdk.Client.transport = "plain"
    try:
        http["queue"].append(FakeResp(data={"data": [{"index": 0, "embedding": [0.5]}]}))
        assert get_llm_client(src("llmop_profile", profile="home")).embed(["a"]) == [[0.5]]
    finally:
        fake_sdk.Client.transport = "e2e"
    assert http["calls"][0]["url"] == "https://h.example/s/v1/embeddings"
    assert http["calls"][0]["headers"]["Authorization"] == "Bearer sk-test-k"


def test_sdk_missing_package_gives_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "llmop", None)
    monkeypatch.setitem(sys.modules, "llmop.sdk", None)
    with pytest.raises(LLMError, match="pip install"):
        get_llm_client(src("llmop_profile", profile="home"))


# ---------------------------------------------------------------- real SDK, mocked network
def test_real_sdk_plain_profile(tmp_path, monkeypatch):
    sdk = pytest.importorskip("llmop.sdk")
    httpx = pytest.importorskip("httpx")
    import llmop.sdk.client as sdk_client

    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=chat_reply("real-sdk-ok"))

    monkeypatch.setattr(sdk_client, "default_http",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    sdk.add_plain("https://api.example.test/abcdefghijklmnop", "sk-" + "llop-" + "x" * 32,
                  profile="tiny", home=str(tmp_path))
    c = get_llm_client(src("llmop_profile", profile="tiny", llmop_home=str(tmp_path)))
    assert c.is_plain_via_tunnel() and c.timeout == 95
    assert c.complete("hello", max_tokens=32) == "real-sdk-ok"
    assert seen and seen[0].url.path.endswith("/v1/chat/completions")
    assert json.loads(seen[0].content)["max_tokens"] == 32
