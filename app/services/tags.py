"""Tag read/write helpers (owned by Agent A, used by B and C).

Storage model (table ``tags``): one row per (bookmark_id, dim_key).
``value`` holds the category name; for multi-valued dimensions it holds a
JSON list string such as ``'["A", "B"]'``.

All mutating helpers commit by default.  Pass ``commit=False`` to run several
helpers inside one caller-managed transaction (then call ``db.commit()``
yourself, or ``db.rollback()`` on error).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Iterable

from ..db import now_iso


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
def get_tags(db: sqlite3.Connection, bookmark_ids: Iterable[int] | None = None
             ) -> dict[int, dict[str, dict]]:
    """Return ``{bookmark_id: {dim_key: {value, values, source, confidence, updated_at}}}``.

    ``value`` is the raw stored string (JSON list string for multi dims);
    ``values`` is always a list of category names (convenience).
    ``bookmark_ids=None`` returns tags for every bookmark.  Bookmarks without
    any tag are absent from the result.
    """
    sql = "SELECT bookmark_id, dim_key, value, source, confidence, updated_at FROM tags"
    params: list = []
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
    _collect(db.execute(sql, params).fetchall(), result)
    return result


def _collect(rows, result):
    for r in rows:
        result.setdefault(r[0], {})[r[1]] = {
            "value": r[2],
            "values": decode_value(r[2]),
            "source": r[3],
            "confidence": r[4],
            "updated_at": r[5],
        }


# --------------------------------------------------------------------- write
def set_tag(db: sqlite3.Connection, bookmark_id: int, dim_key: str, value,
            source: str = "manual", confidence: float | None = None,
            *, commit: bool = True) -> None:
    """Insert or replace the tag of one bookmark for one dimension.

    ``value`` may be a category name or a list of names (multi dims).  A
    ``None``/empty value deletes the tag (same as :func:`clear_tag`).
    ``source`` is ``'ai'`` or ``'manual'``.
    """
    stored = encode_value(value)
    if stored is None:
        clear_tag(db, bookmark_id, dim_key, commit=commit)
        return
    db.execute(
        """INSERT INTO tags(bookmark_id, dim_key, value, source, confidence, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(bookmark_id, dim_key) DO UPDATE SET
             value=excluded.value, source=excluded.source,
             confidence=excluded.confidence, updated_at=excluded.updated_at""",
        (int(bookmark_id), dim_key, stored, source, confidence, now_iso()),
    )
    if commit:
        db.commit()


def clear_tag(db: sqlite3.Connection, bookmark_id: int, dim_key: str,
              *, commit: bool = True) -> int:
    """Delete the tag of one bookmark for one dimension.  Returns rows deleted."""
    cur = db.execute("DELETE FROM tags WHERE bookmark_id=? AND dim_key=?",
                     (int(bookmark_id), dim_key))
    if commit:
        db.commit()
    return cur.rowcount


def rename_value(db: sqlite3.Connection, dim_key: str, old: str, new: str,
                 *, commit: bool = True) -> int:
    """Rename category ``old`` to ``new`` in every tag of ``dim_key``.

    Handles plain values and values inside JSON lists (duplicates created by
    the rename are collapsed).  Source/confidence are kept.  Returns the
    number of tag rows changed.
    """
    if old == new:
        return 0
    changed = 0
    ts = now_iso()
    cur = db.execute("UPDATE tags SET value=?, updated_at=? WHERE dim_key=? AND value=?",
                     (new, ts, dim_key, old))
    changed += cur.rowcount
    for bid, value in _list_rows(db, dim_key):
        items = decode_value(value)
        if old not in items:
            continue
        items = [new if v == old else v for v in items]
        db.execute("UPDATE tags SET value=?, updated_at=? WHERE bookmark_id=? AND dim_key=?",
                   (encode_value(items), ts, bid, dim_key))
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
    changed = db.execute("DELETE FROM tags WHERE dim_key=? AND value=?",
                         (dim_key, value)).rowcount
    ts = now_iso()
    for bid, stored in _list_rows(db, dim_key):
        items = decode_value(stored)
        if value not in items:
            continue
        remaining = encode_value([v for v in items if v != value])
        if remaining is None:
            db.execute("DELETE FROM tags WHERE bookmark_id=? AND dim_key=?", (bid, dim_key))
        else:
            db.execute("UPDATE tags SET value=?, updated_at=? WHERE bookmark_id=? AND dim_key=?",
                       (remaining, ts, bid, dim_key))
        changed += 1
    if commit:
        db.commit()
    return changed


def drop_dimension(db: sqlite3.Connection, dim_key: str, *, commit: bool = True) -> int:
    """Delete every tag of ``dim_key``.  Returns rows deleted."""
    n = db.execute("DELETE FROM tags WHERE dim_key=?", (dim_key,)).rowcount
    if commit:
        db.commit()
    return n


def _list_rows(db, dim_key):
    rows = db.execute(
        "SELECT bookmark_id, value FROM tags WHERE dim_key=? AND value LIKE '[%'",
        (dim_key,)).fetchall()
    return [(r[0], r[1]) for r in rows if is_list_value(r[1])]
