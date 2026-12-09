"""Declarative rule engine ("ruler") for schema columns — pure functions, no Flask.

A rule is data, interpreted here; nothing is ever eval'ed::

    {"id": "ntu", "name": "台大", "enabled": true,
     "when": {"any": [{"field": "host", "op": "ip_in", "value": ["140.112.0.0/16"]},
                      {"field": "host", "op": "domain_is", "value": "ntu.edu.tw"}]},
     "then": {"set": "學校"}, "stop": true}

Conditions: leaf ``{"field", "op", "value", "case"}`` or combinators
``{"all": [...]}``, ``{"any": [...]}``, ``{"not": cond}``.  See docs/RULES.md.

Public API:
    extract_fields(bookmark, tags)        -> dict of field values
    evaluate(cond, fields)                -> bool
    apply_rules(dim, fields)              -> RuleResult | None
    validate_rules(dim, dim_keys, ...)    -> raises RuleError
    column_order(dims)                    -> dims in col:-reference order (raises RuleError on a cycle)
"""
from __future__ import annotations

import functools
import ipaddress
import json
import re
from collections import namedtuple
from datetime import datetime, timezone
from urllib.parse import urlsplit

try:  # optional: the `regex` package supports a per-match timeout
    import regex as _regex
except ImportError:  # pragma: no cover - depends on the environment
    _regex = None

MAX_DEPTH = 8
MAX_RULES = 500
MAX_REGEX_LEN = 500
MAX_MATCH_LEN = 4096
REGEX_TIMEOUT = 0.1

BASE_FIELDS = ("url", "scheme", "host", "domain", "port", "path", "query", "title",
               "folder", "account", "added_at", "page_summary")
STRING_OPS = {"contains", "startswith", "endswith", "equals", "in", "regex"}
OPS = STRING_OPS | {"domain_is", "ip_in", "folder_under", "has", "empty", "not_empty",
                    "before", "after"}
NO_VALUE_OPS = {"empty", "not_empty"}
LIST_OPS = {"in", "ip_in"}
RESOLVERS = ("rules", "ai")
RULE_MODES = ("first", "all")

# second-level public suffixes for the "domain" field (small, practical list)
SECOND_LEVEL = {
    "edu.tw", "com.tw", "org.tw", "gov.tw", "net.tw", "idv.tw", "ac.tw",
    "co.jp", "ac.jp", "ne.jp", "or.jp", "go.jp",
    "co.uk", "ac.uk", "org.uk", "gov.uk", "me.uk",
    "com.cn", "edu.cn", "gov.cn", "net.cn", "org.cn",
    "com.hk", "edu.hk", "org.hk", "gov.hk",
    "com.au", "edu.au", "org.au", "gov.au", "net.au",
    "co.kr", "ac.kr", "or.kr", "co.nz", "ac.nz", "com.sg", "edu.sg", "com.br", "co.in",
}

RuleResult = namedtuple("RuleResult", "value rule_ids hits")


class RuleError(ValueError):
    pass


# ------------------------------------------------------------------ fields
def registrable_domain(host: str) -> str:
    host = (host or "").strip(".").lower()
    if not host or _ip(host) is not None:
        return host
    labels = host.split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _ip(host: str):
    h = (host or "").strip("[]")
    try:
        return ipaddress.ip_address(h)
    except ValueError:
        return None


def _get(row, key):
    try:
        v = row[key]
    except (KeyError, IndexError, TypeError):
        return None
    return v


def extract_fields(bookmark, tags: dict | None = None) -> dict:
    """Field values of one bookmark.  ``tags``: {dim_key: cell dict with
    ``values`` (or ``value``)} — the current values of the other columns,
    exposed as ``col:<key>`` (always a list)."""
    url = _get(bookmark, "url") or ""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        try:
            port = str(parts.port) if parts.port is not None else ""
        except ValueError:
            port = ""
        scheme, path, query = parts.scheme.lower(), parts.path, parts.query
    except ValueError:
        host = port = scheme = path = query = ""
    f = {
        "url": url, "scheme": scheme, "host": host, "domain": registrable_domain(host),
        "port": port, "path": path, "query": query,
        "title": _get(bookmark, "title") or "", "folder": _get(bookmark, "folder") or "",
        "account": _get(bookmark, "account") or "", "added_at": _get(bookmark, "added_at") or "",
        "page_summary": _get(bookmark, "page_summary") or "",
    }
    for key, cell in (tags or {}).items():
        f["col:" + key] = _cell_values(cell)
    return f


def _cell_values(cell) -> list[str]:
    if cell is None:
        return []
    if isinstance(cell, (list, tuple)):
        return [str(v) for v in cell]
    if isinstance(cell, dict):
        if "values" in cell:
            return list(cell["values"])
        cell = cell.get("value")
    if cell is None or cell == "":
        return []
    if isinstance(cell, str) and cell.startswith("["):
        try:
            v = json.loads(cell)
            if isinstance(v, list):
                return [str(x) for x in v]
        except ValueError:
            pass
    return [str(cell)]


# ------------------------------------------------------------------ regex
@functools.lru_cache(maxsize=1024)
def _compile(pattern: str, case: bool):
    flags = 0 if case else re.IGNORECASE
    if _regex is not None:
        return _regex.compile(pattern, flags | _regex.V0)
    return re.compile(pattern, flags)


# Without the `regex` package there is no match timeout, so patterns with the classic
# catastrophic-backtracking shapes are refused at validation: a quantified group that
# itself contains a quantifier or an alternation, e.g. (a+)+  (a|aa)*  (\w+\s?)*.
_RISKY = re.compile(r"\((?:[^()\\]|\\.)*(?:[+*}]|\|)(?:[^()\\]|\\.)*\)\s*(?:[+*]|\{\d*,)")


def regex_is_risky(pattern: str) -> bool:
    return _regex is None and bool(_RISKY.search(pattern))


def _regex_search(pattern, case, text) -> bool:
    rx = _compile(pattern, case)
    text = text[:MAX_MATCH_LEN]
    if _regex is not None:
        try:
            return rx.search(text, timeout=REGEX_TIMEOUT) is not None
        except TimeoutError:
            return False
    return rx.search(text) is not None


# ------------------------------------------------------------------ evaluate
def _fold(s, case):
    s = "" if s is None else str(s)
    return s if case else s.casefold()


def _as_list(v):
    if v is None:
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def _parse_dt(s):
    s = str(s or "").strip()
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = datetime.fromisoformat(s[:10])
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


def _leaf(cond, fields) -> bool:
    field, op = cond.get("field"), cond.get("op")
    value = cond.get("value")
    case = bool(cond.get("case", False))
    raw = fields.get(field)
    is_list = isinstance(raw, list)
    items = raw if is_list else ([] if raw in (None, "") else [raw])
    if op == "empty":
        return not items
    if op == "not_empty":
        return bool(items)
    if op == "has":
        targets = {_fold(v, case) for v in _as_list(value)}
        return any(_fold(x, case) in targets for x in items)
    if op in ("before", "after"):
        d, ref = _parse_dt(items[0] if items else None), _parse_dt(value)
        if d is None or ref is None:
            return False
        return d < ref if op == "before" else d > ref
    if op == "domain_is":
        hosts = [str(x).lower().strip(".") for x in items]
        doms = [str(v).lower().strip(".") for v in _as_list(value) if v]
        return any(h == d or h.endswith("." + d) for h in hosts for d in doms)
    if op == "ip_in":
        for x in items:
            ip = _ip(str(x))
            if ip is None:
                continue
            for net in _as_list(value):
                try:
                    if ip in ipaddress.ip_network(str(net).strip(), strict=False):
                        return True
                except ValueError:
                    continue
        return False
    if op == "folder_under":
        for x in items:
            segs = [_fold(p, case) for p in str(x).split("/") if p != ""]
            for v in _as_list(value):
                pre = [_fold(p, case) for p in str(v).split("/") if p != ""]
                if pre and segs[:len(pre)] == pre:
                    return True
        return False
    if op == "regex":
        return any(_regex_search(str(value), case, str(x)) for x in items)
    texts = [_fold(str(x)[:MAX_MATCH_LEN], case) for x in items]
    vals = [_fold(v, case) for v in _as_list(value)]
    if op == "in":
        return any(t in vals for t in texts)
    if op == "equals":
        return any(t == v for t in texts for v in vals)
    if op == "contains":
        return any(v in t for t in texts for v in vals)
    if op == "startswith":
        return any(t.startswith(v) for t in texts for v in vals)
    if op == "endswith":
        return any(t.endswith(v) for t in texts for v in vals)
    return False


def evaluate(cond, fields) -> bool:
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(evaluate(c, fields) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, fields) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], fields)
    return _leaf(cond, fields)


def effective_resolvers(dim) -> list[str]:
    r = dim.get("resolvers")
    if isinstance(r, list) and r:
        return list(r)
    return ["rules", "ai"] if dim.get("rules") else ["ai"]


def apply_rules(dim, fields, rules=None):
    """Run the column's rules.  Returns RuleResult(value, rule_ids, hits) or None.

    ``rule_mode`` "first" (default): the first matching rule decides, unless it
    says ``"stop": false`` (then later rules may still add / replace).
    "all": every matching rule applies (``add`` accumulates) until a rule with
    ``"stop": true``.  ``value`` is a name, or a list for multi columns.
    ``hits`` lists every matching rule id (for preview counts).
    """
    rules = dim.get("rules") if rules is None else rules
    if not rules:
        return None
    mode = dim.get("rule_mode") or "first"
    multi = bool(dim.get("multi"))
    acc: list[str] = []
    ids: list[str] = []
    hits: list[str] = []
    for r in rules:
        if not isinstance(r, dict) or r.get("enabled", True) is False:
            continue
        if not evaluate(r.get("when"), fields):
            continue
        hits.append(r.get("id"))
        then = r.get("then") or {}
        if "set" in then:
            acc = [then["set"]]
            ids = [r.get("id")]
        elif "add" in then:
            for v in _as_list(then["add"]):
                if v not in acc:
                    acc.append(v)
            ids.append(r.get("id"))
        stop = r.get("stop")
        if (mode == "first" and stop is not False) or (mode == "all" and stop is True):
            break
    if not acc:
        return None
    value = acc if multi else acc[-1]
    return RuleResult(value, ",".join(i for i in ids if i), hits)


# ------------------------------------------------------------------ validation
def _refs(cond, out, depth=1):
    if not isinstance(cond, dict):
        return
    for k in ("all", "any"):
        if k in cond:
            for c in cond[k] or []:
                _refs(c, out, depth + 1)
            return
    if "not" in cond:
        _refs(cond["not"], out, depth + 1)
        return
    f = cond.get("field")
    if isinstance(f, str) and f.startswith("col:"):
        out.add(f[4:])


def column_refs(dim) -> set[str]:
    out: set[str] = set()
    for r in dim.get("rules") or []:
        if isinstance(r, dict):
            _refs(r.get("when"), out)
    return out


def _check_cond(cond, where, dim_key, dim_keys, depth):
    if depth > MAX_DEPTH:
        raise RuleError(f"{where}: 條件巢狀超過 {MAX_DEPTH} 層")
    if not isinstance(cond, dict) or not cond:
        raise RuleError(f"{where}: 條件必須是物件")
    combos = [k for k in ("all", "any", "not") if k in cond]
    if len(combos) > 1:
        raise RuleError(f"{where}: 一個條件只能有 all / any / not 其中之一")
    if combos:
        k = combos[0]
        if k == "not":
            _check_cond(cond["not"], f"{where}.not", dim_key, dim_keys, depth + 1)
        else:
            if not isinstance(cond[k], list) or not cond[k]:
                raise RuleError(f"{where}.{k}: 必須是非空陣列")
            for i, c in enumerate(cond[k]):
                _check_cond(c, f"{where}.{k}[{i}]", dim_key, dim_keys, depth + 1)
        return
    field, op = cond.get("field"), cond.get("op")
    if not isinstance(field, str):
        raise RuleError(f"{where}: 缺少 field")
    if field.startswith("col:"):
        ref = field[4:]
        if ref == dim_key:
            raise RuleError(f"{where}: 不能引用自己這一欄 ({field})")
        if ref not in dim_keys:
            raise RuleError(f"{where}: 找不到欄位 {field}")
    elif field not in BASE_FIELDS:
        raise RuleError(f"{where}: 未知的 field「{field}」（可用：{', '.join(BASE_FIELDS)}, col:<key>）")
    if op not in OPS:
        raise RuleError(f"{where}: 未知的 op「{op}」（可用：{', '.join(sorted(OPS))}）")
    if op == "has" and not field.startswith("col:"):
        raise RuleError(f"{where}: has 只能用在 col:<key>")
    if op in NO_VALUE_OPS:
        return
    value = cond.get("value")
    if value is None or value == "" or value == []:
        raise RuleError(f"{where}: {op} 需要 value")
    if op == "regex":
        if not isinstance(value, str):
            raise RuleError(f"{where}: regex 的 value 必須是字串")
        if len(value) > MAX_REGEX_LEN:
            raise RuleError(f"{where}: regex 太長（上限 {MAX_REGEX_LEN} 字元）")
        try:
            _compile(value, bool(cond.get("case", False)))
        except Exception as e:  # noqa: BLE001 - re.error / regex.error
            raise RuleError(f"{where}: regex 無法編譯：{e}") from e
        if regex_is_risky(value):
            raise RuleError(f"{where}: regex 含巢狀重複（如 (a+)+），可能極慢；"
                            "請改寫，或安裝 regex 套件（有逾時保護）後再用")
    if op == "ip_in":
        for net in _as_list(value):
            try:
                ipaddress.ip_network(str(net).strip(), strict=False)
            except ValueError as e:
                raise RuleError(f"{where}: 不是有效的 IP / CIDR：{net}") from e
    if op in ("before", "after") and _parse_dt(value) is None:
        raise RuleError(f"{where}: {op} 需要 ISO 日期，例如 2024-01-31")
    for v in _as_list(value):
        if isinstance(v, (dict, list)):
            raise RuleError(f"{where}: value 只能是字串或字串陣列")


def validate_dimension_rules(dim: dict, dim_keys) -> None:
    """Validate rules / rule_mode / resolvers / default of one column."""
    key = dim.get("key")
    names = {c.get("name") for c in dim.get("categories", []) if isinstance(c, dict)}
    rules = dim.get("rules")
    if not isinstance(rules, list):
        raise RuleError(f"{key}: rules 必須是陣列")
    if len(rules) > MAX_RULES:
        raise RuleError(f"{key}: 規則最多 {MAX_RULES} 條")
    if dim.get("rule_mode") not in RULE_MODES:
        raise RuleError(f"{key}: rule_mode 必須是 first 或 all")
    res = dim.get("resolvers")
    if not isinstance(res, list) or not res:
        raise RuleError(f"{key}: resolvers 必須是非空陣列")
    for r in res:
        if r not in RESOLVERS:
            raise RuleError(f"{key}: 未知的 resolver「{r}」（可用：{', '.join(RESOLVERS)}）")
    if len(set(res)) != len(res):
        raise RuleError(f"{key}: resolvers 有重複")
    if dim.get("default") is not None and dim["default"] not in names:
        raise RuleError(f"{key}: default「{dim['default']}」不是此欄位的分類")
    ids = set()
    for i, r in enumerate(rules):
        where = f"{key}.rules[{i}]"
        if not isinstance(r, dict):
            raise RuleError(f"{where}: 規則必須是物件")
        rid = r.get("id")
        if not isinstance(rid, str) or not rid.strip():
            raise RuleError(f"{where}: 缺少 id")
        where = f"{key} 規則「{rid}」"
        if rid in ids:
            raise RuleError(f"{key}: 重複的規則 id「{rid}」")
        ids.add(rid)
        if "enabled" in r and not isinstance(r["enabled"], bool):
            raise RuleError(f"{where}: enabled 必須是 true / false")
        if "stop" in r and not isinstance(r["stop"], bool):
            raise RuleError(f"{where}: stop 必須是 true / false")
        _check_cond(r.get("when"), f"{where}.when", key, dim_keys, 1)
        then = r.get("then")
        if not isinstance(then, dict) or len([k for k in ("set", "add") if k in then]) != 1:
            raise RuleError(f"{where}: then 必須是 {{\"set\": 分類}} 或 {{\"add\": [分類…]}}")
        if "set" in then:
            if then["set"] not in names:
                raise RuleError(f"{where}: 分類「{then['set']}」不在此欄位的分類中")
        else:
            if not dim.get("multi"):
                raise RuleError(f"{where}: add 只能用在可複選欄位，單選請用 set")
            add = then["add"]
            if not isinstance(add, list) or not add:
                raise RuleError(f"{where}: add 必須是非空陣列")
            bad = [v for v in add if v not in names]
            if bad:
                raise RuleError(f"{where}: 分類「{'、'.join(map(str, bad))}」不在此欄位的分類中")


def column_order(dims: list[dict]) -> list[dict]:
    """Topological order of columns by their ``col:`` references (stable:
    schema order otherwise).  Raises RuleError listing the cycle path."""
    by_key = {d["key"]: d for d in dims}
    deps = {d["key"]: [k for k in sorted(column_refs(d)) if k in by_key] for d in dims}
    out, state = [], {}

    def visit(k, path):
        st = state.get(k)
        if st == 2:
            return
        if st == 1:
            cyc = path[path.index(k):] + [k]
            raise RuleError("欄位規則互相引用形成循環：" + " → ".join(cyc))
        state[k] = 1
        for dep in deps[k]:
            visit(dep, path + [dep])
        state[k] = 2
        out.append(by_key[k])

    for d in dims:
        visit(d["key"], [d["key"]])
    return out


def validate_rules(schema: dict) -> None:
    """Validate every column's rules and the cross-column reference graph."""
    dims = schema.get("dimensions", [])
    keys = {d.get("key") for d in dims}
    for d in dims:
        validate_dimension_rules(d, keys)
    column_order(dims)


# ------------------------------------------------------------------ display
def describe(cond) -> str:
    """Short readable Chinese summary of a condition (for the UI / docs)."""
    if not isinstance(cond, dict):
        return "?"
    if "all" in cond:
        return "（" + " 且 ".join(describe(c) for c in cond["all"]) + "）"
    if "any" in cond:
        return "（" + " 或 ".join(describe(c) for c in cond["any"]) + "）"
    if "not" in cond:
        return "非 " + describe(cond["not"])
    v = cond.get("value")
    v = "、".join(map(str, v)) if isinstance(v, list) else ("" if v is None else str(v))
    return f"{cond.get('field')} {cond.get('op')} {v}".strip()
