import copy
import json
import time
from pathlib import Path

import pytest

from app.schema_store import SchemaError, validate_schema
from app.services import rules as R

ROOT = Path(__file__).resolve().parent.parent

BM = {"url": "https://Sub.Example.co.jp:8443/a/b?q=1", "title": "Hello World", "folder": "Bar/Dev/Python",
      "account": "me@x", "added_at": "2024-03-01T10:00:00+00:00", "page_summary": "about python"}


def F(bm=None, tags=None):
    return R.extract_fields(bm or BM, tags or {})


def ev(field, op, value=None, case=False, fields=None):
    c = {"field": field, "op": op, "case": case}
    if value is not None:
        c["value"] = value
    return R.evaluate(c, fields or F())


def test_extract_fields():
    f = F(tags={"topic": {"value": "程式開發"}, "tags": {"value": '["A","B"]'}})
    assert f["scheme"] == "https" and f["host"] == "sub.example.co.jp" and f["port"] == "8443"
    assert f["domain"] == "example.co.jp" and f["path"] == "/a/b" and f["query"] == "q=1"
    assert f["col:topic"] == ["程式開發"] and f["col:tags"] == ["A", "B"]
    assert R.registrable_domain("www.csie.ntu.edu.tw") == "ntu.edu.tw"
    assert R.registrable_domain("a.b.github.com") == "github.com"
    assert R.registrable_domain("140.112.1.2") == "140.112.1.2"
    assert R.extract_fields({"url": "not a url"})["host"] == ""


@pytest.mark.parametrize("field,op,value,case,expected", [
    ("title", "contains", "world", False, True),
    ("title", "contains", "world", True, False),
    ("title", "startswith", "hello", False, True),
    ("title", "endswith", "WORLD", False, True),
    ("title", "equals", "hello world", False, True),
    ("title", "equals", "hello world", True, False),
    ("host", "in", ["x.com", "SUB.example.co.jp"], False, True),
    ("url", "regex", r"/a/\w+\?", False, True),
    ("url", "regex", r"EXAMPLE", True, False),
    ("host", "domain_is", "example.co.jp", False, True),
    ("host", "domain_is", "ample.co.jp", False, False),
    ("host", "domain_is", ["foo.org", "co.jp"], False, True),
    ("folder", "folder_under", "Bar/Dev", False, True),
    ("folder", "folder_under", "bar", False, True),
    ("folder", "folder_under", "Bar/De", False, False),
    ("folder", "folder_under", "bar", True, False),
    ("page_summary", "not_empty", None, False, True),
    ("query", "empty", None, False, False),
    ("added_at", "before", "2024-03-02", False, True),
    ("added_at", "after", "2024-03-02", False, False),
    ("added_at", "after", "2024-02-29T23:59:59Z", False, True),
    ("port", "equals", "8443", False, True),
])
def test_ops(field, op, value, case, expected):
    assert ev(field, op, value, case) is expected


def test_ip_in_cidr_no_dns():
    f = F({"url": "http://140.112.180.152/x"})
    assert R.evaluate({"field": "host", "op": "ip_in", "value": ["140.112.0.0/16"]}, f)
    assert not R.evaluate({"field": "host", "op": "ip_in", "value": ["10.0.0.0/8"]}, f)
    assert R.evaluate({"field": "host", "op": "ip_in", "value": ["140.112.180.152"]}, f)
    f6 = F({"url": "http://[2001:db8::1]:80/"})
    assert R.evaluate({"field": "host", "op": "ip_in", "value": ["2001:db8::/32"]}, f6)
    # a hostname is never resolved
    assert not R.evaluate({"field": "host", "op": "ip_in", "value": ["0.0.0.0/0"]}, F())


def test_col_refs_and_has():
    f = F(tags={"topic": {"values": ["程式開發"]}, "labels": {"values": ["A", "B"]}})
    assert R.evaluate({"field": "col:topic", "op": "equals", "value": "程式開發"}, f)
    assert R.evaluate({"field": "col:labels", "op": "has", "value": "b"}, f)
    assert not R.evaluate({"field": "col:labels", "op": "has", "value": "b", "case": True}, f)
    assert R.evaluate({"field": "col:missing", "op": "empty"}, f)


def test_nesting():
    cond = {"all": [{"field": "host", "op": "domain_is", "value": "example.co.jp"},
                    {"any": [{"field": "title", "op": "contains", "value": "nope"},
                             {"not": {"field": "folder", "op": "folder_under", "value": "Archive"}}]}]}
    assert R.evaluate(cond, F())
    assert not R.evaluate({"not": cond}, F())


DIM = {"key": "topic", "multi": False, "categories": [{"name": "A"}, {"name": "B"}], "rule_mode": "first",
       "rules": [{"id": "r1", "when": {"field": "title", "op": "contains", "value": "hello"}, "then": {"set": "A"}},
                 {"id": "r2", "when": {"field": "title", "op": "contains", "value": "world"}, "then": {"set": "B"}}]}


def test_first_vs_all():
    res = R.apply_rules(DIM, F())
    assert res.value == "A" and res.rule_ids == "r1" and res.hits == ["r1"]
    d = dict(DIM, rules=[dict(DIM["rules"][0], stop=False), DIM["rules"][1]])
    assert R.apply_rules(d, F()).value == "B"
    d = dict(DIM, rules=[dict(DIM["rules"][0], enabled=False), DIM["rules"][1]])
    assert R.apply_rules(d, F()).rule_ids == "r2"
    multi = {"key": "labels", "multi": True, "rule_mode": "all", "categories": [{"name": n} for n in "ABC"],
             "rules": [{"id": "a", "when": {"field": "title", "op": "contains", "value": "hello"}, "then": {"add": ["A"]}},
                       {"id": "b", "when": {"field": "host", "op": "domain_is", "value": "co.jp"}, "then": {"add": ["B", "A"]}, "stop": True},
                       {"id": "c", "when": {"field": "title", "op": "not_empty"}, "then": {"add": ["C"]}}]}
    res = R.apply_rules(multi, F())
    assert res.value == ["A", "B"] and res.rule_ids == "a,b" and res.hits == ["a", "b"]
    assert R.apply_rules(dict(multi, rules=[]), F()) is None


def _schema(**dim_over):
    s = json.loads((ROOT / "data" / "schema.json").read_text(encoding="utf-8"))
    s["dimensions"][0].update(dim_over)
    return s


SPEC_EXAMPLES = [
    {"id": "lab-ip", "when": {"field": "url", "op": "contains", "value": "140.112.180.152"}, "then": {"set": "實驗室內網"}},
    {"id": "ntu", "when": {"any": [{"field": "host", "op": "ip_in", "value": ["140.112.0.0/16"]},
                                   {"field": "host", "op": "domain_is", "value": "ntu.edu.tw"}]}, "then": {"set": "學校"}},
]
GH = {"id": "gh", "when": {"all": [{"field": "host", "op": "domain_is", "value": "github.com"},
                                   {"field": "col:topic", "op": "equals", "value": "程式開發"},
                                   {"not": {"field": "folder", "op": "folder_under", "value": "Archive"}}]},
      "then": {"add": ["開源專案"]}, "stop": False}


def _spec_schema():
    s = _schema()
    s["dimensions"].append({"key": "place", "question": "在哪裡？", "categories": [
        {"name": "實驗室內網"}, {"name": "學校"}, {"name": "其他"}], "rules": SPEC_EXAMPLES})
    s["dimensions"].append({"key": "labels", "question": "標籤", "multi": True, "rule_mode": "all",
                            "categories": [{"name": "開源專案"}, {"name": "其他"}], "rules": [GH]})
    return s


def test_spec_examples():
    s = validate_schema(_spec_schema())
    place = s["dimensions"][3]
    labels = s["dimensions"][4]
    assert place["resolvers"] == ["rules", "ai"] and s["version"] == 2
    assert R.apply_rules(place, F({"url": "http://140.112.180.152:8080/wiki"})).value == "實驗室內網"
    assert R.apply_rules(place, F({"url": "http://140.112.3.4/"})).value == "學校"
    assert R.apply_rules(place, F({"url": "https://www.csie.ntu.edu.tw/"})).value == "學校"
    assert R.apply_rules(place, F({"url": "https://ntu.edu.tw.evil.com/"})) is None
    gh = {"url": "https://github.com/pallets/flask", "folder": "Dev"}
    assert R.apply_rules(labels, F(gh, {"topic": {"values": ["程式開發"]}})).value == ["開源專案"]
    assert R.apply_rules(labels, F(gh, {"topic": {"values": ["設計"]}})) is None
    assert R.apply_rules(labels, F(dict(gh, folder="Archive/2019"), {"topic": {"values": ["程式開發"]}})) is None


def test_v1_defaults():
    s = validate_schema(json.loads(json.dumps({"version": 1, "dimensions": [
        {"key": "t", "question": "q", "categories": [{"name": "A"}]}]})))
    d = s["dimensions"][0]
    assert d["type"] == "category" and d["rules"] == [] and d["rule_mode"] == "first"
    assert d["default"] is None and d["resolvers"] == ["ai"] and s["version"] == 2


def rule(**kw):
    r = {"id": "x", "when": {"field": "title", "op": "contains", "value": "a"}, "then": {"set": "程式開發"}}
    r.update(kw)
    return r


@pytest.mark.parametrize("rules,msg", [
    ([rule(), rule()], "重複的規則 id"),
    ([rule(id="")], "缺少 id"),
    ([rule(then={"set": "不存在"})], "不在此欄位的分類"),
    ([rule(then={"add": ["設計"]})], "add 只能用在可複選欄位"),
    ([rule(then={"set": "設計", "add": ["設計"]})], "then 必須是"),
    ([rule(when={"field": "nope", "op": "contains", "value": "a"})], "未知的 field"),
    ([rule(when={"field": "title", "op": "eval", "value": "a"})], "未知的 op"),
    ([rule(when={"field": "title", "op": "contains"})], "需要 value"),
    ([rule(when={"field": "title", "op": "regex", "value": "("})], "regex 無法編譯"),
    ([rule(when={"field": "title", "op": "regex", "value": "a" * 501})], "regex 太長"),
    ([rule(when={"field": "host", "op": "ip_in", "value": ["999.1.1.1/8"]})], "IP / CIDR"),
    ([rule(when={"field": "added_at", "op": "before", "value": "yesterday"})], "ISO 日期"),
    ([rule(when={"field": "col:topic", "op": "equals", "value": "a"})], "不能引用自己"),
    ([rule(when={"field": "col:ghost", "op": "equals", "value": "a"})], "找不到欄位"),
    ([rule(when={"field": "title", "op": "has", "value": "a"})], "has 只能用在"),
    ([rule(when={"all": []})], "非空陣列"),
    ([rule(when={"all": [{"field": "title", "op": "empty"}], "any": [{"field": "title", "op": "empty"}]})], "其中之一"),
    ([rule(id=f"r{i}") for i in range(501)], "最多 500"),
])
def test_invalid_rules_rejected(rules, msg):
    with pytest.raises(SchemaError, match=msg):
        validate_schema(_schema(rules=rules))


def test_depth_limit():
    cond = {"field": "title", "op": "empty"}
    for _ in range(8):
        cond = {"not": cond}
    with pytest.raises(SchemaError, match="巢狀超過 8 層"):
        validate_schema(_schema(rules=[rule(when=cond)]))
    validate_schema(_schema(rules=[rule(when=cond["not"])]))


def test_bad_mode_resolvers_default():
    with pytest.raises(SchemaError, match="rule_mode"):
        validate_schema(_schema(rule_mode="some"))
    with pytest.raises(SchemaError, match="未知的 resolver"):
        validate_schema(_schema(resolvers=["rules", "magic"]))
    with pytest.raises(SchemaError, match="default"):
        validate_schema(_schema(default="不存在"))
    validate_schema(_schema(default="其他", resolvers=["rules"]))


def test_cycle_detection():
    s = _schema()
    d0, d1, d2 = s["dimensions"]
    d0["rules"] = [rule(id="a", when={"field": "col:content_type", "op": "not_empty"})]
    d1["rules"] = [{"id": "b", "when": {"field": "col:intent", "op": "not_empty"}, "then": {"set": "文件 / 參考"}}]
    d2["rules"] = [{"id": "c", "when": {"field": "col:topic", "op": "not_empty"}, "then": {"set": "常用工具"}}]
    with pytest.raises(SchemaError, match="循環：topic → content_type → intent → topic"):
        validate_schema(copy.deepcopy(s))
    d2["rules"] = []
    order = [d["key"] for d in R.column_order(validate_schema(s)["dimensions"])]
    assert order == ["intent", "content_type", "topic"]


def test_catastrophic_regex_bounded():
    f = F({"url": "http://x/" + "a" * 50000 + "!", "title": "a" * 30 + "!"})
    t = time.monotonic()
    R.evaluate({"field": "url", "op": "regex", "value": "(a+)+$"}, f)
    R.evaluate({"field": "title", "op": "regex", "value": "(a|aa)+$"}, f)
    assert time.monotonic() - t < 3


def test_describe():
    assert R.describe(SPEC_EXAMPLES[1]["when"]) == "（host ip_in 140.112.0.0/16 或 host domain_is ntu.edu.tw）"


def test_risky_regex_refused_without_regex_package(monkeypatch):
    monkeypatch.setattr(R, "_regex", None)
    R._compile.cache_clear()
    try:
        for pat in ["(a+)+$", "(a|aa)*b", r"(\w+\s?)*$", "(x+){2,}"]:
            assert R.regex_is_risky(pat), pat
            with pytest.raises(SchemaError, match="巢狀重複"):
                validate_schema(_schema(rules=[rule(when={"field": "url", "op": "regex", "value": pat})]))
        for pat in [r"^https?://", r"/a/\w+\?", "(foo|bar)baz", r"\d{1,3}"]:
            assert not R.regex_is_risky(pat), pat
        assert R.evaluate({"field": "url", "op": "regex", "value": "EXAMPLE"}, F())
    finally:
        R._compile.cache_clear()
