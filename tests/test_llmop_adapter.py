"""Offline tests for the LLMOP backend (app/llm/llmop_adapter.py)."""
import json
import sys
import types

import pytest
import requests

from app import create_app
from app.llm import get_llm_client
from app.llm.base import LLMConnectionError, LLMError
from app.llm.llmop_adapter import LLMOPClient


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


def chat_reply(content, finish="stop"):
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}]}


@pytest.fixture
def posts(monkeypatch):
    """Patch requests.post; tests push responses into `queue`, calls land in `calls`."""
    state = {"queue": [], "calls": []}

    def fake_post(url, json=None, headers=None, timeout=None):
        state["calls"].append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        item = state["queue"].pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(requests, "post", fake_post)
    return state


# ---------------------------------------------------------------- http mode
def test_create_app_with_llmop_backend(tmp_path, posts):
    app = create_app({"TESTING": True, "DATABASE": str(tmp_path / "t.db"),
                      "SCHEMA_PATH": str(tmp_path / "schema.json"), "LLM_BACKEND": "llmop",
                      "LLMOP_MODEL": "qwen3.5:9b"})
    with app.app_context():
        client = get_llm_client(app.config)
    assert isinstance(client, LLMOPClient)
    assert client.mode == "http"
    assert client.base_url == "http://127.0.0.1:8781/v1"
    posts["queue"].append(FakeResp(data=chat_reply('{"value": "x"}')))
    assert client.complete("hi", system="sys") == '{"value": "x"}'
    call = posts["calls"][0]
    assert call["url"] == "http://127.0.0.1:8781/v1/chat/completions"
    assert call["json"]["model"] == "qwen3.5:9b"
    assert call["json"]["messages"][0] == {"role": "system", "content": "sys"}
    assert call["json"]["stream"] is False
    assert "Authorization" not in call["headers"]  # keyless local endpoint


def test_http_sends_key_and_falls_back_to_llm_model(posts):
    c = LLMOPClient({"LLMOP_BASE_URL": "https://h.example/secret/v1/", "LLMOP_API_KEY": "sk-llop-abc",
                     "LLM_MODEL": "m1", "LLMOP_TIMEOUT": "30"})
    posts["queue"].append(FakeResp(data=chat_reply("ok")))
    assert c.complete("p", max_tokens=10) == "ok"
    call = posts["calls"][0]
    assert call["url"] == "https://h.example/secret/v1/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer sk-llop-abc"
    assert call["json"]["model"] == "m1" and call["json"]["max_tokens"] == 10
    assert call["timeout"] == 30.0


def test_empty_thinking_reply_is_retried_with_more_tokens(posts):
    c = LLMOPClient({})
    posts["queue"] += [FakeResp(data=chat_reply("", "length")), FakeResp(data=chat_reply("done"))]
    assert c.complete("p", max_tokens=512) == "done"
    assert [x["json"]["max_tokens"] for x in posts["calls"]] == [512, 2048]


def test_connection_error_maps_to_llm_connection_error(posts):
    c = LLMOPClient({})
    posts["queue"].append(requests.exceptions.ConnectionError("refused"))
    with pytest.raises(LLMConnectionError):
        c.complete("p")


@pytest.mark.parametrize("resp,needle", [
    (FakeResp(401, {"error": {"code": "invalid_api_key", "message": "bad"}}), "LLMOP_API_KEY"),
    (FakeResp(403, {"error": {"code": "encryption_required", "message": "x"}}), "LLMOP_PROFILE"),
    (FakeResp(429, {"error": {"code": "tokens_limit_exceeded", "message": "x"}}, {"Retry-After": "60"}), "60"),
    (FakeResp(404, None, text="not found"), "API 連結"),
])
def test_http_errors(posts, resp, needle):
    c = LLMOPClient({})
    posts["queue"].append(resp)
    with pytest.raises(LLMError) as ei:
        c.complete("p")
    assert needle in str(ei.value)


def test_embed_http(posts):
    c = LLMOPClient({"LLMOP_MODEL": "m"})
    posts["queue"].append(FakeResp(data={"data": [{"index": 1, "embedding": [0.0, 1.0]},
                                                   {"index": 0, "embedding": [1.0, 0.0]}]}))
    assert c.embed(["a", "b"]) == [[1.0, 0.0], [0.0, 1.0]]
    assert posts["calls"][0]["url"].endswith("/v1/embeddings")


def test_embed_unsupported_returns_none_and_is_remembered(posts):
    c = LLMOPClient({})
    posts["queue"].append(FakeResp(501, {"error": {"code": "not_supported", "message": "no"}}))
    assert c.embed(["a"]) is None
    assert c.embed(["a"]) is None
    assert len(posts["calls"]) == 1


def test_embed_disabled(posts):
    assert LLMOPClient({"LLMOP_EMBED": "0"}).embed(["a"]) is None
    assert posts["calls"] == []


def test_bad_mode():
    with pytest.raises(LLMError):
        LLMOPClient({"LLMOP_MODE": "nope"})
    with pytest.raises(LLMError):
        LLMOPClient({"LLMOP_MODE": "sdk"})


# ---------------------------------------------------------------- sdk mode (fake package)
class FakeSdkError(Exception):
    def __init__(self, code, message="", *, status=None, retry_after=None, kind_hint="unknown"):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status
        self.retry_after, self.kind_hint = retry_after, kind_hint


@pytest.fixture
def fake_sdk(monkeypatch):
    calls = []

    class FakeClient:
        transport = "plain"
        profile = types.SimpleNamespace(api_link="https://h.example/s", api_key="sk-llop-k")
        behaviour = {"raise": None}

        @classmethod
        def from_profile(cls, name, home=None):
            calls.append(("from_profile", name, home))
            if name == "missing":
                raise FakeSdkError("profile_not_found", "no", kind_hint="bad_request")
            return cls()

        def chat(self, body, *, model=None, max_tokens=None, deadline=None):
            calls.append(("chat", body, model, max_tokens, deadline))
            if self.behaviour["raise"]:
                raise self.behaviour["raise"]
            return chat_reply("sdk-ok")

    llmop = types.ModuleType("llmop")
    sdk = types.ModuleType("llmop.sdk")
    sdk.Client, sdk.SdkError = FakeClient, FakeSdkError
    llmop.sdk = sdk
    monkeypatch.setitem(sys.modules, "llmop", llmop)
    monkeypatch.setitem(sys.modules, "llmop.sdk", sdk)
    return types.SimpleNamespace(calls=calls, Client=FakeClient)


def test_sdk_mode_complete(fake_sdk):
    c = LLMOPClient({"LLMOP_PROFILE": "home", "LLMOP_HOME": "/x", "LLM_TIMEOUT": 50})
    assert c.mode == "sdk"
    assert c.complete("p", temperature=0.2, max_tokens=64) == "sdk-ok"
    assert fake_sdk.calls[0] == ("from_profile", "home", "/x")
    _, body, model, tokens, deadline = fake_sdk.calls[1]
    assert body["messages"] == [{"role": "user", "content": "p"}] and body["temperature"] == 0.2
    assert tokens == 64 and deadline == 50.0


def test_sdk_errors_mapped(fake_sdk):
    c = LLMOPClient({"LLMOP_PROFILE": "home"})
    fake_sdk.Client.behaviour["raise"] = FakeSdkError("worker_disconnected", "x", kind_hint="offline")
    with pytest.raises(LLMConnectionError):
        c.complete("p")
    fake_sdk.Client.behaviour["raise"] = FakeSdkError("link_changed", "x", kind_hint="link_changed")
    with pytest.raises(LLMError, match="set-link"):
        c.complete("p")
    fake_sdk.Client.behaviour["raise"] = None
    with pytest.raises(LLMError, match="add-plain"):
        LLMOPClient({"LLMOP_PROFILE": "missing"}).complete("p")


def test_sdk_plain_profile_embeds_via_http(fake_sdk, posts):
    c = LLMOPClient({"LLMOP_PROFILE": "home"})
    posts["queue"].append(FakeResp(data={"data": [{"index": 0, "embedding": [0.5]}]}))
    assert c.embed(["a"]) == [[0.5]]
    assert posts["calls"][0]["url"] == "https://h.example/s/v1/embeddings"
    assert posts["calls"][0]["headers"]["Authorization"] == "Bearer sk-llop-k"


def test_sdk_e2e_profile_has_no_embeddings(fake_sdk, posts):
    fake_sdk.Client.transport = "e2e"
    try:
        assert LLMOPClient({"LLMOP_PROFILE": "home"}).embed(["a"]) is None
    finally:
        fake_sdk.Client.transport = "plain"
    assert posts["calls"] == []


def test_sdk_missing_package_gives_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "llmop", None)
    monkeypatch.setitem(sys.modules, "llmop.sdk", None)
    with pytest.raises(LLMError, match="pip install"):
        LLMOPClient({"LLMOP_PROFILE": "home"})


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
    sdk.add_plain("https://api.example.test/abcdefghijklmnop", "sk-llop-" + "x" * 32,
                  profile="tiny", home=str(tmp_path))
    c = LLMOPClient({"LLMOP_PROFILE": "tiny", "LLMOP_HOME": str(tmp_path)})
    assert c.complete("hello", max_tokens=32) == "real-sdk-ok"
    assert seen and seen[0].url.path.endswith("/v1/chat/completions")
    assert json.loads(seen[0].content)["max_tokens"] == 32
