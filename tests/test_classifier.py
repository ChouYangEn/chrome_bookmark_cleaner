from app.llm.base import FakeLLMClient, LLMError
from app.services import classifier
from app.services.classifier import build_prompt, classify, match_category, parse_answer

DIM = {
    "key": "topic", "question": "主題是什麼？", "description": "依內容判斷", "multi": False,
    "categories": [
        {"name": "程式開發", "criteria": "程式語言、框架"},
        {"name": "AI / 機器學習", "criteria": "LLM、模型"},
        {"name": "其他", "criteria": "都不符合時"},
    ],
}
MULTI = dict(DIM, key="tags", multi=True)
BM = {"id": 1, "title": "Flask docs", "url": "https://flask.palletsprojects.com", "folder": "Bar/Dev/Python"}


def test_build_prompt_contents():
    p = build_prompt(DIM, BM, page_summary="Flask is a web framework")
    assert "主題是什麼？" in p and "依內容判斷" in p
    assert "- 程式開發: 程式語言、框架" in p
    assert "- AI / 機器學習: LLM、模型" in p
    assert "Flask docs" in p and "flask.palletsprojects.com" in p
    assert "Bar/Dev/Python" in p and "線索" in p
    assert "Flask is a web framework" in p
    assert '"value"' in p and "confidence" in p
    assert "多個" in build_prompt(MULTI, BM)
    # the only "- " lines are categories (FakeLLMClient relies on this)
    dash = [l for l in p.splitlines() if l.startswith("- ")]
    assert len(dash) == 3


def test_parse_plain_json():
    assert parse_answer('{"value": "程式開發", "confidence": 0.9}', DIM) == ("程式開發", 0.9)


def test_parse_code_fence_and_garbage():
    text = 'Sure! Here you go:\n```json\n{"value": "AI / 機器學習", "confidence": "0.7"}\n```\nThanks'
    assert parse_answer(text, DIM) == ("AI / 機器學習", 0.7)
    assert parse_answer('<think>hmm {"x":1}</think> answer: {"value":"其他"}', DIM) == ("其他", None)


def test_parse_fuzzy():
    assert parse_answer('{"value": " ai/機器學習 "}', DIM)[0] == "AI / 機器學習"
    assert parse_answer('{"value": "「程式開發」"}', DIM)[0] == "程式開發"
    assert parse_answer('{"value": "程式開發類"}', DIM)[0] == "程式開發"
    assert parse_answer('{"value": "程式"}', DIM)[0] == "程式開發"
    assert parse_answer("{'value': '其他', 'confidence': 2}", DIM) == ("其他", 1.0)


def test_parse_rejects_unknown():
    assert parse_answer('{"value": "美食"}', DIM) == (None, None)
    assert parse_answer('{"value": null}', DIM) == (None, None)
    assert parse_answer("", DIM) == (None, None)
    assert parse_answer("I don't know", DIM) == (None, None)


def test_parse_bare_text():
    assert parse_answer("程式開發", DIM) == ("程式開發", None)


def test_parse_multi():
    v, c = parse_answer('{"value": ["其他", "程式開發", "亂寫"], "confidence": 0.4}', MULTI)
    assert v == ["程式開發", "其他"] and c == 0.4
    assert parse_answer('{"value": "程式開發"}', MULTI)[0] == ["程式開發"]
    assert parse_answer('{"value": []}', MULTI) == (None, None)


def test_match_ambiguous():
    names = ["AB", "AC"]
    assert match_category("A", names) is None


def test_classify_with_fake():
    assert classify(FakeLLMClient(), DIM, BM) == ("程式開發", 0.5)
    assert classify(FakeLLMClient(), MULTI, BM) == (["程式開發"], 0.5)


def test_classify_errors():
    class Boom:
        def complete(self, *a, **k):
            raise LLMError("down")
    assert classify(Boom(), DIM, BM) == (None, None)
    import pytest
    with pytest.raises(LLMError):
        classify(Boom(), DIM, BM, raise_errors=True)


def test_sqlite_row_bookmark(app):
    from app import db
    conn = db.connect(app.config["DATABASE"])
    conn.execute("INSERT INTO bookmarks(url,title,folder,account,created_at) VALUES (?,?,?,?,?)",
                 ("https://x.com", "X", None, "a", "now"))
    row = conn.execute("SELECT * FROM bookmarks").fetchone()
    p = classifier.build_prompt(DIM, row)
    assert "https://x.com" in p and "資料夾" not in p


def test_page_fetch_summarize():
    from app.services.page_fetch import fetch, summarize_html
    html = ('<html><head><title>Hello</title><meta name="description" content="Desc here">'
            '<script>var x=1</script></head><body><nav>menu</nav><p>Body   text</p></body></html>')
    s = summarize_html(html)
    assert "Hello" in s and "Desc here" in s and "Body text" in s and "var x" not in s
    assert fetch("not a url") is None
    assert fetch("http://127.0.0.1:9/", timeout=1) is None


def test_openai_compat_unreachable():
    from app.llm.base import LLMConnectionError
    from app.llm.openai_compat import OpenAICompatClient
    import pytest
    c = OpenAICompatClient({"LLM_BASE_URL": "http://127.0.0.1:9/v1", "LLM_MODEL": "m", "LLM_TIMEOUT": 2})
    with pytest.raises(LLMConnectionError):
        c.complete("hi")
    assert c.embed(["a"]) is None


def test_openai_compat_parsing(monkeypatch):
    from app.llm import openai_compat

    class R:
        def __init__(self, code, data):
            self.status_code, self._d, self.text = code, data, str(data)

        def json(self):
            return self._d

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append((url, json, headers))
        if url.endswith("/chat/completions"):
            return R(200, {"choices": [{"message": {"content": "ok!"}}]})
        return R(200, {"data": [{"index": 1, "embedding": [2.0]}, {"index": 0, "embedding": [1.0]}]})

    monkeypatch.setattr(openai_compat.requests, "post", fake_post)
    c = openai_compat.OpenAICompatClient({"LLM_BASE_URL": "http://h/v1/", "LLM_MODEL": "m", "LLM_API_KEY": "k"})
    assert c.complete("hi", system="sys") == "ok!"
    url, payload, headers = calls[0]
    assert url == "http://h/v1/chat/completions" and payload["model"] == "m"
    assert payload["messages"][0] == {"role": "system", "content": "sys"}
    assert headers["Authorization"] == "Bearer k"
    assert c.embed(["a", "b"]) == [[1.0], [2.0]]

    monkeypatch.setattr(openai_compat.requests, "post", lambda *a, **k: R(404, {"error": "nope"}))
    assert c.embed(["a"]) is None
    import pytest
    with pytest.raises(LLMError, match="404"):
        c.complete("x")
