"""Parse browser bookmark exports and insert them into the database.

Supported formats (auto-detected by :func:`parse_bookmarks`):

* Netscape bookmark HTML (Chrome / Google "Export bookmarks", Firefox, Edge).
* Chrome profile ``Bookmarks`` JSON file.

Every parser returns a list of dicts::

    {"url", "title", "folder", "added_at", "modified_at"}

``folder`` is a "/"-joined path such as ``"Bookmarks bar/Dev/Python"``;
times are ISO-8601 UTC strings or ``None``.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

from ..db import now_iso

ALLOWED_SCHEMES = ("http://", "https://", "ftp://", "file:")
WEBKIT_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)


class ImportFormatError(ValueError):
    pass


# --------------------------------------------------------------------- helpers
def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def unix_to_iso(value) -> str | None:
    """Unix timestamp (seconds; ms/us tolerated) -> ISO-8601 UTC, or None."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    if n > 10**14:      # microseconds (some Firefox exports)
        n //= 10**6
    elif n > 10**11:    # milliseconds
        n //= 1000
    try:
        return _iso(datetime.fromtimestamp(n, tz=timezone.utc))
    except (OverflowError, OSError, ValueError):
        return None


def webkit_to_iso(value) -> str | None:
    """Chrome/WebKit timestamp (microseconds since 1601-01-01) -> ISO, or None."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    try:
        return _iso(WEBKIT_EPOCH + timedelta(microseconds=n))
    except OverflowError:
        return None


def _url_ok(url: str | None) -> bool:
    return bool(url) and url.strip().lower().startswith(ALLOWED_SCHEMES)


def _item(url, title, folder_parts, added, modified):
    url = url.strip()
    title = " ".join((title or "").split()) or url
    return {
        "url": url,
        "title": title,
        "folder": "/".join(p for p in folder_parts if p),
        "added_at": added,
        "modified_at": modified,
    }


# ------------------------------------------------------------- Netscape HTML
class _NetscapeParser(HTMLParser):
    """Tolerant state machine: <H3> names the folder opened by the next <DL>."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: list[dict] = []
        self.stack: list[str | None] = []   # folder name per open <DL>
        self.pending_folder: str | None = None
        self._h3: list[str] | None = None
        self._a: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "dl":
            self.stack.append(self.pending_folder)
            self.pending_folder = None
        elif tag == "h3":
            self._finish_a()
            self._h3 = []
        elif tag == "a":
            self._finish_a()
            self.pending_folder = None
            self._a = {"href": a.get("href", ""), "add": a.get("add_date"),
                       "mod": a.get("last_modified"), "text": []}
        elif tag in ("dt", "dd", "p", "hr"):
            self._finish_a()

    def handle_endtag(self, tag):
        if tag == "h3" and self._h3 is not None:
            self.pending_folder = " ".join("".join(self._h3).split()) or "(未命名)"
            self._h3 = None
        elif tag == "a":
            self._finish_a()
        elif tag == "dl":
            self._finish_a()
            if self.stack:
                self.stack.pop()
            self.pending_folder = None

    def handle_data(self, data):
        if self._h3 is not None:
            self._h3.append(data)
        elif self._a is not None:
            self._a["text"].append(data)

    def _finish_a(self):
        a, self._a = self._a, None
        if a is None or not _url_ok(a["href"]):
            return
        self.items.append(_item(a["href"], "".join(a["text"]),
                                [p for p in self.stack if p],
                                unix_to_iso(a["add"]), unix_to_iso(a["mod"])))

    def close(self):
        super().close()
        self._finish_a()


def parse_netscape_html(text: str) -> list[dict]:
    p = _NetscapeParser()
    p.feed(text)
    p.close()
    return p.items


# ---------------------------------------------------------------- Chrome JSON
ROOT_NAMES = {"bookmark_bar": "Bookmarks bar", "other": "Other bookmarks",
              "synced": "Mobile bookmarks"}


def parse_chrome_json(data) -> list[dict]:
    if isinstance(data, (str, bytes)):
        data = json.loads(data)
    roots = data.get("roots") if isinstance(data, dict) else None
    if not isinstance(roots, dict):
        raise ImportFormatError("不是 Chrome Bookmarks JSON（缺少 roots）")
    items: list[dict] = []

    def walk(node, path):
        if not isinstance(node, dict):
            return
        if node.get("type") == "url":
            if _url_ok(node.get("url")):
                items.append(_item(node["url"], node.get("name"), path,
                                   webkit_to_iso(node.get("date_added")),
                                   webkit_to_iso(node.get("date_modified")
                                                 or node.get("date_last_used"))))
            return
        for child in node.get("children") or []:
            sub = path + [child.get("name") or "(未命名)"] if child.get("type") == "folder" else path
            walk(child, sub)

    for key, node in roots.items():
        if not isinstance(node, dict) or "children" not in node:
            continue  # skips e.g. "sync_transaction_version"
        walk(node, [node.get("name") or ROOT_NAMES.get(key, key)])
    return items


# --------------------------------------------------------------- auto-detect
def decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def detect_format(text: str) -> str | None:
    """Return 'chrome_json', 'netscape_html' or None."""
    s = text.lstrip("﻿ \t\r\n")
    if s.startswith("{"):
        return "chrome_json"
    low = s[:4096].lower()
    if "netscape-bookmark-file" in low or "<dl" in low or "<a " in s.lower():
        return "netscape_html"
    return None


def parse_bookmarks(content) -> list[dict]:
    """Auto-detect format of ``content`` (str or bytes) and parse it.

    Raises :class:`ImportFormatError` when the format is not recognised.
    """
    text = decode_bytes(content) if isinstance(content, (bytes, bytearray)) else content
    fmt = detect_format(text or "")
    if fmt == "chrome_json":
        try:
            return parse_chrome_json(text.lstrip("﻿"))
        except json.JSONDecodeError as e:
            raise ImportFormatError(f"JSON 解析失敗：{e}") from e
    if fmt == "netscape_html":
        return parse_netscape_html(text)
    raise ImportFormatError("無法辨識的書籤格式（需要 Netscape HTML 或 Chrome Bookmarks JSON）")


# ---------------------------------------------------------------------- insert
def insert_bookmarks(db: sqlite3.Connection, items: list[dict], account: str | None
                     ) -> tuple[int, int]:
    """Insert parsed bookmarks for ``account``.  Returns (inserted, skipped_duplicates).

    Duplicates are detected via UNIQUE(url, account).  An existing row is kept
    but missing title/folder/added_at/modified_at are filled in.  ``account``
    None is stored as '' so the UNIQUE constraint works (NULLs never collide).
    """
    account = (account or "").strip()
    created = now_iso()
    inserted = skipped = 0
    for it in items:
        url = (it.get("url") or "").strip()
        if not url:
            continue
        cur = db.execute(
            """INSERT OR IGNORE INTO bookmarks(url, title, folder, account, added_at,
                                               modified_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (url, it.get("title"), it.get("folder"), account,
             it.get("added_at"), it.get("modified_at"), created))
        if cur.rowcount:
            inserted += 1
        else:
            skipped += 1
            db.execute(
                """UPDATE bookmarks SET
                     title = COALESCE(NULLIF(title, ''), ?),
                     folder = COALESCE(NULLIF(folder, ''), ?),
                     added_at = COALESCE(added_at, ?),
                     modified_at = COALESCE(modified_at, ?)
                   WHERE url=? AND account=?""",
                (it.get("title"), it.get("folder"), it.get("added_at"),
                 it.get("modified_at"), url, account))
    db.commit()
    return inserted, skipped
