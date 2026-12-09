"""/api/rules/* — dry-run preview of a column's rules (no DB writes)."""
import copy

from flask import Blueprint, jsonify, request

from ..db import get_db
from ..schema_store import load_schema
from ..services import rules, tags

bp = Blueprint("rules", __name__)
MAX_SAMPLES = 20


def preview(db, schema, dim_key, rule_list=None, bookmark_ids=None, rule_mode=None) -> dict:
    dims = schema.get("dimensions", [])
    dim = next((d for d in dims if d.get("key") == dim_key), None)
    if dim is None:
        raise rules.RuleError(f"未知的欄位 {dim_key}")
    dim = copy.deepcopy(dim)
    dim.setdefault("rules", [])
    dim.setdefault("rule_mode", "first")
    dim.setdefault("default", None)
    dim.setdefault("resolvers", rules.effective_resolvers(dim))
    if rule_list is not None:
        dim["rules"] = rule_list
    if rule_mode is not None:
        dim["rule_mode"] = rule_mode
    rules.validate_dimension_rules(dim, {d.get("key") for d in dims})
    if bookmark_ids:
        ids = [int(i) for i in bookmark_ids]
        bms = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            bms += db.execute(f"SELECT * FROM bookmarks WHERE id IN ({','.join('?' * len(chunk))}) "
                              "ORDER BY id", chunk).fetchall()
        cur_tags = tags.get_tags(db, ids)
    else:
        bms = db.execute("SELECT * FROM bookmarks ORDER BY id").fetchall()
        cur_tags = tags.get_tags(db)
    out = {"dim_key": dim_key, "total": len(bms), "matched": 0,
           "by_rule": {r.get("id"): 0 for r in dim["rules"] if isinstance(r, dict)},
           "would_change": 0, "blocked_by_lock": 0, "cleared": 0, "samples": []}
    for b in bms:
        cells = cur_tags.get(b["id"], {})
        cur = cells.get(dim_key)
        res = rules.apply_rules(dim, rules.extract_fields(b, cells))
        new_stored = None
        if res is not None:
            out["matched"] += 1
            for h in res.hits:
                out["by_rule"][h] = out["by_rule"].get(h, 0) + 1
            new_stored = tags.encode_value(res.value)
            if cur and cur["locked"]:
                if cur["value"] != new_stored:
                    out["blocked_by_lock"] += 1
                continue
            if cur and cur["value"] == new_stored and cur["source"] == "rule" \
                    and (cur.get("rule_id") or "") == res.rule_ids:
                continue
        else:
            if not (cur and cur["source"] == "rule" and not cur["locked"]):
                continue
            out["cleared"] += 1
        out["would_change"] += 1
        if len(out["samples"]) < MAX_SAMPLES:
            out["samples"].append({
                "id": b["id"], "title": b["title"] or b["url"], "url": b["url"],
                "old": "、".join(cur["values"]) if cur else "",
                "old_source": cur["source"] if cur else "",
                "new": "、".join(tags.decode_value(new_stored)) if new_stored else "",
                "rule_id": res.rule_ids if res else None})
    return out


@bp.post("/api/rules/preview")
def api_preview():
    data = request.get_json(silent=True) or {}
    dim_key = data.get("dim_key")
    rule_list = data.get("rules")
    if rule_list is not None and not isinstance(rule_list, list):
        return jsonify(error="rules 必須是陣列"), 400
    ids = data.get("bookmark_ids")
    try:
        ids = [int(i) for i in ids] if ids else None
    except (TypeError, ValueError):
        return jsonify(error="bookmark_ids 必須是整數陣列"), 400
    schema = data.get("schema") if isinstance(data.get("schema"), dict) else load_schema()
    try:
        return jsonify(preview(get_db(), schema, dim_key, rule_list, ids, data.get("rule_mode")))
    except rules.RuleError as e:
        return jsonify(error=str(e)), 400
