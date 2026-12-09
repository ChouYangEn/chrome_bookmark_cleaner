"""Load / save the injected tag schema (data/schema.json)."""
import json
import re
import threading
from pathlib import Path

from flask import current_app

from .services import rules

_lock = threading.Lock()
KEY_RE = re.compile(r"^[a-z0-9_]+$")


class SchemaError(ValueError):
    pass


def validate_schema(schema: dict) -> dict:
    if not isinstance(schema, dict) or not isinstance(schema.get("dimensions"), list):
        raise SchemaError("schema 必須是物件且包含 dimensions 陣列")
    seen = set()
    for i, d in enumerate(schema["dimensions"]):
        key = d.get("key")
        if not key or not KEY_RE.match(key):
            raise SchemaError(f"dimensions[{i}].key 必須是小寫英數或底線")
        if key in seen:
            raise SchemaError(f"重複的 key: {key}")
        seen.add(key)
        if not d.get("question"):
            raise SchemaError(f"{key}: 缺少 question")
        cats = d.get("categories")
        if not isinstance(cats, list) or not cats:
            raise SchemaError(f"{key}: categories 必須是非空陣列")
        names = set()
        for c in cats:
            n = c.get("name") if isinstance(c, dict) else None
            if not n:
                raise SchemaError(f"{key}: 每個 category 都要有 name")
            if n in names:
                raise SchemaError(f"{key}: 重複的分類 {n}")
            names.add(n)
            c.setdefault("criteria", "")
        d.setdefault("description", "")
        d.setdefault("multi", False)
        d.setdefault("weight", 1.0)
        # v2: per-column resolver pipeline + declarative rules (docs/RULES.md)
        d.setdefault("type", "category")
        if d["type"] != "category":
            raise SchemaError(f"{key}: 目前只支援 type \"category\"")
        d.setdefault("rules", [])
        d.setdefault("rule_mode", "first")
        d.setdefault("default", None)
        d.setdefault("resolvers", ["rules", "ai"] if d.get("rules") else ["ai"])
    try:
        rules.validate_rules(schema)
    except rules.RuleError as e:
        raise SchemaError(str(e)) from e
    schema["version"] = max(2, int(schema.get("version") or 1))
    return schema


def _path(path=None) -> Path:
    return Path(path or current_app.config["SCHEMA_PATH"])


def load_schema(path=None) -> dict:
    p = _path(path)
    if not p.exists():
        return {"version": 1, "dimensions": []}
    with _lock, p.open(encoding="utf-8") as f:
        return json.load(f)


def save_schema(schema: dict, path=None) -> dict:
    schema = validate_schema(schema)
    p = _path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    with _lock:
        tmp.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
    return schema


def get_dimension(key: str, schema=None):
    schema = schema or load_schema()
    for d in schema["dimensions"]:
        if d["key"] == key:
            return d
    return None
