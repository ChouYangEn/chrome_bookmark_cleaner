"""Diff two tag schemas and apply the resulting tag migrations."""
import copy

from . import tags


def _dims(schema):
    return {d["key"]: d for d in (schema or {}).get("dimensions", []) if d.get("key")}


def diff_schema(old: dict, new: dict) -> dict:
    """Return
    {"dimensions_added": [k], "dimensions_removed": [k],
     "categories": {dim_key: {"added": [n], "removed": [n],
                              "renamed": [[old, new]], "criteria_changed": [n]}},
     "question_changed": [k]}

    ``categories`` only lists dimensions present in both schemas that have at
    least one category change. ``question_changed`` covers question,
    description and multi changes. Renames: an explicit ``renamed_from`` on a
    new category wins; otherwise a removed and an added category at the same
    index are treated as a rename. A renamed category whose criteria also
    changed is listed (by its new name) in ``criteria_changed`` too.
    """
    od, nd = _dims(old), _dims(new)
    out = {
        "dimensions_added": [k for k in nd if k not in od],
        "dimensions_removed": [k for k in od if k not in nd],
        "categories": {},
        "question_changed": [],
    }
    for key, ndim in nd.items():
        odim = od.get(key)
        if odim is None:
            continue
        if any((odim.get(f) or "") != (ndim.get(f) or "") for f in ("question", "description")) \
                or bool(odim.get("multi")) != bool(ndim.get("multi")):
            out["question_changed"].append(key)

        ocats = [c for c in odim.get("categories", []) if c.get("name")]
        ncats = [c for c in ndim.get("categories", []) if c.get("name")]
        onames = [c["name"] for c in ocats]
        nnames = [c["name"] for c in ncats]
        ocrit = {c["name"]: (c.get("criteria") or "") for c in ocats}
        removed = [n for n in onames if n not in nnames]
        added = [n for n in nnames if n not in onames]
        renamed = []

        # explicit renames
        for c in ncats:
            src = c.get("renamed_from")
            if src and src in removed and c["name"] in added:
                renamed.append([src, c["name"]])
                removed.remove(src)
                added.remove(c["name"])
        # positional guess
        for name in list(added):
            idx = nnames.index(name)
            if idx < len(onames) and onames[idx] in removed:
                renamed.append([onames[idx], name])
                removed.remove(onames[idx])
                added.remove(name)

        crit_changed = []
        ncrit = {c["name"]: (c.get("criteria") or "") for c in ncats}
        for n in nnames:
            if n in ocrit and ocrit[n] != ncrit[n]:
                crit_changed.append(n)
        for o, n in renamed:
            if ocrit.get(o, "") != ncrit.get(n, ""):
                crit_changed.append(n)

        if added or removed or renamed or crit_changed:
            out["categories"][key] = {"added": added, "removed": removed,
                                      "renamed": renamed, "criteria_changed": crit_changed}
    return out


def strip_renames(schema: dict) -> dict:
    """Deep copy without the transient ``renamed_from`` hints."""
    s = copy.deepcopy(schema)
    for d in s.get("dimensions", []):
        for c in d.get("categories", []):
            if isinstance(c, dict):
                c.pop("renamed_from", None)
    return s


def apply_actions(db, actions, *, commit=True) -> dict:
    """Apply rename / clear_value / drop_dim actions in one transaction.

    ``rerun`` actions are not DB operations; their dim keys are returned in
    ``result["rerun"]`` for the caller to start jobs. Returns
    {"renamed": n, "cleared": n, "dropped": n, "rerun": [dim_key]}.
    Raises ValueError on a malformed action (nothing is applied).
    """
    result = {"renamed": 0, "cleared": 0, "dropped": 0, "rerun": []}
    try:
        for a in actions or []:
            t = a.get("type")
            dim = a.get("dim")
            if not dim:
                raise ValueError(f"action 缺少 dim: {a}")
            if t == "rename":
                if not a.get("old") or not a.get("new"):
                    raise ValueError(f"rename 需要 old/new: {a}")
                result["renamed"] += tags.rename_value(db, dim, a["old"], a["new"], commit=False)
            elif t == "clear_value":
                if not a.get("value"):
                    raise ValueError(f"clear_value 需要 value: {a}")
                result["cleared"] += tags.clear_value(db, dim, a["value"], commit=False)
            elif t == "drop_dim":
                result["dropped"] += tags.drop_dimension(db, dim, commit=False)
            elif t == "rerun":
                if dim not in result["rerun"]:
                    result["rerun"].append(dim)
            else:
                raise ValueError(f"未知的 action type: {t}")
        if commit:
            db.commit()
    except Exception:
        db.rollback()
        raise
    return result
