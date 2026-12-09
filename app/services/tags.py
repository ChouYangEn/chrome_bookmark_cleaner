"""Tag read/write helpers (owned by Agent A, used by B and C).

Storage model (table ``tags``): one row per (bookmark_id, dim_key).
``value`` holds the category name; for multi-valued dimensions it holds a
JSON list string such as ``'["A", "B"]'``.

Every real change is recorded in the change history (services/history.py)
under the connection's active batch; no-op writes are not recorded.

Cell state: ``source`` is manual | rule | ai | default; ``locked`` = 1 marks a
user decision that normal runs (jobs, rule applies, schema reruns) never
change; ``rule_id`` names the rule(s) behind a ``rule`` value.

All mutating helpers commit by default.  Pass ``commit=False`` to run several
helpers inside one caller-managed transaction (then call ``db.commit()``
yourself, or ``db.rollback()`` on error).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Iterable

from ..db import now_iso
from . import history


# ---------------------------------------------------------------- value codec
def decode_value(value: str | None) -> list[str]:
    """Return the stored value as a list of category names.

    ``'A'`` -> ``['A']``; ``'["A","B"]'`` -> ``['A', 'B']``; ``None``/'' -> ``[]``.
    """
    if value is None or value == "":
        return []
    if isinstance(value, str) and value.startswith("["):
        try:
            parsed = json.loads(value)
        except ValueError:
            return [value]
        if isinstance(parsed, list):
            return [str(v) for v in parsed]
    return [value]


def encode_value(value) -> str | None:
    """Normalise a value for storage.

    * ``str`` -> stored as is (stripped).
    * ``list``/``tuple``/``set`` -> JSON list string (order kept, duplicates and
      blanks removed).  An empty list encodes to ``None`` (meaning: no tag).
    * ``None``/'' -> ``None``.
    """
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        seen, out = set(), []
        for v in value:
            if v is None:
                continue
            v = str(v).strip()
            if v and v not in seen:
                seen.add(v)
                out.append(v)
        return json.dumps(out, ensure_ascii=False) if out else None
    value = str(value).strip()
    return value or None


def is_list_value(value: str | None) -> bool:
    """True if the stored string is a JSON list (multi-valued tag)."""
    if not value or not value.startswith("["):
        return False
    try:
        return isinstance(json.loads(value), list)
    except ValueError:
        return False


# ---------------------------------------------------------------------- read
_COLS = "bookmark_id, dim_key, value, source, confidence, updated_at, rule_id, locked"


def get_tags(db: sqlite3.Connection, bookmark_ids: Iterable[int] | None = None
             ) -> dict[int, dict[str, dict]]:
    """Return ``{bookmark_id: {dim_key: {value, values, source, confidence,
    updated_at, rule_id, locked}}}``.

    ``value`` is the raw stored string (JSON list string for multi dims);
    ``values`` is always a list of category names (convenience).
    ``bookmark_ids=None`` returns tags for every bookmark.  Bookmarks without
    any tag are absent from the result.
    """
    sql = f"SELECT {_COLS} FROM tags"
    if bookmark_ids is not None:
        ids = [int(i) for i in bookmark_ids]
        if not ids:
            return {}
        result: dict[int, dict[str, dict]] = {}
        # chunk to stay below sqlite's variable limit
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows = db.execute(
                f"{sql} WHERE bookmark_id IN ({','.join('?' * len(chunk))})", chunk
            ).fetchall()
            _collect(rows, result)
        return result
    result = {}
    _collect(db.execute(sql).fetchall(), result)
    return result


def _collect(rows, result):
    for r in rows:
        result.setdefault(r[0], {})[r[1]] = {
            "value": r[2],
            "values": decode_value(r[2]),
            "source": r[3],
            "confidence": r[4],
            "updated_at": r[5],
            "rule_id": r[6],
            "locked": bool(r[7]),
        }


def read_cell(db, bookmark_id: int, dim_key: str) -> dict | None:
    """Current state of one cell: {value, source, locked, rule_id, confidence} or None."""
    r = db.execute("SELECT value, source, locked, rule_id, confidence FROM tags "
                   "WHERE bookmark_id=? AND dim_key=?", (int(bookmark_id), dim_key)).fetchone()
    if not r:
        return None
    return {"value": r[0], "source": r[1], "locked": bool(r[2]), "rule_id": r[3], "confidence": r[4]}


# --------------------------------------------------------------------- write
def write_cell(db, bookmark_id: int, dim_key: str, state: dict | None,
               *, commit: bool = True) -> bool:
    """Set a cell to an exact state (value already encoded, source, locked,
    rule_id, confidence) or delete it (``state=None``).  Logged.  Returns
    True when something changed."""
    bid = int(bookmark_id)
    old = read_cell(db, bid, dim_key)
    if state is None or state.get("value") in (None, ""):
        if old is None:
            return False
        history.log_tag(db, bid, dim_key, old, None)
        db.execute("DELETE FROM tags WHERE bookmark_id=? AND dim_key=?", (bid, dim_key))
    else:
        new = {"value": state["value"], "source": state.get("source") or "manual",
               "locked": int(bool(state.get("locked"))), "rule_id": state.get("rule_id"),
               "confidence": state.get("confidence")}
        changed = history.log_tag(db, bid, dim_key, old, new)
        if not changed and old is not None and old.get("confidence") == new["confidence"]:
            return False
        db.execute(
            """INSERT INTO tags(bookmark_id, dim_key, value, source, confidence, updated_at, rule_id, locked)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(bookmark_id, dim_key) DO UPDATE SET
                 value=excluded.value, source=excluded.source,
                 confidence=excluded.confidence, updated_at=excluded.updated_at,
                 rule_id=excluded.rule_id, locked=excluded.locked""",
            (bid, dim_key, new["value"], new["source"], new["confidence"], now_iso(),
             new["rule_id"], new["locked"]),
        )
    if commit:
        db.commit()
    return True


def set_tag(db: sqlite3.Connection, bookmark_id: int, dim_key: str, value,
            source: str = "manual", confidence: float | None = None,
            *, locked: bool | None = None, rule_id: str | None = None,
            commit: bool = True) -> None:
    """Insert or replace the tag of one bookmark for one dimension.

    ``value`` may be a category name or a list of names (multi dims).  A
    ``None``/empty value deletes the tag (same as :func:`clear_tag`).
    ``source`` is ``'manual'``, ``'rule'``, ``'ai'`` or ``'default'``.
    ``locked=None`` means: manual values are locked, others are not.
    """
    stored = encode_value(value)
    if stored is None:
        clear_tag(db, bookmark_id, dim_key, commit=commit)
        return
    if locked is None:
        locked = source == "manual"
    write_cell(db, bookmark_id, dim_key,
               {"value": stored, "source": source, "locked": locked,
                "rule_id": rule_id if source == "rule" else None, "confidence": confidence},
               commit=commit)


def set_locked(db, bookmark_id: int, dim_key: str, locked: bool, *, commit: bool = True) -> bool:
    """Lock / unlock one existing cell (value and source unchanged)."""
    old = read_cell(db, bookmark_id, dim_key)
    if old is None or bool(old["locked"]) == bool(locked):
        return False
    return write_cell(db, bookmark_id, dim_key, {**old, "locked": bool(locked)}, commit=commit)


def clear_tag(db: sqlite3.Connection, bookmark_id: int, dim_key: str,
              *, commit: bool = True) -> int:
    """Delete the tag of one bookmark for one dimension.  Returns rows deleted."""
    return int(write_cell(db, bookmark_id, dim_key, None, commit=commit))


def _rows(db, dim_key):
    return db.execute("SELECT bookmark_id, value FROM tags WHERE dim_key=?", (dim_key,)).fetchall()


def _update_value(db, bid, dim_key, new_value):
    old = read_cell(db, bid, dim_key)
    if old is None:
        return
    if new_value is None:
        write_cell(db, bid, dim_key, None, commit=False)
    else:
        write_cell(db, bid, dim_key, {**old, "value": new_value}, commit=False)


def rename_value(db: sqlite3.Connection, dim_key: str, old: str, new: str,
                 *, commit: bool = True) -> int:
    """Rename category ``old`` to ``new`` in every tag of ``dim_key``.

    Handles plain values and values inside JSON lists (duplicates created by
    the rename are collapsed).  Source/confidence/lock are kept.  Returns the
    number of tag rows changed.
    """
    if old == new:
        return 0
    changed = 0
    for bid, value in _rows(db, dim_key):
        if value == old:
            _update_value(db, bid, dim_key, new)
            changed += 1
        elif is_list_value(value):
            items = decode_value(value)
            if old not in items:
                continue
            _update_value(db, bid, dim_key, encode_value([new if v == old else v for v in items]))
            changed += 1
    if commit:
        db.commit()
    return changed


def clear_value(db: sqlite3.Connection, dim_key: str, value: str,
                *, commit: bool = True) -> int:
    """Remove category ``value`` from every tag of ``dim_key``.

    Plain rows equal to ``value`` are deleted.  For JSON-list rows the item is
    removed; if the list becomes empty the row is deleted.  Returns the number
    of tag rows changed or deleted.
    """
    changed = 0
    for bid, stored in _rows(db, dim_key):
        if stored == value:
            _update_value(db, bid, dim_key, None)
            changed += 1
        elif is_list_value(stored):
            items = decode_value(stored)
            if value not in items:
                continue
            _update_value(db, bid, dim_key, encode_value([v for v in items if v != value]))
            changed += 1
    if commit:
        db.commit()
    return changed


def drop_dimension(db: sqlite3.Connection, dim_key: str, *, commit: bool = True) -> int:
    """Delete every tag of ``dim_key``.  Returns rows deleted."""
    n = 0
    for bid, _v in _rows(db, dim_key):
        n += clear_tag(db, bid, dim_key, commit=False)
    if commit:
        db.commit()
    return n
