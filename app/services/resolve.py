"""Per-cell resolver pipeline: locked cell > rules > ai > default (docs/RULES.md).

``resolve_cell`` decides the value of one (bookmark, column) cell from the
column's ordered ``resolvers``; ``decide_write`` turns that into what a run
should do with the cell as it is now.  No Flask, no DB: the job runner and the
rules preview call these.
"""
from __future__ import annotations

from collections import namedtuple

from . import classifier, rules

Resolution = namedtuple("Resolution", "value source rule_id confidence")


def resolve_cell(bookmark, dim, tags, client=None, resolvers=None, *, summary=None,
                 rule_list=None, stats=None):
    """Return Resolution(value, source, rule_id, confidence) or None.

    ``tags``: current cells of this bookmark ({dim_key: cell}) for ``col:``
    fields.  ``resolvers``: the run's resolvers (default: the column's own);
    they are intersected with the column's pipeline order.  ``client`` None
    skips the AI step (a rules-only run never needs one).  LLM errors from the
    AI step propagate (the job runner's failure policy handles them).
    ``stats`` (dict) gets ``unparsed`` += 1 when the AI answered but nothing
    valid could be read.
    """
    order = rules.effective_resolvers(dim)
    if resolvers is not None:
        wanted = set(resolvers)
        order = [r for r in order if r in wanted] + [r for r in resolvers
                                                      if r not in order and r in rules.RESOLVERS]
    for step in order:
        if step == "rules":
            res = rules.apply_rules(dim, rules.extract_fields(bookmark, tags), rule_list)
            if res is not None:
                return Resolution(res.value, "rule", res.rule_ids, None)
        elif step == "ai" and client is not None:
            value, conf = classifier.classify(client, dim, bookmark, summary, raise_errors=True)
            if value is not None:
                return Resolution(value, "ai", None, conf)
            if stats is not None:
                stats["unparsed"] = stats.get("unparsed", 0) + 1
    if dim.get("default"):
        d = dim["default"]
        return Resolution([d] if dim.get("multi") else d, "default", None, None)
    return None


def decide_write(current: dict | None, res: Resolution | None, *, overwrite_locked=False):
    """What a run does with a cell.  Returns ("keep", None) | ("clear", None) |
    ("write", Resolution).

    * a locked cell is kept unless ``overwrite_locked``;
    * rule / ai results are written (rules beat AI because they run first);
    * a default only fills an empty cell or replaces a rule/default value;
    * no result: a stale ``rule`` value (its rule no longer matches) is cleared,
      anything else is kept.
    """
    if current and current.get("locked") and not overwrite_locked:
        return "keep", None
    if res is None:
        if current and current.get("source") == "rule":
            return "clear", None
        return "keep", None
    if res.source == "default" and current and current.get("source") not in ("rule", "default") \
            and not (current.get("locked") and overwrite_locked):
        return "keep", None
    return "write", res


def ordered_dims(dims):
    """Columns in ``col:`` dependency order (raises rules.RuleError on a cycle)."""
    return rules.column_order(dims)
